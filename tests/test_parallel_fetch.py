"""Usage for every account is fetched at the same time, so more accounts do not mean a slower view."""
import argparse
import contextlib
import io
import time

from test_mag import Base, mag

DELAY = 0.3


class ParallelFetch(Base):
    def setUp(self):
        super().setUp()
        accs = [{"slug": f"c{i}", "provider": "claude", "label": f"c{i}"} for i in range(5)]
        accs += [{"slug": f"cx{i}", "provider": "codex", "label": f"cx{i}"} for i in range(2)]
        accs += [{"slug": "agy-a", "provider": "antigravity", "label": "agy-a", "email": "a@example.com"}]
        mag.save_accounts(accs)
        self.patch("reconcile_current", lambda: {})
        self.patch("print_codex_sync_status", lambda: None)

        def slow_probe(slug, quiet=True):
            time.sleep(DELAY)
            return {"slug": slug, "ok": True, "five_hour": None,
                    "seven_day": {"pct": 10.0, "resets_at": None}, "scoped": [], "error": None}

        def slow_codex(slug, refresh=False):
            time.sleep(DELAY)
            return {"windows": [{"label": "weekly", "pct": 5.0, "resets_at": None}], "note": None}

        def slow_agy(slug, refresh=False, live_slug="?"):
            time.sleep(DELAY * 2)        # agy is the slowest source
            return {"windows": [{"label": "Gemini weekly", "pct": 1.0, "resets_at": None}],
                    "note": None, "observed_ts": mag.now()}

        self.patch("probe", slow_probe)
        self.patch("codex_usage_snapshot", slow_codex)
        self.patch("agy_usage_snapshot", slow_agy)
        self.patch("agy_sync_live", lambda: "agy-a")
        self.patch("codex_stored_auth", lambda slug: {"tokens": {}})
        self.patch("agy_stored_auth", lambda slug: {"token": {}})

    def test_limits_takes_about_as_long_as_the_slowest_source(self):
        t = time.time()
        rows = mag.collect_limits()
        took = time.time() - t
        self.assertEqual(len(rows), 8)
        self.assertTrue(all(r["windows"] for r in rows))
        # one after another would take 5*0.3 + 2*0.3 + 0.6 = 2.7s
        self.assertLess(took, DELAY * 2 + 0.5)

    def test_status_fetches_every_provider_at_once(self):
        out = io.StringIO()
        t = time.time()
        with contextlib.redirect_stdout(out):
            rc = mag.cmd_status(argparse.Namespace(quick=False))
        took = time.time() - t
        self.assertEqual(rc, 0)
        text = out.getvalue()
        for name in ("Claude Code", "Codex / ChatGPT", "Antigravity", "Gemini weekly"):
            self.assertIn(name, text)
        self.assertLess(took, DELAY * 2 + 0.5)

    def test_one_failing_lookup_does_not_break_the_list(self):
        def broken(slug, quiet=True):
            if slug == "c2":
                raise RuntimeError("boom")
            return {"slug": slug, "ok": True, "five_hour": None, "seven_day": None,
                    "scoped": [], "error": None}
        self.patch("probe", broken)
        rows = {r["slug"]: r for r in mag.collect_limits()}
        self.assertIn("boom", rows["c2"]["note"])
        self.assertIsNone(rows["c1"]["note"])
