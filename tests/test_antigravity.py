"""Antigravity CLI (agy) accounts: credential format, usage, switching, no surprise logins."""
import argparse
import base64
import contextlib
import io
import json
import os
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone

from test_mag import Base, mag

def _reset_in(**delta):
    # Reset times must lie in the future: a fixed date turns the cooldown they set into one that has already ended.
    return (datetime.now(timezone.utc) + timedelta(**delta)).strftime("%Y-%m-%dT%H:%M:%SZ")


WEEKLY_RESET = _reset_in(days=6)

USAGE_JSON = {
    "status": "SUCCESS",
    "command": {"name": "usage", "data": {"groups": [
        {"name": "Gemini Models",
         "description": "Models within this group: Gemini 4 Neon, Gemini 4 Hydrogen",
         "buckets": [
             {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.96,
              "reset_time": WEEKLY_RESET},
             {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.02,
              "reset_time": _reset_in(hours=4)}]},
        {"name": "Claude and GPT models",
         "description": "Models within this group: Claude Opus 5.5, GPT-OSS 120B",
         "buckets": [
             {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1,
              "reset_time": _reset_in(days=6, minutes=13)}]},
    ]}},
}


def cred(email, rt):
    return {"token": {"access_token": "at-" + rt, "refresh_token": rt, "token_type": "Bearer"},
            "auth_method": "consumer", "id_token_email": email}


class Fixture(Base):
    def setUp(self):
        super().setUp()
        self.live = None
        self.writes = []
        self.agy_runs = 0
        self.patch("use_keychain", lambda: True)
        self.patch("agy_live_auth", lambda: self.live)
        self.patch("agy_write_live", self._write_live)
        self.patch("notify", lambda *a: None)

    def _write_live(self, c):
        self.writes.append(c)
        self.live = c

    def register(self, alias, email, rt):
        c = cred(email, rt)
        slug = mag.slug_for("antigravity", email)
        mag.agy_store_auth(slug, c)
        accs = mag.accounts()
        accs.append({"slug": slug, "provider": "antigravity", "label": alias, "email": email})
        mag.save_accounts(accs)
        return slug, c

    def quiet(self, fn, *a):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = fn(*a)
        return rc, out.getvalue()


class CredentialFormat(Fixture):
    def test_go_keyring_value_round_trips(self):
        c = cred("a@example.com", "rt1")
        raw = mag.agy_encode(c)
        self.assertTrue(raw.startswith("go-keyring-base64:"))
        self.assertEqual(mag.agy_decode(raw), c)
        self.assertEqual(mag.agy_decode(json.dumps(c)), c)
        self.assertIsNone(mag.agy_decode("go-keyring-base64:!!!"))

    def test_identity_falls_back_to_id_token(self):
        payload = base64.urlsafe_b64encode(json.dumps({"email": "b@example.com"}).encode()).decode().rstrip("=")
        c = {"token": {"refresh_token": "r", "id_token": f"x.{payload}.y"}}
        self.assertEqual(mag.agy_identity(c)["email"], "b@example.com")


class Registration(Fixture):
    def test_add_registers_the_signed_in_account(self):
        self.live = cred("me@example.com", "rt-me")
        rc, _ = self.quiet(mag.cmd_add, argparse.Namespace(alias="agy", provider="antigravity"))
        self.assertEqual(rc, 0)
        acct = mag.find_account("agy-me-example-com")
        self.assertEqual(mag.provider_of(acct), "antigravity")
        self.assertEqual(mag.agy_stored_auth(acct["slug"]), self.live)
        self.assertEqual(mag.get_current("antigravity"), acct["slug"])

    def test_add_refuses_when_agy_is_signed_out(self):
        rc, out = self.quiet(mag.cmd_add, argparse.Namespace(alias="agy", provider="antigravity"))
        self.assertEqual(rc, 1)
        self.assertIn("agy", out)
        self.assertEqual(mag.accounts(), [])

    def test_main_account_is_refused(self):
        self.register("agy", "me@example.com", "rt-me")
        rc, _ = self.quiet(mag.cmd_main, argparse.Namespace(name="agy", provider=None, clear=None))
        self.assertEqual(rc, 1)
        self.assertFalse(mag.find_account("agy-me-example-com").get("main"))


class Switching(Fixture):
    def test_use_installs_the_stored_login_and_tracks_it(self):
        a, ca = self.register("one", "one@example.com", "rt1")
        b, cb = self.register("two", "two@example.com", "rt2")
        self.live = ca
        mag.set_current("antigravity", a)
        rc, out = self.quiet(mag.cmd_load, argparse.Namespace(alias="two", restart_codex=False))
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.writes, [cb])
        self.assertEqual(mag.get_current("antigravity"), b)
        self.assertIn("agy", out)               # tells the user that open agy sessions need a restart

    def test_relogin_of_a_registered_account_refreshes_its_vault_copy(self):
        a, _ = self.register("one", "one@example.com", "rt-old")
        self.live = cred("one@example.com", "rt-new")
        self.assertEqual(mag.agy_sync_live(), a)
        self.assertEqual(mag.agy_refresh_token(mag.agy_stored_auth(a)), "rt-new")

    def test_reconcile_follows_a_login_made_inside_agy(self):
        a, ca = self.register("one", "one@example.com", "rt1")
        b, cb = self.register("two", "two@example.com", "rt2")
        mag.set_current("antigravity", a)
        self.live = cb
        self.patch("sync_live_credentials", lambda: None)
        self.patch("codex_sync_live", lambda: None)
        self.patch("current_oauth", lambda: None)
        self.assertEqual(mag.reconcile_current().get("antigravity"), b)
        self.assertEqual(mag.get_current("antigravity"), b)

    def test_failed_write_back_restores_the_previous_login(self):
        _, ca = self.register("one", "one@example.com", "rt1")
        _, cb = self.register("two", "two@example.com", "rt2")
        self.live = ca
        reads = iter([ca, ca])                  # agy_install_auth reads before and after writing
        self.patch("agy_live_auth", lambda: next(reads))
        with self.assertRaises(RuntimeError):
            mag.agy_install_auth(cb)
        self.assertEqual(self.writes, [cb, ca])


class Usage(Fixture):
    def fake_agy(self, payload):
        def run(argv, **kw):
            self.agy_runs += 1
            self.assertEqual(argv[1:], ["-p", "/usage", "--output-format", "json"])
            self.assertIs(kw.get("stdin"), subprocess.DEVNULL)
            first = kw["env"]["PATH"].split(os.pathsep)[0]
            with open(os.path.join(first, "open")) as f:
                self.assertIn("exit 0", f.read())   # the browser cannot be opened from here
            return subprocess.CompletedProcess(argv, 0, json.dumps(payload) + "\n", "")
        self.patch("subprocess", type("S", (), {"run": staticmethod(run), "DEVNULL": subprocess.DEVNULL,
                                               "TimeoutExpired": subprocess.TimeoutExpired,
                                               "SubprocessError": subprocess.SubprocessError,
                                               "CompletedProcess": subprocess.CompletedProcess}))

    def test_windows_are_used_percent_per_group(self):
        w = mag.agy_windows(USAGE_JSON["command"]["data"]["groups"])
        by = {x["label"]: x for x in w}
        self.assertEqual(by["Gemini weekly"]["pct"], 4.0)
        self.assertEqual(by["Gemini 5-hour"]["pct"], 98.0)
        self.assertEqual(by["Gemini 5-hour"]["kind"], "five_hour")
        self.assertEqual(by["Claude/GPT weekly"]["pct"], 0.0)
        self.assertEqual(by["Gemini weekly"]["resets_at"], mag.parse_iso(WEEKLY_RESET))

    def test_signed_out_never_launches_agy(self):
        self.fake_agy(USAGE_JSON)
        res = mag.agy_fetch_usage()
        self.assertTrue(res.get("signed_out"))
        self.assertEqual(self.agy_runs, 0)

    def test_only_the_signed_in_account_is_measured(self):
        a, ca = self.register("one", "one@example.com", "rt1")
        b, _ = self.register("two", "two@example.com", "rt2")
        self.live = ca
        self.fake_agy(USAGE_JSON)
        rows = {r["slug"]: r for r in mag.collect_limits()}
        self.assertEqual(self.agy_runs, 1)
        self.assertTrue(rows[a]["current"])
        self.assertTrue(rows[a]["windows"])
        self.assertFalse(rows[b]["windows"])
        self.assertIn("never observed", rows[b]["note"])
        # a second look within the TTL reuses the reading
        mag.collect_limits()
        self.assertEqual(self.agy_runs, 1)

    def test_previous_reading_is_shown_as_stale_after_switching_away(self):
        a, ca = self.register("one", "one@example.com", "rt1")
        _, cb = self.register("two", "two@example.com", "rt2")
        self.live = ca
        self.fake_agy(USAGE_JSON)
        mag.agy_usage_snapshot(a)
        self.live = cb
        row = mag.agy_usage_snapshot(a)
        self.assertTrue(row["windows"])
        self.assertTrue(row.get("stale_ts"))

    def test_auth_failure_is_reported_as_signed_out(self):
        self.live = cred("one@example.com", "rt1")
        self.fake_agy({"status": "ERROR", "error": "authentication failed or timed out"})
        res = mag.agy_fetch_usage()
        self.assertTrue(res.get("signed_out"))
        self.assertFalse(res["windows"])


class AutomaticSwitching(Fixture):
    def setUp(self):
        super().setUp()
        self.a, self.ca = self.register("one", "one@example.com", "rt1")
        self.b, self.cb = self.register("two", "two@example.com", "rt2")
        self.live = self.ca
        mag.set_current("antigravity", self.a)
        self.patch("agy_fetch_usage", lambda timeout=0: {
            "windows": mag.agy_windows(USAGE_JSON["command"]["data"]["groups"]), "ts": mag.now(), "error": None})

    def test_switches_when_the_model_group_in_use_is_full(self):
        self.patch("agy_active_model", lambda: "gemini 4 neon")
        mag.agy_watch_tick(97.0)
        self.assertEqual(self.writes, [self.cb])
        self.assertEqual(mag.get_current("antigravity"), self.b)
        self.assertGreater(mag.cooldown_left(self.a), 0)

    def test_a_full_group_the_user_does_not_use_does_not_switch(self):
        self.patch("agy_active_model", lambda: "claude opus 5.5")
        mag.agy_watch_tick(97.0)
        self.assertEqual(self.writes, [])
        self.assertEqual(mag.get_current("antigravity"), self.a)


class IsolatedLoginCollection(Fixture):
    def test_finds_a_file_backed_login_in_the_throwaway_home(self):
        with tempfile.TemporaryDirectory() as home:
            d = os.path.join(home, ".gemini", "antigravity-cli")
            os.makedirs(d)
            with open(os.path.join(d, "settings.json"), "w") as f:
                f.write("{}")
            with open(os.path.join(d, "whatever.json"), "w") as f:
                f.write(mag.agy_encode(cred("new@example.com", "rt-new")))
            c, ident, err = mag.collect_isolated_agy(home)
        self.assertIsNone(err)
        self.assertEqual(ident["email"], "new@example.com")
        self.assertEqual(mag.agy_refresh_token(c), "rt-new")

    def test_nothing_found_is_an_error(self):
        with tempfile.TemporaryDirectory() as home:
            c, ident, err = mag.collect_isolated_agy(home)
        self.assertIsNone(c)
        self.assertTrue(err)
