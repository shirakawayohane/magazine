"""magazine server: one machine holds every account and picks whose usage each request spends."""
import argparse
import contextlib
import http.client
import io
import json
import os
import socket
import sys
import threading
import time
import unittest
from unittest import mock

from test_mag import Base, mag

KEY = "mgz_test-key"
FUTURE = (time.time() + 3600) * 1000
DAY = 86400.0


def oauth(slug):
    return {"accessToken": f"sk-ant-oat-{slug}", "refreshToken": f"rt-{slug}", "expiresAt": FUTURE}


def usage(pct, reset_days, fable=None, metered=None):
    """A usage reading: weekly window at pct, resetting in reset_days; optional 7d/Fable window."""
    reset = time.time() + reset_days * DAY if reset_days is not None else None
    u = {"ok": True, "five_hour": None, "seven_day": {"pct": pct, "resets_at": reset},
         "scoped": [], "metered": {"enabled": metered}, "ts": time.time()}
    if fable is not None:
        u["scoped"] = [{"model": "Fable", "pct": fable, "resets_at": reset}]
    return u


def response(status=200, body=b'{"ok":true}', headers=()):
    head = [f"HTTP/1.1 {status} X", f"Content-Length: {len(body)}", *headers]
    return ("\r\n".join(head) + "\r\n\r\n").encode() + body


class FakeUpstream:
    """A plain-HTTP stand-in for api.anthropic.com / chatgpt.com that records what it was sent."""

    def __init__(self, handler=None):
        self.handler = handler or (lambda req: response())
        self.requests = []
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def connect(self):
        return socket.create_connection(("127.0.0.1", self.port), timeout=5)

    def close(self):
        self.sock.close()

    def _accept(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(c,), daemon=True).start()

    def _serve(self, c):
        buf = b""
        try:
            while True:
                head, buf = mag._recv_head(c, buf)
                if not head:
                    return
                method, target, hdr, _lines = mag.http_parse_head(head)
                body, buf = mag.http_read_body(c, buf, hdr)
                req = {"method": method, "target": target, "hdr": hdr, "body": body}
                self.requests.append(req)
                c.sendall(self.handler(req))
        except (OSError, EOFError, ValueError):
            pass
        finally:
            c.close()

    def tokens(self):
        return [r["hdr"].get("authorization", "")[7:] for r in self.requests]


class ServerBase(Base):
    def setUp(self):
        super().setUp()
        for name in ("server-usage.json", "server-pools.json"):
            with contextlib.suppress(OSError):
                os.remove(os.path.join(mag.ROOT, name))
        for slug in ("a", "b", "c"):
            self.add_account(slug)
        self.patch("stored_oauth", oauth)
        self.patch("ensure_fresh", lambda slug, o: o)
        self.patch("notify", lambda *a: None)
        self.readings = {}
        self.patch("probe", lambda slug: dict(self.readings.get(slug) or {"ok": False, "info_unavailable": True}))
        self._kc[(mag.SERVER_SERVICE, "server")] = {"key": KEY}
        with mag.edit_state() as s:
            s["server"] = {"enabled": True, "bind": "127.0.0.1", "port": 0}
        mag._REMOTE_KEY[1] = None
        mag._REMOTE_PAYING.clear()
        mag.RemoteLink._down_until = 0.0
        mag.RemoteLink._warned = {}
        self.patch("REMOTE_RETRY_WAITS", ())      # tests that want the wait for a restarting server set it

    def orchestrator(self, **readings):
        self.readings.update(readings)
        orch = mag.Orchestrator()
        orch._usage = {k: dict(v) for k, v in self.readings.items()}
        orch._polled = time.time()            # the readings above are current: no poll during the test
        return orch

    def serve(self, orch, upstream=None):
        self.upstream = upstream or FakeUpstream()
        self.addCleanup(self.upstream.close)
        self.patch("server_connect_upstream", lambda prov: self.upstream.connect())
        srv = mag.MagServer("127.0.0.1", 0, orch)
        srv.start()
        self.addCleanup(srv.stop)
        self.port = srv.sock.getsockname()[1]
        return srv

    def post(self, model="claude-sonnet-5-5", key=KEY, path="/claude/v1/messages?beta=true", extra=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(conn.close)
        headers = {"Content-Type": "application/json", "anthropic-beta": "oauth-2025-04-20", **(extra or {})}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        conn.request("POST", path, json.dumps({"model": model, "messages": []}), headers)
        res = conn.getresponse()
        return res, res.read()


class Ordering(ServerBase):
    """Which account pays: soonest weekly reset first, model windows counted separately."""

    def test_the_weekly_window_that_resets_soonest_is_used_first(self):
        orch = self.orchestrator(a=usage(10, 5), b=usage(60, 1), c=usage(0, None))
        # b loses its remaining quota first; c's window has not started, so waiting costs nothing
        self.assertEqual(orch.candidates("claude", "claude-sonnet-5-5"), ["b", "a", "c"])

    def test_a_reading_past_its_reset_is_no_longer_spent(self):
        orch = self.orchestrator(a=usage(100, -0.1), b=usage(10, 3), c=usage(100, 2))
        self.assertEqual(orch.candidates("claude"), ["b", "a"])

    def test_an_account_with_no_reading_yet_is_tried_last(self):
        orch = self.orchestrator(a=usage(10, 6), b=usage(10, 3))
        self.assertEqual(orch.candidates("claude"), ["b", "a", "c"])

    def test_spent_accounts_are_skipped(self):
        orch = self.orchestrator(a=usage(98, 1), b=usage(20, 3), c=usage(30, 2))
        self.assertEqual(orch.candidates("claude"), ["c", "b"])

    def test_an_account_that_only_stops_at_the_limit_is_used_almost_fully(self):
        # Metered billing known to be off: going over just returns 429, which is retried elsewhere.
        orch = self.orchestrator(a=usage(98, 1, metered=False), b=usage(98, 2, metered=True), c=usage(100, 3))
        self.assertEqual(orch.candidates("claude"), ["a"])

    def test_fable_requests_use_accounts_with_fable_left(self):
        orch = self.orchestrator(a=usage(40, 1, fable=100), b=usage(40, 3, fable=20), c=usage(40, 2, fable=50))
        self.assertEqual(orch.pool_of("claude", "claude-fable-5-2"), "Fable")
        self.assertEqual(orch.candidates("claude", "claude-fable-5-2"), ["c", "b"])
        # other models still spend a's weekly window first
        self.assertEqual(orch.candidates("claude", "claude-sonnet-5-5")[0], "a")

    def test_fable_and_other_models_are_tracked_as_separate_payers(self):
        orch = self.orchestrator(a=usage(40, 1, fable=100), b=usage(40, 3, fable=20))
        self.assertEqual(orch.pick("claude", "claude-sonnet-5-5")["slug"], "a")
        self.assertEqual(orch.pick("claude", "claude-fable-5-2")["slug"], "b")
        self.assertEqual(mag.state()["paying"]["claude"], {"": "a", "Fable": "b"})
        self.assertEqual(mag.get_current("claude"), "a")

    def test_a_cooldown_removes_the_account(self):
        orch = self.orchestrator(a=usage(10, 1), b=usage(10, 2), c=usage(100, 3))
        mag.set_cooldown("a", "seven_day", time.time() + 3600)
        orch.invalidate()
        self.assertEqual(orch.candidates("claude"), ["b"])

    def test_a_manual_choice_comes_first_until_it_is_used_up(self):
        orch = self.orchestrator(a=usage(10, 1), b=usage(98, 3))
        self.assertTrue(mag.do_load("b", "manual"))            # server: records the choice, installs nothing
        orch.invalidate()
        self.assertEqual(orch.pick("claude")["slug"], "b")     # 98% is still below 100% for a manual choice
        orch._usage["b"] = usage(100, 3)
        self.assertEqual(orch.pick("claude")["slug"], "a")
        self.assertFalse(mag.manually_selected("b"))
        orch._usage["b"] = usage(50, 3)                        # a later reset does not bring the pin back
        orch.invalidate()
        self.assertEqual(orch.pick("claude")["slug"], "a")

    def test_one_request_sent_elsewhere_does_not_drop_the_manual_choice(self):
        orch = self.orchestrator(a=usage(10, 1), b=usage(10, 3), c=usage(100, 2))
        mag.do_load("b", "manual")
        orch.invalidate()
        self.assertEqual(orch.pick("claude", exclude=["b"])["slug"], "a")   # b refused this one request
        self.assertEqual(orch.pick("claude")["slug"], "b")
        self.assertTrue(mag.manually_selected("b"))

    def pin(self):
        return (mag.state().get("manual_selection") or {}).get("claude")

    def test_a_manual_choice_used_up_is_dropped_when_every_request_names_a_model(self):
        # 2026-12-14: a choice made on 12/10 outlived the account running out on 12/11, and when its
        # week started again every model went back to it, ahead of accounts resetting sooner.
        fable = "claude-fable-5-2"
        orch = self.orchestrator(a=usage(10, 1, fable=0), b=usage(10, 3, fable=0))
        mag.do_load("b", "manual")
        orch.invalidate()
        self.assertEqual(orch.pick("claude", fable)["slug"], "b")
        mag.set_cooldown("b", "seven_day", time.time() + 3600)
        orch.invalidate()
        self.assertEqual(orch.pick("claude", fable)["slug"], "a")
        self.assertIsNone(self.pin())
        with mag.edit_state() as st:
            st["cooldowns"].pop("b")
        orch.invalidate()
        self.assertEqual(orch.pick("claude", fable)["slug"], "a")   # the week starting again does not bring it back

    def test_a_manual_choice_whose_week_is_spent_is_dropped(self):
        orch = self.orchestrator(a=usage(10, 1, fable=0), b=usage(10, 3, fable=0))
        mag.do_load("b", "manual")
        orch.invalidate()
        orch._usage["b"] = usage(100, 3, fable=0)
        self.assertEqual(orch.pick("claude", "claude-fable-5-2")["slug"], "a")
        self.assertIsNone(self.pin())

    def test_a_manual_choice_out_of_one_model_is_kept_for_the_others(self):
        orch = self.orchestrator(a=usage(10, 1, fable=0), b=usage(10, 3, fable=0))
        mag.do_load("b", "manual")
        orch.invalidate()
        orch._usage["b"] = usage(10, 3, fable=100)
        self.assertEqual(orch.pick("claude", "claude-fable-5-2")["slug"], "a")
        self.assertEqual(self.pin(), "b")
        self.assertEqual(orch.pick("claude", "claude-opus-5-5")["slug"], "b")

    def test_the_account_marked_in_use_is_one_that_requests_go_to(self):
        # Every Claude conversation names a model window, so the mark stayed on an account released long before.
        orch = self.orchestrator(a=usage(10, 1, fable=0), b=usage(100, 3, fable=0))
        mag.set_current("claude", "b")
        self.assertEqual(orch.pick("claude", "claude-fable-5-2")["slug"], "a")
        self.assertEqual(mag.get_current("claude"), "a")

    def test_a_reading_from_before_the_choice_does_not_drop_it(self):
        # Whoever chose it may know that its week has started again; the server reads it again first.
        orch = self.orchestrator(a=usage(10, 1), b=usage(100, 3))
        mag.do_load("b", "manual")
        orch.invalidate()
        self.assertEqual(orch.pick("claude", "claude-opus-5-5")["slug"], "a")
        self.assertEqual(self.pin(), "b")

    def test_a_newly_registered_account_is_measured_without_waiting_for_the_full_poll(self):
        orch = self.orchestrator(a=usage(10, 1), b=usage(10, 3))
        self.readings["c"] = usage(100, 2)
        orch.tick(300)
        self.assertEqual(orch.candidates("claude"), ["a", "b"])

    def test_codex_accounts_are_ordered_by_their_weekly_window(self):
        for slug in ("cx1", "cx2"):
            self.add_account(slug, provider="codex")
        week = 10080
        mag.record_limits("cx1", {"windows": [{"pct": 10, "window_minutes": week, "resets_at": time.time() + 5 * DAY}]})
        mag.record_limits("cx2", {"windows": [{"pct": 50, "window_minutes": week, "resets_at": time.time() + DAY},
                                              {"pct": 5, "window_minutes": 300, "resets_at": time.time() + 600}]})
        orch = self.orchestrator()
        self.assertEqual(orch.candidates("codex"), ["cx2", "cx1"])
        mag.record_limits("cx2", {"windows": [{"pct": 99, "window_minutes": week, "resets_at": time.time() + DAY}]})
        orch.invalidate()
        self.assertEqual(orch.candidates("codex"), ["cx1"])


class Proxy(ServerBase):
    """Requests with the key are sent upstream with the chosen account's credential."""

    def test_the_request_is_sent_with_the_chosen_account(self):
        self.serve(self.orchestrator(a=usage(10, 5), b=usage(60, 1)))
        res, body = self.post()
        self.assertEqual(res.status, 200)
        self.assertEqual(body, b'{"ok":true}')
        self.assertEqual(res.getheader("X-Magazine-Account"), "b")
        sent = self.upstream.requests[0]
        self.assertEqual(sent["hdr"]["authorization"], "Bearer sk-ant-oat-b")
        self.assertEqual(sent["hdr"]["host"], "api.anthropic.com")
        self.assertEqual(sent["target"], "/v1/messages?beta=true")
        self.assertEqual(sent["hdr"]["anthropic-beta"], "oauth-2025-04-20")
        self.assertEqual(json.loads(sent["body"])["model"], "claude-sonnet-5-5")

    def test_headers_added_by_a_reverse_proxy_in_front_are_not_sent_upstream(self):
        # A Cloudflare tunnel in front adds these; an upstream that is itself behind Cloudflare answers 403 to them.
        self.serve(self.orchestrator(a=usage(10, 5)))
        res, _ = self.post(extra={"CF-Connecting-IP": "203.0.113.9", "CF-Ray": "abc-NRT", "CDN-Loop": "cloudflare",
                                  "X-Forwarded-For": "203.0.113.9", "X-Forwarded-Proto": "https",
                                  "X-Stainless-Lang": "js"})
        self.assertEqual(res.status, 200)
        sent = self.upstream.requests[0]["hdr"]
        self.assertEqual([k for k in sent if k.startswith(("cf-", "cdn-loop", "x-forwarded-"))], [])
        self.assertEqual(sent["x-stainless-lang"], "js")

    def test_a_wrong_key_is_refused_before_anything_is_sent(self):
        self.serve(self.orchestrator(a=usage(10, 5)))
        for key in (None, "mgz_wrong"):
            res, _ = self.post(key=key)
            self.assertEqual(res.status, 401)
            self.assertEqual(res.getheader("X-Magazine-Fallback"), "unauthorized")
        self.assertEqual(self.upstream.requests, [])

    def test_a_conversation_only_key_sends_conversations_but_cannot_manage_accounts(self):
        # CI holds this key: code and prompts written by others run next to it.
        srv = self.serve(self.orchestrator(a=usage(10, 5)))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(mag.cmd_server(argparse.Namespace(action="key", key_for="ci")), 0)
        key = out.getvalue().strip()
        self.assertTrue(key.startswith("mgu_"))
        self.assertNotEqual(key, KEY)
        res, _ = self.post(key=key)
        self.assertEqual(res.status, 200)
        self.assertEqual(self.upstream.tokens(), ["sk-ant-oat-a"])
        for path in ("/_magazine/info", "/_magazine/cli", "/_magazine/agy"):
            res, _ = self.post(key=key, path=path)
            self.assertEqual((res.status, res.getheader("X-Magazine-Fallback")), (403, "forbidden"), path)
        # Asking again shows the same key; revoking it ends its use without touching the server key.
        again = io.StringIO()
        with contextlib.redirect_stdout(again):
            mag.cmd_server(argparse.Namespace(action="key", key_for="ci"))
            mag.cmd_server(argparse.Namespace(action="key", revoke="ci"))
        self.assertEqual(again.getvalue().splitlines()[0], key)
        srv._use_keys = (0.0, {})
        self.assertEqual(self.post(key=key)[0].status, 401)
        self.assertEqual(self.post()[0].status, 200)

    def test_only_conversation_requests_are_served(self):
        self.serve(self.orchestrator(a=usage(10, 5)))
        res, _ = self.post(path="/claude/api/oauth/profile")
        self.assertEqual(res.status, 404)
        self.assertEqual(self.upstream.requests, [])

    def test_a_429_is_retried_on_the_next_account_without_the_client_noticing(self):
        reset = time.time() + 2 * DAY

        def handler(req):
            if req["hdr"]["authorization"].endswith("-b"):
                return response(429, b'{"type":"error"}',
                                ("anthropic-ratelimit-unified-status: rejected",
                                 "anthropic-ratelimit-unified-5h-status: allowed",
                                 f"anthropic-ratelimit-unified-5h-reset: {time.time() + 600:.0f}",
                                 "anthropic-ratelimit-unified-7d-status: rejected",
                                 f"anthropic-ratelimit-unified-7d-reset: {reset:.0f}",
                                 f"anthropic-ratelimit-unified-reset: {time.time() + 600:.0f}"))
            return response()
        self.serve(self.orchestrator(a=usage(10, 5), b=usage(60, 1)), FakeUpstream(handler))
        res, body = self.post()
        self.assertEqual((res.status, body), (200, b'{"ok":true}'))
        self.assertEqual(res.getheader("X-Magazine-Account"), "a")
        self.assertEqual(self.upstream.tokens(), ["sk-ant-oat-b", "sk-ant-oat-a"])
        self.assertAlmostEqual(mag.state()["cooldowns"]["b"]["until"], reset, delta=1)
        self.post()
        self.assertEqual(self.upstream.tokens()[-1], "sk-ant-oat-a")      # b stays out until it resets

    def test_a_429_on_a_model_window_keeps_the_account_for_other_models(self):
        reset = time.time() + 3 * DAY

        def handler(req):
            if b"fable" in req["body"] and req["hdr"]["authorization"].endswith("-a"):
                return response(429, headers=(
                    "anthropic-ratelimit-unified-status: rejected",
                    "anthropic-ratelimit-unified-5h-status: allowed", "anthropic-ratelimit-unified-7d-status: allowed",
                    "anthropic-ratelimit-unified-7d_oi-status: rejected",
                    "anthropic-ratelimit-unified-7d_oi-at-limit: true",
                    f"anthropic-ratelimit-unified-7d_oi-reset: {reset:.0f}",
                    f"anthropic-ratelimit-unified-reset: {reset:.0f}"))
            return response()
        orch = self.orchestrator(a=usage(40, 1, fable=90), b=usage(40, 3, fable=20), c=usage(100, 2))
        self.serve(orch, FakeUpstream(handler))
        res, _ = self.post(model="claude-fable-5-2")
        self.assertAlmostEqual(orch._hold[("a", "Fable")], reset, delta=2)
        self.assertEqual(res.getheader("X-Magazine-Account"), "b")
        self.assertEqual(res.getheader("X-Magazine-Pool"), "Fable")
        self.assertNotIn("a", mag.state().get("cooldowns") or {})
        res, _ = self.post(model="claude-sonnet-5-5")
        self.assertEqual(res.getheader("X-Magazine-Account"), "a")
        res, _ = self.post(model="claude-fable-5-2")
        self.assertEqual(self.upstream.tokens()[-1], "sk-ant-oat-b")      # a is not asked for Fable again

    def test_when_every_account_is_at_its_limit_the_soonest_return_is_named(self):
        self.serve(self.orchestrator(a=usage(100, 3), b=usage(100, 1), c=usage(100, 2)))
        res, body = self.post()
        self.assertEqual(res.status, 429)
        self.assertIsNone(res.getheader("X-Magazine-Fallback"))
        self.assertEqual(res.getheader("X-Magazine-Limited"), "1")
        self.assertEqual(res.getheader("X-Magazine-Account"), "-")      # older relays pass it on too
        err = json.loads(body)["error"]
        self.assertEqual(err["type"], "rate_limit_error")
        self.assertIn(" b ", err["message"])

    def test_the_soonest_return_counts_a_cooldown_that_lasts_longer_than_the_window(self):
        orch = self.orchestrator(a=usage(100, 1), b=usage(100, 2), c=usage(10, 3))
        mag.set_cooldown("c", "seven_day", time.time() + 1.5 * DAY)
        mag.set_cooldown("a", "seven_day", time.time() + 4 * DAY)
        orch.invalidate()
        slug, at = orch.next_free("claude")
        self.assertEqual(slug, "c")
        self.assertAlmostEqual(at, time.time() + 1.5 * DAY, delta=60)

    def test_accounts_waiting_for_a_new_sign_in_are_not_reported_as_at_their_limit(self):
        orch = self.orchestrator(a={**usage(10, 1), "dead": True}, b={**usage(10, 1), "dead": True},
                                 c={**usage(10, 1), "dead": True})
        self.serve(orch)
        res, _ = self.post()
        self.assertEqual(res.status, 503)
        self.assertEqual(res.getheader("X-Magazine-Fallback"), "no-account")

    def test_response_headers_update_the_usage_reading(self):
        reset = time.time() + DAY
        orch = self.orchestrator(a=usage(10, 1), b=usage(10, 2))
        self.serve(orch, FakeUpstream(lambda req: response(headers=(
            "anthropic-ratelimit-unified-status: allowed",
            "anthropic-ratelimit-unified-5h-utilization: 0.25", f"anthropic-ratelimit-unified-5h-reset: {reset:.0f}",
            "anthropic-ratelimit-unified-7d-utilization: 0.985", f"anthropic-ratelimit-unified-7d-reset: {reset:.0f}",
            "anthropic-ratelimit-unified-overage-status: rejected",
            "anthropic-ratelimit-unified-fallback-percentage: 0.5"))))
        self.post()
        self.assertEqual(orch._usage["a"]["seven_day"]["pct"], 98.5)
        self.assertEqual(orch._usage["a"]["five_hour"], {"pct": 25.0, "resets_at": float(f"{reset:.0f}")})
        self.post()
        self.assertEqual(self.upstream.tokens(), ["sk-ant-oat-a", "sk-ant-oat-b"])   # a crossed 97%

    def test_the_model_window_in_the_response_updates_that_models_reading(self):
        # The header names the window opaquely ("7d_oi"); it belongs to the model that was asked for.
        reset = time.time() + 2 * DAY
        orch = self.orchestrator(a=usage(40, 1, fable=20), b=usage(40, 3, fable=20))
        self.serve(orch, FakeUpstream(lambda req: response(headers=(
            "anthropic-ratelimit-unified-7d-utilization: 0.41", f"anthropic-ratelimit-unified-7d-reset: {reset:.0f}",
            "anthropic-ratelimit-unified-7d_oi-utilization: 0.99", f"anthropic-ratelimit-unified-7d_oi-reset: {reset:.0f}",
            "anthropic-ratelimit-unified-7d_oi-status: allowed", "anthropic-ratelimit-unified-7d_oi-at-limit: false"))))
        self.post(model="claude-fable-5-2")
        self.assertEqual(orch._usage["a"]["scoped"][0]["pct"], 99.0)
        self.assertEqual(orch._usage["a"]["seven_day"]["pct"], 41.0)
        res, _ = self.post(model="claude-fable-5-2")
        self.assertEqual(res.getheader("X-Magazine-Account"), "b")      # a's Fable window is nearly gone
        res, _ = self.post(model="claude-sonnet-5-5")
        self.assertEqual(res.getheader("X-Magazine-Account"), "a")      # its weekly window is not

    def test_a_streamed_response_arrives_intact(self):
        chunks = [b"event: message_start\n\n", b"event: content_block_delta\n\n", b"event: message_stop\n\n"]
        stream = (b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n"
                  + b"".join(b"%x\r\n%s\r\n" % (len(c), c) for c in chunks) + b"0\r\n\r\n")
        self.serve(self.orchestrator(a=usage(10, 1)), FakeUpstream(lambda req: stream))
        res, body = self.post()
        self.assertEqual(body, b"".join(chunks))
        res, body = self.post()                 # the connection to the upstream is reused afterwards
        self.assertEqual(body, b"".join(chunks))

    def test_a_refused_account_is_set_aside_only_if_another_one_succeeds(self):
        def handler(req):
            return response(403 if req["hdr"]["authorization"].endswith("-a") else 200)
        orch = self.orchestrator(a=usage(10, 1), b=usage(10, 2), c=usage(100, 3))
        self.serve(orch, FakeUpstream(handler))
        res, _ = self.post()
        self.assertEqual(res.getheader("X-Magazine-Account"), "b")
        self.assertEqual(orch.candidates("claude"), ["b"])

    def test_a_request_every_account_refuses_does_not_bench_them_all(self):
        orch = self.orchestrator(a=usage(10, 1), b=usage(10, 2), c=usage(100, 3))
        self.serve(orch, FakeUpstream(lambda req: response(403)))
        res, _ = self.post()
        self.assertEqual(res.getheader("X-Magazine-Fallback"), "no-account")
        self.assertEqual(orch.candidates("claude"), ["a", "b"])

    def test_codex_requests_get_the_account_id_too(self):
        self.add_account("cx", provider="codex")
        orch = self.orchestrator()
        orch._codex_auth.token_for = lambda slug: ("cx-token", "acct-123")
        self.serve(orch, FakeUpstream(lambda req: response(headers=(
            "x-codex-secondary-used-percent: 42", "x-codex-secondary-window-minutes: 10080",
            "x-codex-secondary-reset-after-seconds: 3600"))))
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(conn.close)
        conn.request("POST", "/codex/backend-api/codex/responses", "{}",
                     {"Authorization": f"Bearer {KEY}", "ChatGPT-Account-Id": "main-account"})
        res = conn.getresponse()
        res.read()
        sent = self.upstream.requests[0]
        self.assertEqual(sent["hdr"]["host"], "chatgpt.com")
        self.assertEqual(sent["hdr"]["authorization"], "Bearer cx-token")
        self.assertEqual(sent["hdr"]["chatgpt-account-id"], "acct-123")
        self.assertEqual(mag.known_limits("cx")["windows"][0]["pct"], 42.0)


class StaleRecords(ServerBase):
    """A limit the server remembers may have ended upstream (a plan upgrade, an early reset).

    2026-12-09: an account upgraded after a 429 stayed out until the old reset time while
    every other account was spent, so conversations fell back to the client's own login.
    """

    def stale(self, pct, days, **kw):
        return {**usage(pct, days, **kw), "ts": time.time() - 600}

    def counted_probe(self):
        calls = []
        self.patch("probe", lambda slug: (calls.append(slug),
                                          dict(self.readings.get(slug) or {"ok": False, "info_unavailable": True}))[1])
        return calls

    def test_a_request_with_nowhere_to_go_re_measures_accounts_recorded_as_spent(self):
        orch = self.orchestrator(a=self.stale(100, 1), b=self.stale(100, 2), c=self.stale(100, 3))
        self.readings["b"] = usage(0, 2)                 # what Anthropic says now
        self.serve(orch)
        res, _ = self.post()
        self.assertEqual(res.status, 200)
        self.assertEqual(res.getheader("X-Magazine-Account"), "b")

    def test_an_account_kept_out_by_an_old_429_comes_back_on_the_spot(self):
        orch = self.orchestrator(a=self.stale(100, 1), b=self.stale(40, 2), c=self.stale(100, 3))
        mag.set_cooldown("b", "five_hour", time.time() + 3 * 3600)
        with mag.edit_state() as st:
            st["cooldowns"]["b"]["set_at"] -= 2 * 3600
        self.readings["b"] = {**usage(0, 2), "five_hour": {"pct": 0.0, "resets_at": time.time() + 5 * 3600}}
        self.serve(orch)
        res, _ = self.post()
        self.assertEqual(res.getheader("X-Magazine-Account"), "b")
        self.assertNotIn("b", mag.state().get("cooldowns") or {})

    def test_the_records_are_not_re_measured_for_every_request_while_the_limit_lasts(self):
        orch = self.orchestrator(a=self.stale(100, 1), b=self.stale(100, 2), c=self.stale(100, 3))
        for slug in ("a", "b", "c"):
            self.readings[slug] = self.stale(100, 1)       # still spent
        calls = self.counted_probe()
        self.serve(orch)
        self.assertEqual(self.post()[0].status, 429)
        self.assertEqual(sorted(calls), ["a", "b", "c"])
        self.assertEqual(self.post()[0].status, 429)
        self.assertEqual(sorted(calls), ["a", "b", "c"])

    def test_a_fresh_record_is_trusted_without_measuring_again(self):
        orch = self.orchestrator(a=usage(100, 1), b=usage(100, 2), c=usage(100, 3))
        calls = self.counted_probe()
        self.serve(orch)
        self.assertEqual(self.post()[0].status, 429)
        self.assertEqual(calls, [])

    def test_a_cooldown_and_a_model_hold_are_lifted_when_the_fresh_reading_has_room(self):
        orch = self.orchestrator(a=usage(40, 1), b=usage(40, 2, fable=100))
        mag.set_cooldown("a", "five_hour", time.time() + 3 * 3600)
        orch.hold("b", "Fable", 3 * DAY, "429")
        self.readings["a"] = {**usage(40, 1), "five_hour": {"pct": 0.0, "resets_at": time.time() + 5 * 3600}}
        self.readings["b"] = usage(40, 2, fable=0)
        orch.refresh("a")
        orch.refresh("b")
        self.assertIn("a", mag.state()["cooldowns"])          # just recorded: the reading may lag behind the 429
        self.assertIn(("b", "Fable"), orch._hold)
        with mag.edit_state() as st:
            st["cooldowns"]["a"]["set_at"] -= mag.ORCH_RELEASE_AFTER
        orch._held_at[("b", "Fable")] -= mag.ORCH_RELEASE_AFTER
        orch.refresh("a")
        orch.refresh("b")
        self.assertNotIn("a", mag.state().get("cooldowns") or {})
        self.assertNotIn(("b", "Fable"), orch._hold)
        self.assertIn("b", orch.candidates("claude", "claude-fable-5-2"))

    def test_a_limit_that_the_fresh_reading_confirms_stays(self):
        orch = self.orchestrator(a=usage(40, 1))
        mag.set_cooldown("a", "five_hour", time.time() + 3 * 3600)
        orch.hold("a", "Fable", 3 * DAY, "429")
        with mag.edit_state() as st:
            st["cooldowns"]["a"]["set_at"] -= mag.ORCH_RELEASE_AFTER
        orch._held_at[("a", "Fable")] -= mag.ORCH_RELEASE_AFTER
        self.readings["a"] = {**usage(40, 1, fable=100), "five_hour": {"pct": 100.0, "resets_at": time.time() + 3 * 3600}}
        orch.refresh("a")
        self.assertIn("a", mag.state()["cooldowns"])
        self.assertIn(("a", "Fable"), orch._hold)

    def test_an_account_chosen_with_mag_use_is_measured_at_once_when_recorded_as_spent(self):
        self.patch("stored_oauth", lambda slug: mag.long_token_oauth(LONG))
        calls = self.counted_probe()
        orch = self.orchestrator(a=usage(100, 1), b=usage(30, 2), c=usage(30, 3))
        self.readings["a"] = usage(0, 1)
        orch._asked = {s: time.time() for s in ("a", "b", "c")}
        orch.tick(3600)
        self.assertEqual(calls, [])
        mag.set_current("claude", "a", manual=True)
        orch.invalidate()
        orch._asked["a"] = time.time() - 2 * mag.ORCH_RELOOK_EVERY
        orch.tick(3600)
        self.assertEqual(calls, ["a"])
        self.assertEqual(orch.pick("claude")["slug"], "a")

    def test_a_long_lived_account_left_out_is_measured_every_round_not_every_half_hour(self):
        self.patch("stored_oauth", lambda slug: mag.long_token_oauth(LONG))
        calls = self.counted_probe()
        orch = self.orchestrator(a=usage(100, 1), b=usage(30, 2))
        self.readings.update(a=usage(100, 1), b=usage(30, 2))
        orch.refresh("a")
        orch.refresh("b")
        self.assertEqual(calls, ["a"])


class ClientRelay(ServerBase):
    """A connected machine: conversations go to the server, everything else straight to the provider."""

    LOCAL = "sk-ant-oat-local-login"

    def setUp(self):
        super().setUp()
        self.srv = self.serve(self.orchestrator(a=usage(10, 5), b=usage(60, 1)))
        self.direct = FakeUpstream(lambda req: response(body=b'{"direct":true}'))
        self.addCleanup(self.direct.close)
        self._kc[(mag.SERVER_SERVICE, "client")] = {"key": KEY}
        with mag.edit_state() as s:
            s["remote"] = {"url": f"http://127.0.0.1:{self.port}"}
        app, relay = socket.socketpair()
        self.addCleanup(app.close)
        threading.Thread(target=self._loop, args=(relay,), daemon=True).start()
        self.app = http.client.HTTPConnection("app")
        self.app.sock = app

    def _loop(self, relay):
        with mock.patch.dict(os.environ, {}, clear=False):
            mag.remote_relay_loop(relay, b"", "claude", lambda tok: tok == self.LOCAL, self.direct.connect)
        relay.close()

    def ask(self, method="POST", path="/v1/messages?beta=true", token=None, body='{"model":"claude-sonnet-5-5"}'):
        self.app.request(method, path, body if method == "POST" else None,
                         {"Authorization": f"Bearer {token or self.LOCAL}", "Host": "api.anthropic.com"})
        res = self.app.getresponse()
        return res, res.read()

    def test_a_conversation_goes_through_the_server_and_the_key_replaces_the_login(self):
        res, body = self.ask()
        self.assertEqual((res.status, body), (200, b'{"ok":true}'))
        self.assertIsNone(res.getheader("X-Magazine-Account"))        # internal marker is not passed on
        self.assertEqual(self.upstream.tokens(), ["sk-ant-oat-b"])
        self.assertEqual(self.direct.requests, [])                    # the local login never left this machine
        self.assertEqual(mag.state()["remote_paying"]["claude"][""]["label"], "b")

    def test_other_requests_go_straight_out_with_the_local_login(self):
        res, body = self.ask("GET", "/api/oauth/profile")
        self.assertEqual(body, b'{"direct":true}')
        self.assertEqual(self.direct.tokens(), [self.LOCAL])
        self.assertEqual(self.upstream.requests, [])
        res, body = self.ask()                                        # same connection, next request
        self.assertEqual(body, b'{"ok":true}')

    def test_a_credential_the_caller_chose_is_left_alone(self):
        logged = []
        self.patch("log", logged.append)
        mag._REMOTE_DIRECT.clear()
        self.ask(token="sk-ant-oat-something-else")
        self.assertEqual(self.direct.tokens(), ["sk-ant-oat-something-else"])
        self.assertEqual(self.upstream.requests, [])
        self.ask(token="sk-ant-oat-something-else")
        self.assertEqual(len([m for m in logged if "サーバーへ回さず" in m]), 1)   # a trace, not one line per request

    def test_a_server_key_that_cannot_be_read_for_a_moment_is_kept(self):
        self.ask()
        self._kc.pop((mag.SERVER_SERVICE, "client"))                  # the keychain does not answer
        mag._REMOTE_KEY[0] = 0.0
        res, body = self.ask()
        self.assertEqual(body, b'{"ok":true}')
        self.assertEqual(self.direct.requests, [])

    def test_an_unreachable_server_falls_back_to_the_local_login(self):
        self.srv.stop()
        res, body = self.ask()
        self.assertEqual((res.status, body), (200, b'{"direct":true}'))
        self.assertEqual(self.direct.tokens(), [self.LOCAL])
        self.assertEqual(self.direct.requests[0]["target"], "/v1/messages?beta=true")

    def test_a_server_that_is_restarting_is_waited_for_instead_of_spending_the_local_login(self):
        self.patch("REMOTE_RETRY_WAITS", (0.05,))
        answers = [response(502, b"bad gateway"),                     # what the tunnel answers while the server is down
                   response(headers=("X-Magazine-Account: b",))]
        restarting = FakeUpstream(lambda req: answers.pop(0))
        self.addCleanup(restarting.close)
        with mag.edit_state() as s:
            s["remote"] = {"url": f"http://127.0.0.1:{restarting.port}"}
        res, body = self.ask()
        self.assertEqual((res.status, body), (200, b'{"ok":true}'))
        self.assertEqual(len(restarting.requests), 2)
        self.assertEqual(self.direct.requests, [])                    # a local login at its limit would have failed for good

    def test_a_server_that_stays_down_falls_back_and_is_left_alone_for_a_while(self):
        self.patch("REMOTE_RETRY_WAITS", (0.05,))
        down = FakeUpstream(lambda req: response(502, b"bad gateway"))
        self.addCleanup(down.close)
        with mag.edit_state() as s:
            s["remote"] = {"url": f"http://127.0.0.1:{down.port}"}
        res, body = self.ask()
        self.assertEqual(body, b'{"direct":true}')
        self.assertEqual(len(down.requests), 2)
        self.ask()
        self.assertEqual(len(down.requests), 2)                       # not asked again for every request

    def test_when_every_account_is_at_its_limit_claude_code_is_told_so(self):
        # この PC のログインで送り直すと、そのログインの上限（別の戻り時刻）で止まって紛らわしい
        for slug in ("a", "b", "c"):
            self.srv.orch._usage[slug] = usage(100, 1)
        res, body = self.ask()
        self.assertEqual(res.status, 429)
        self.assertIn("magazine", json.loads(body)["error"]["message"])
        self.assertIsNone(res.getheader("X-Magazine-Account"))
        self.assertEqual(self.direct.requests, [])
        self.assertNotIn("remote_paying", mag.state())

    def test_no_usable_account_for_another_reason_falls_back_to_the_local_login(self):
        for slug in ("a", "b", "c"):
            self.srv.orch._usage[slug] = {**usage(10, 1), "dead": True}
        res, body = self.ask()
        self.assertEqual(body, b'{"direct":true}')
        self.assertEqual(self.direct.tokens(), [self.LOCAL])

    def test_a_new_key_is_picked_up_on_a_connection_that_is_already_open(self):
        self.ask()
        self._kc[(mag.SERVER_SERVICE, "server")] = {"key": "mgz_rotated"}
        self._kc[(mag.SERVER_SERVICE, "client")] = {"key": "mgz_rotated"}
        self.srv._key = (0.0, None)
        mag._REMOTE_KEY[1] = None
        res, body = self.ask()
        self.assertEqual(body, b'{"ok":true}')
        self.assertEqual(self.direct.requests, [])

    def test_disconnecting_sends_the_next_request_straight_out(self):
        self.ask()
        with mag.edit_state() as s:
            s.pop("remote")
        res, body = self.ask()
        self.assertEqual(body, b'{"direct":true}')

    def test_a_rejected_key_falls_back_to_the_local_login(self):
        self._kc[(mag.SERVER_SERVICE, "server")] = {"key": "mgz_rotated"}
        self.srv._key = (0.0, None)
        res, body = self.ask()
        self.assertEqual(body, b'{"direct":true}')


class RemoteCommands(ServerBase):
    """`mag …` on a connected machine acts on the server's accounts."""

    def connect(self):
        self.srv = self.serve(self.orchestrator(a=usage(10, 5)))
        self._kc[(mag.SERVER_SERVICE, "client")] = {"key": KEY}
        with mag.edit_state() as s:
            s["remote"] = {"url": f"http://127.0.0.1:{self.port}"}

    def run_cli(self, *argv, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "argv", ["mag", *argv]), mock.patch.object(sys, "stdin", io.StringIO(stdin)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = mag.main()
        return rc, out.getvalue(), err.getvalue()

    def test_account_commands_are_run_on_the_server(self):
        self.connect()
        seen = []
        self.patch("server_run_cli", lambda req: (seen.append(req), (200, {"rc": 3, "stdout": "from server\n",
                                                                           "stderr": "warn\n"}))[1])
        rc, out, err = self.run_cli("remove", "b")
        self.assertEqual((rc, out, err), (3, "from server\n", "warn\n"))
        self.assertEqual(seen[0]["argv"], ["remove", "b"])
        self.assertEqual([a["slug"] for a in mag.accounts()], ["a", "b", "c"])   # nothing ran locally

    def test_a_server_slow_to_answer_is_waited_for(self):
        # The server's machine was stalled (out of memory): the first health check gave up after 2 s.
        self.connect()
        self.patch("server_run_cli", lambda req: (200, {"rc": 0, "stdout": "from server\n", "stderr": ""}))
        real, calls = mag.remote_health, []
        self.patch("remote_health", lambda link, timeout=2.0: (calls.append(timeout), len(calls) > 1 and real(link, timeout))[1])
        rc, out, err = self.run_cli("status")
        self.assertEqual((rc, out), (0, "from server\n"), err)
        self.assertIn("waiting for", err)
        self.assertNotIn("no answer", err)

    def test_a_server_that_never_answers_is_reported_after_the_wait(self):
        with mag.edit_state() as s:
            s["remote"] = {"url": "https://mag.example.invalid"}
        calls = []
        self.patch("remote_health", lambda link, timeout=2.0: calls.append(timeout) and False)
        started = time.monotonic()
        err = mag.remote_wait(mag.remote_link(), 1.5)
        self.assertGreaterEqual(time.monotonic() - started, 1.4)
        self.assertIn("no answer", err)
        self.assertIn("waited 1.5 s", err)
        self.assertGreater(len(calls), 1)               # checked again, not only once

    def test_only_account_commands_can_be_run_remotely(self):
        for argv in (["server", "off"], ["connect", "http://x"], ["relay", "off"], ["watch"], [], "limits"):
            status, payload = mag.server_run_cli({"argv": argv})
            self.assertEqual(status, 400, argv)

    def test_the_server_runs_the_command_against_its_own_accounts(self):
        # A real subprocess, kept away from the keychain; the server's own exec flag stops it forwarding again.
        with mag.edit_state() as s:
            s["remote"] = {"url": "http://127.0.0.1:9"}
        with mock.patch.dict(os.environ, {"MAGAZINE_KEYCHAIN": "0"}):
            status, payload = mag.server_run_cli({"argv": ["list"], "lang": "en"})
        self.assertEqual((status, payload["rc"]), (200, 0), payload)
        self.assertIn("3 account(s)", payload["stdout"])

    def test_a_new_sign_in_is_registered_on_the_server(self):
        self.connect()
        self.patch("isolated_login", lambda prov: (oauth("new"), {"email": "new@example.com"}, None))
        sent = []

        def run_on_server(req):
            sent.append(json.loads(req["stdin"]))
            out = io.StringIO()
            with mock.patch.object(sys, "stdin", io.StringIO(req["stdin"])), contextlib.redirect_stdout(out), \
                    mock.patch.dict(os.environ, {"MAGAZINE_SERVER_EXEC": "1"}):
                rc = mag.cmd_register_stdin()
            return 200, {"rc": rc, "stdout": out.getvalue(), "stderr": ""}
        self.patch("server_run_cli", run_on_server)
        rc, out, _ = self.run_cli("login", "claude", "fresh")
        self.assertEqual(rc, 0)
        self.assertIn("added: fresh", out)
        self.assertEqual([r.get("check", False) for r in sent], [True, False])
        self.assertEqual(sent[1]["cred"]["refreshToken"], "rt-new")
        self.assertEqual(mag.resolve_account("fresh")[0]["email"], "new@example.com")
        self.assertEqual(self._kc[(mag.MAG_SERVICE, "new-example-com")]["claudeAiOauth"]["refreshToken"], "rt-new")

    def test_the_login_this_machine_uses_is_not_handed_to_the_server(self):
        self.connect()
        rc, _out, err = self.run_cli("add", "mine")
        self.assertEqual(rc, 1)
        self.assertIn("mag login claude mine", err)

    def test_push_moves_saved_accounts_but_keeps_the_one_in_use(self):
        self.connect()
        self.patch("current_oauth", lambda: oauth("a"))        # this machine is signed in as a
        self.patch("sync_live_credentials", lambda: None)
        self.patch("codex_sync_live", lambda: None)
        self.patch("codex_live_auth", lambda: None)
        pushed = []
        self.patch("remote_cli", lambda argv, stdin=None: (pushed.append(json.loads(stdin)), 0)[1])
        self._kc[(mag.MAG_SERVICE, "b")] = {"claudeAiOauth": oauth("b")}
        with mag.edit_state() as s:
            s.pop("server")                                    # this machine is a client only
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = mag.cmd_push(argparse.Namespace(aliases=[], yes=True))
        self.assertEqual(rc, 0)
        self.assertEqual(sorted(p["alias"] for p in pushed), ["b", "c"])
        self.assertEqual([a["slug"] for a in mag.accounts()], ["a"])
        self.assertNotIn((mag.MAG_SERVICE, "b"), self._kc)
        self.assertIn("the server borrows it", out.getvalue())

    def run_registration_in_process(self):
        """Stand in for the server's `mag _register` subprocess."""
        def run_on_server(req):
            out = io.StringIO()
            with mock.patch.object(sys, "stdin", io.StringIO(req["stdin"])), contextlib.redirect_stdout(out), \
                    contextlib.redirect_stderr(out), mock.patch.dict(os.environ, {"MAGAZINE_SERVER_EXEC": "1"}):
                rc = mag.cmd_register_stdin()
            return 200, {"rc": rc, "stdout": out.getvalue(), "stderr": ""}
        self.patch("server_run_cli", run_on_server)

    def test_the_sign_in_this_machine_uses_is_lent_without_its_refresh_token(self):
        self.connect()
        self.run_registration_in_process()
        live = {**oauth("mine"), "subscriptionType": "max"}
        self.patch("current_oauth", lambda: dict(live))
        self.patch("codex_live_auth", lambda: None)
        self.patch("identify_claude_token", lambda tok: "mine@example.com")
        mag._LEND.clear()
        self.assertEqual(mag.lend_one("claude"), "lent")
        acct = mag.resolve_account("mine")[0]
        self.assertTrue(acct["lent"])
        self.assertEqual(acct["subscription"], "max")
        stored = self._kc[(mag.MAG_SERVICE, acct["slug"])]["claudeAiOauth"]
        self.assertEqual(stored["accessToken"], "sk-ant-oat-mine")
        self.assertNotIn("refreshToken", stored)                 # only this machine may renew it
        self.assertEqual(mag.state()["remote_lent"], {"claude": "mine@example.com"})
        # the server can pay with it
        self.patch("stored_oauth", lambda slug: (self._kc.get((mag.MAG_SERVICE, slug)) or {}).get("claudeAiOauth")
                   or oauth(slug))
        self.srv.orch._usage.update(a=usage(100, 1), b=usage(100, 1), c=usage(100, 1))
        res, _ = self.post()
        self.assertEqual(self.upstream.tokens(), ["sk-ant-oat-mine"])

        # Claude Code renewed its login: the service hands the new token over
        live["accessToken"] = "sk-ant-oat-mine-2"
        mag._LEND["claude"]["checked"] = 0.0
        mag.lend_tick()
        self.post()
        self.assertEqual(self.upstream.tokens()[-1], "sk-ant-oat-mine-2")

        # disconnecting takes it back
        mag.lend_take_back()
        self.assertIsNone(mag.find_account(acct["slug"]))

    def test_a_sign_in_the_server_owns_is_not_replaced_by_a_lent_one(self):
        self.connect()
        self.run_registration_in_process()
        self._kc[(mag.MAG_SERVICE, mag.slug_for("claude", "own@example.com"))] = {"claudeAiOauth": oauth("own")}
        mag.save_accounts(mag.accounts() + [{"slug": mag.slug_for("claude", "own@example.com"), "provider": "claude",
                                             "email": "own@example.com", "label": "own"}])
        self.patch("current_oauth", lambda: oauth("laptop"))
        self.patch("identify_claude_token", lambda tok: "own@example.com")
        mag._LEND.clear()
        self.assertEqual(mag.lend_one("claude"), "owned")
        slug = mag.slug_for("claude", "own@example.com")
        self.assertEqual(self._kc[(mag.MAG_SERVICE, slug)]["claudeAiOauth"]["refreshToken"], "rt-own")
        self.assertNotIn("lent", mag.find_account(slug))
        mag.lend_withdraw("claude", {"email": "own@example.com"})    # taking back never removes an owned one
        self.assertIsNotNone(mag.find_account(slug))

    def test_signing_in_for_the_server_replaces_a_lent_sign_in(self):
        with contextlib.redirect_stdout(io.StringIO()):
            mag.lend_register("claude", "mine", {"accessToken": "at", "refreshToken": "must-not-be-kept",
                                                 "expiresAt": FUTURE}, {"email": "mine@example.com"}, "laptop")
            slug = mag.slug_for("claude", "mine@example.com")
            self.assertEqual(mag.find_account(slug)["lent"], "laptop")
            self.assertNotIn("refreshToken", self._kc[(mag.MAG_SERVICE, slug)]["claudeAiOauth"])
            mag.login_register("claude", "mine", oauth("mine"), {"email": "mine@example.com"})
        self.assertNotIn("lent", mag.find_account(slug))
        self.assertEqual(self._kc[(mag.MAG_SERVICE, slug)]["claudeAiOauth"]["refreshToken"], "rt-mine")

    def test_the_servers_own_codex_sign_in_is_renewed_before_it_expires_without_a_conversation(self):
        import base64

        def auth(rt, exp_in):
            claims = base64.urlsafe_b64encode(json.dumps({"exp": time.time() + exp_in}).encode()).decode().rstrip("=")
            return {"tokens": {"access_token": f"h.{claims}.s", "refresh_token": rt, "account_id": "acct"}}

        for slug in ("own-soon", "own-later", "lent-soon"):
            self.add_account(slug, provider="codex")
        accs = mag.accounts()
        next(a for a in accs if a["slug"] == "lent-soon")["lent"] = "laptop"
        mag.save_accounts(accs)
        for slug, days in (("own-soon", 1), ("own-later", 9), ("lent-soon", 1)):
            mag.codex_store_auth(slug, auth(f"rt-{slug}", days * DAY))
        renewed = []

        def refresh(a, timeout=20):
            renewed.append(a["tokens"]["refresh_token"])
            return auth(a["tokens"]["refresh_token"] + "-next", 10 * DAY), None
        self.patch("codex_refresh", refresh)
        orch = self.orchestrator()
        orch._codex_auth._tokens["own-soon"] = ("stale", "acct", time.time() + DAY)
        orch.renew_codex()
        self.assertEqual(renewed, ["rt-own-soon"])                    # not the one with days left, not the lent one
        self.assertEqual(mag.codex_stored_auth("own-soon")["tokens"]["refresh_token"], "rt-own-soon-next")
        self.assertNotIn("own-soon", orch._codex_auth._tokens)        # the next conversation uses the new token
        orch.renew_codex()
        self.assertEqual(renewed, ["rt-own-soon"])                    # renewed once: it is no longer due

    def test_a_codex_sign_in_rejected_before_its_expiry_is_renewed_at_once(self):
        # ChatGPT が、期限まで日数の残るトークンを「expired」の 401 で断り始めた（2026-12-12）
        import base64

        def auth(rt, exp_in):
            claims = base64.urlsafe_b64encode(json.dumps({"exp": time.time() + exp_in}).encode()).decode().rstrip("=")
            return {"tokens": {"access_token": f"h.{claims}.s", "refresh_token": rt, "account_id": "acct"}}

        self.add_account("cx", provider="codex")
        mag.codex_store_auth("cx", auth("rt", 6 * DAY))
        renewed = []

        def refresh(a, timeout=20):
            renewed.append(a["tokens"]["refresh_token"])
            return auth(a["tokens"]["refresh_token"] + "-next", 10 * DAY), None
        self.patch("codex_refresh", refresh)
        orch = self.orchestrator()
        orch.renew_codex()
        self.assertEqual(renewed, [])                                  # six days left: not due by its expiry
        pick = {"slug": "cx", "pool": "", "model": None}
        self.assertEqual(orch.observe("codex", pick, 401, {}), "401")
        self.assertEqual(orch.candidates("codex"), [])
        orch.tick(3600)
        self.assertEqual(renewed, ["rt"])
        self.assertEqual(mag.codex_stored_auth("cx")["tokens"]["refresh_token"], "rt-next")
        self.assertEqual(orch.candidates("codex"), ["cx"])             # back in use with the new sign-in
        orch.observe("codex", pick, 401, {})
        orch.tick(3600)
        self.assertEqual(renewed, ["rt"])                              # refresh tokens are single-use: not again within 10 minutes

    def test_a_codex_sign_in_that_cannot_be_renewed_is_reported_once_an_hour(self):
        import base64
        claims = base64.urlsafe_b64encode(json.dumps({"exp": time.time() + DAY}).encode()).decode().rstrip("=")
        self.add_account("cx", provider="codex")
        mag.codex_store_auth("cx", {"tokens": {"access_token": f"h.{claims}.s", "refresh_token": "rt", "account_id": "acct"}})
        self.patch("codex_refresh", lambda a, timeout=20: (None, "refresh token expired"))
        logged = []
        self.patch("log", logged.append)
        orch = self.orchestrator()
        orch.renew_codex()
        orch.renew_codex()
        self.assertEqual(len([m for m in logged if "更新できません" in m]), 1)
        self.assertEqual(mag.codex_stored_auth("cx")["tokens"]["refresh_token"], "rt")

    def codex_spent_on_record(self):
        """A Codex account the server read at 100% days ago (2026-12-15), and whose week has started again since."""
        import base64
        claims = base64.urlsafe_b64encode(json.dumps({"exp": time.time() + 4 * DAY}).encode()).decode().rstrip("=")
        self.add_account("cx", provider="codex")
        mag.codex_store_auth("cx", {"tokens": {"access_token": f"h.{claims}.s", "refresh_token": "rt", "account_id": "acct"}})
        mag.record_limits("cx", {"windows": [{"pct": 100, "window_minutes": 10080, "resets_at": time.time() + 4 * DAY}],
                                 "ts": time.time() - DAY})
        week_left = {"windows": [{"key": "primary", "pct": 24.0, "window_minutes": 10080,
                                  "resets_at": time.time() + 6 * DAY}], "ts": time.time()}
        return week_left

    def test_a_codex_account_held_back_by_an_old_reading_is_measured_again(self):
        week_left = self.codex_spent_on_record()
        probed = []
        self.patch("codex_probe", lambda slug, timeout=15: (probed.append(slug), week_left)[1])
        orch = self.orchestrator()
        self.assertEqual(orch.candidates("codex"), [])
        orch.poll()
        self.assertEqual(probed, ["cx"])
        self.assertEqual(orch.candidates("codex"), ["cx"])
        orch.poll()
        self.assertEqual(probed, ["cx"])                               # one with room left is not measured again

    def test_a_codex_reading_that_fails_renews_the_sign_in_and_measures_again(self):
        # 2026-12-17: a plan change reset the week and the server's token was refused as "token_expired"
        week_left = self.codex_spent_on_record()
        readings = [{"error": "could not read current usage"}, week_left]
        self.patch("codex_probe", lambda slug, timeout=15: readings.pop(0))
        renewed = []

        def refresh(a, timeout=20):
            renewed.append(a["tokens"]["refresh_token"])
            return {"tokens": {**a["tokens"], "refresh_token": "rt-next"}}, None
        self.patch("codex_refresh", refresh)
        orch = self.orchestrator()
        orch.poll()
        self.assertEqual((renewed, orch.candidates("codex")), ([], []))
        orch.tick(3600)
        self.assertEqual(renewed, ["rt"])
        self.assertEqual(mag.codex_stored_auth("cx")["tokens"]["refresh_token"], "rt-next")
        self.assertEqual(orch.candidates("codex"), ["cx"])
        self.assertEqual(readings, [])

    def test_a_renewed_codex_sign_in_updates_the_plan_shown(self):
        import base64

        def jwt(claims):
            return "h." + base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=") + ".s"

        def auth(plan, rt):
            return {"tokens": {"access_token": jwt({"exp": time.time() + 9 * DAY}), "refresh_token": rt, "account_id": "acct",
                               "id_token": jwt({"email": "cx@example.com",
                                                "https://api.openai.com/auth": {"chatgpt_plan_type": plan}})}}
        self.add_account("cx", provider="codex")
        accs = mag.accounts()
        next(a for a in accs if a["slug"] == "cx")["plan"] = "pro"
        mag.save_accounts(accs)
        mag.codex_store_auth("cx", auth("pro", "rt"))
        self.patch("codex_refresh", lambda a, timeout=20: (auth("promax", "rt-next"), None))
        _auth, dead, checked = mag.codex_fresh_locked("cx", verify=True)
        self.assertEqual((dead, checked), (None, True))
        self.assertEqual(mag.find_account("cx")["plan"], "promax")

    def test_a_lent_codex_sign_in_keeps_no_refresh_token(self):
        with contextlib.redirect_stdout(io.StringIO()):
            mag.lend_register("codex", "cx", {"tokens": {"access_token": "at", "refresh_token": "no", "account_id": "acct"}},
                              {"email": "cx@example.com", "plan": "plus", "account_id": "acct"}, "laptop")
        slug = mag.slug_for("codex", "cx@example.com")
        self.assertEqual(self._kc[(mag.CODEX_MAG_SERVICE, slug)]["tokens"], {"access_token": "at", "account_id": "acct"})
        self.assertEqual(mag.find_account(slug)["plan"], "plus")

    def test_a_failed_push_keeps_the_account_here(self):
        self.connect()
        self.patch("current_oauth", lambda: None)
        self.patch("sync_live_credentials", lambda: None)
        self.patch("codex_sync_live", lambda: None)
        self.patch("codex_live_auth", lambda: None)
        self.patch("remote_cli", lambda argv, stdin=None: 1)
        with mag.edit_state() as s:
            s.pop("server")
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            rc = mag.cmd_push(argparse.Namespace(aliases=["b"], yes=True))
        self.assertEqual(rc, 1)
        self.assertEqual(len(mag.accounts()), 3)


class Modes(ServerBase):
    """What changes on the server machine, and on a connected one."""

    def test_use_on_the_server_pins_without_touching_any_login(self):
        self.patch("install_oauth", lambda o: self.fail("the server must not install a login"))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = mag.cmd_load(argparse.Namespace(alias="b", auto=False))
        self.assertEqual(rc, 0)
        self.assertIn("pinned: b", out.getvalue())
        self.assertTrue(mag.manually_selected("b"))
        with contextlib.redirect_stdout(out):
            mag.cmd_load(argparse.Namespace(alias=None, auto=True))
        self.assertFalse(mag.manually_selected("b"))

    def test_next_on_the_server_pins_the_following_account_in_order(self):
        self.orchestrator(a=usage(10, 5), b=usage(60, 1), c=usage(5, 3)).save()
        mag.set_current("claude", "b")
        with contextlib.redirect_stdout(io.StringIO()):
            rc = mag.cmd_next(argparse.Namespace(provider="claude", no_probe=True))
        self.assertEqual(rc, 0)
        self.assertTrue(mag.manually_selected("c"))

    @unittest.skipIf(mag.IS_WINDOWS, "the relay is not available on Windows")
    def test_connect_checks_the_key_and_routes_conversations(self):
        self.serve(self.orchestrator(a=usage(10, 5)))
        with mag.edit_state() as s:
            s.pop("server")
        turned_on = []
        self.patch("current_oauth", lambda: oauth("local"))
        self.patch("codex_live_auth", lambda: None)
        self.patch("relay_turn_on", lambda **kw: (turned_on.append(kw), 0)[1])
        url = f"http://127.0.0.1:{self.port}"
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            rc = mag.cmd_connect(argparse.Namespace(url=url, key="mgz_wrong", server_port=None, tunnel_port=None))
        self.assertEqual(rc, 1)
        self.assertIn("rejected the key", err.getvalue())
        self.assertIsNone(mag.remote_conf())
        self.assertEqual(turned_on, [])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = mag.cmd_connect(argparse.Namespace(url=url, key=KEY, server_port=None, tunnel_port=None))
        self.assertEqual(rc, 0, out.getvalue())
        self.assertIn("claude 3", out.getvalue())
        self.assertEqual(mag.remote_conf()["url"], url)
        self.assertEqual(turned_on, [{"operation": "mag connect"}])

    @unittest.skipIf(mag.IS_WINDOWS, "the relay is not available on Windows")
    def test_disconnect_restores_routing_without_installing_a_stale_login(self):
        self.patch("install_oauth", lambda o: self.fail("disconnect must not replace the login"))
        self.patch("current_oauth", lambda: oauth("local"))
        self.patch("identify_claude_token", lambda tok: None)
        self.patch("codex_sync_live", lambda: None)
        self.patch("agy_sync_live", lambda: None)
        with mag.edit_state() as s:
            s.pop("server")
            s["remote"] = {"url": "http://127.0.0.1:9"}
        self._kc[(mag.SERVER_SERVICE, "client")] = {"key": KEY}
        mag.set_relay_enabled(True)
        mag.set_current("claude", "b")
        with contextlib.redirect_stdout(io.StringIO()):
            rc = mag.cmd_disconnect(argparse.Namespace())
        self.assertEqual(rc, 0)
        self.assertIsNone(mag.remote_conf())
        self.assertFalse(mag.relay_enabled())
        self.assertNotIn((mag.SERVER_SERVICE, "client"), self._kc)

    def test_an_ssh_url_becomes_a_local_port_forward(self):
        cmd = mag.tunnel_command({"url": "ssh://owner@kiyose", "tunnel_port": 5001, "server_port": 5002})
        self.assertEqual(cmd[0], "ssh")
        self.assertEqual(cmd[cmd.index("-L") + 1], "127.0.0.1:5001:127.0.0.1:5002")
        self.assertEqual(cmd[-1], "owner@kiyose")
        link = mag.RemoteLink({"url": "ssh://owner@kiyose", "tunnel_port": 5001}, KEY)
        self.assertEqual((link.host, link.port, link.tls), ("127.0.0.1", 5001, False))
        self.assertIsNone(mag.tunnel_command({"url": "https://magazine.example.com"}))
        link = mag.RemoteLink({"url": "https://magazine.example.com/mag"}, KEY)
        self.assertEqual((link.host, link.port, link.tls, link.base), ("magazine.example.com", 443, True, "/mag"))

    def test_the_tunnel_is_opened_and_reopened_by_the_background_service(self):
        srv = self.serve(self.orchestrator(a=usage(10, 5)))
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            local = probe.getsockname()[1]
        forwarder = (                                  # stands in for `ssh -N -L local:127.0.0.1:far host`
            "import socket,sys,threading\n"
            "l=socket.socket(); l.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
            "l.bind(('127.0.0.1', int(sys.argv[1]))); l.listen(8)\n"
            "def pipe(a,b):\n"
            "    try:\n"
            "        while (d:=a.recv(65536)): b.sendall(d)\n"
            "    except OSError: pass\n"
            "    finally: b.close()\n"
            "while True:\n"
            "    c,_=l.accept(); u=socket.create_connection(('127.0.0.1', int(sys.argv[2])))\n"
            "    threading.Thread(target=pipe,args=(c,u),daemon=True).start()\n"
            "    threading.Thread(target=pipe,args=(u,c),daemon=True).start()\n")
        self.patch("tunnel_command", lambda conf: [sys.executable, "-c", forwarder, str(local), str(self.port)]
                   if conf and conf.get("url", "").startswith("ssh://") else None)
        self._kc[(mag.SERVER_SERVICE, "client")] = {"key": KEY}
        with mag.edit_state() as s:
            s["remote"] = {"url": "ssh://server", "tunnel_port": local}
        mag._TUNNEL.update({"proc": None, "cmd": None, "tried": 0.0, "started": 0.0, "quiet": False})
        self.addCleanup(mag.tunnel_stop)
        link = mag.remote_link()
        self.assertFalse(mag.remote_health(link, 0.3))

        def wait_healthy():
            until = time.time() + 5
            while time.time() < until and not mag.remote_health(link, 0.3):
                time.sleep(0.05)
            return mag.remote_health(link, 0.5)

        mag.tunnel_supervise()
        first = mag._TUNNEL["proc"]
        self.assertIsNotNone(first)
        self.assertTrue(wait_healthy())
        mag.tunnel_supervise()
        self.assertIs(mag._TUNNEL["proc"], first)              # healthy: left alone
        first.kill()
        first.wait()
        mag._TUNNEL["started"] -= 60                           # it had been up for a while
        mag.tunnel_supervise()                                 # notices it died
        mag._TUNNEL["tried"] = 0.0
        mag.tunnel_supervise()
        self.assertIsNot(mag._TUNNEL["proc"], first)
        self.assertTrue(wait_healthy())
        with mag.edit_state() as s:
            s.pop("remote")                                    # disconnected: the tunnel goes away
        second = mag._TUNNEL["proc"]
        mag.tunnel_supervise()
        self.assertIsNone(mag._TUNNEL["proc"])
        self.assertIsNotNone(second.poll())
        del srv

    def test_antigravity_sign_in_is_handed_to_the_client(self):
        self.add_account("agy1", provider="antigravity")
        cred = {"token": {"refresh_token": "g-rt"}, "auth_method": "consumer", "id_token_email": "g@example.com"}
        self._kc[(mag.AGY_MAG_SERVICE, "agy1")] = cred
        srv = self.serve(self.orchestrator())
        status, payload = srv.agy({"action": "credential", "model": "gemini 4 neon"})
        self.assertEqual((status, payload["slug"], payload["cred"]), (200, "agy1", cred))
        status, _ = srv.agy({"action": "usage", "slug": "agy1", "ts": 5,
                             "windows": [{"label": "Gemini weekly", "pct": 99.0, "kind": "seven_day",
                                          "resets_at": time.time() + DAY, "group": "Gemini Models"}]})
        self.assertEqual(status, 200)
        self.assertEqual(srv.agy({"action": "credential", "model": "gemini 4 neon"})[0], 404)
        self.assertEqual(srv.agy({"action": "usage", "slug": "a", "windows": []})[0], 400)


LONG = "sk-ant-oat01-" + "x" * 80


def long_headers(pct, reset):
    return {"anthropic-ratelimit-unified-7d-utilization": str(pct / 100.0),
            "anthropic-ratelimit-unified-7d-reset": f"{reset:.0f}",
            "anthropic-ratelimit-unified-7d-status": "allowed",
            "anthropic-ratelimit-unified-overage-status": "rejected"}


class LongLivedToken(ServerBase):
    """A token from `claude setup-token`: a year long, no refresh, usage read from conversation headers."""

    def register(self, alias, token=LONG, headers=None, status=200, email=None):
        self.patch("inference_probe", lambda tok, timeout=30.0, **kw: (status, headers or {}))
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = mag.long_token_register(alias, mag.long_token_oauth(token), email)
        return rc, out.getvalue(), err.getvalue()

    def test_a_new_account_is_registered_from_the_token_and_the_email_alone(self):
        reset = time.time() + 5 * DAY
        write = {}
        self.patch("store_oauth", lambda slug, o: write.update({slug: o}))
        mag.write_json(mag.ORCH_USAGE_PATH, {s: usage(24, 3) for s in ("a", "b", "c")})
        rc, out, err = self.register("imagegen", headers=long_headers(0, reset), email="new@example.com")
        self.assertEqual(rc, 0, err)
        slug = mag.slug_for("claude", "new@example.com")
        entry = mag.find_account(slug)
        self.assertEqual((entry["label"], entry["email"], entry["provider"]), ("imagegen", "new@example.com", "claude"))
        self.assertTrue(write[slug]["longLived"])
        self.assertIn("imagegen", out)

    def test_a_new_account_is_refused_when_the_token_belongs_to_a_registered_one(self):
        # The email cannot be checked; a token copied from another account must not be registered twice.
        reset = time.time() + 3 * DAY
        self.patch("store_oauth", lambda slug, o: self.fail("must not store"))
        mag.write_json(mag.ORCH_USAGE_PATH, {"b": {**usage(24, 3), "seven_day": {"pct": 24, "resets_at": reset}}})
        self.patch("probe", lambda slug: {"ok": False})
        rc, _out, err = self.register("imagegen", headers=long_headers(25, reset), email="new@example.com")
        self.assertEqual(rc, 1)
        self.assertIn("b", err)
        self.assertIsNone(mag.find_account(mag.slug_for("claude", "new@example.com")))

    def test_a_new_account_needs_a_free_alias_and_a_working_token(self):
        self.patch("store_oauth", lambda slug, o: self.fail("must not store"))
        self.patch("probe", lambda slug: {"ok": False})
        headers = long_headers(0, time.time() + DAY)
        self.assertEqual(self.register("a", headers=headers, email="new@example.com")[0], 1)
        self.assertEqual(self.register("new", status=401, email="new@example.com")[0], 1)
        self.assertEqual(self.register("new", headers=headers, email="not-an-email")[0], 1)
        rc, _out, err = self.register("nobody", headers=headers)
        self.assertEqual(rc, 1)
        self.assertIn("--email", err)

    def test_the_email_reaches_the_server_and_is_only_accepted_with_a_token(self):
        seen = []
        self.patch("long_token_register", lambda alias, oauth, email=None: seen.append((alias, email)) or 0)
        req = {"provider": "claude", "alias": "imagegen", "long_lived": True,
               "cred": {"accessToken": LONG}, "email": "new@example.com"}
        with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(req))):
            self.assertEqual(mag.cmd_register_stdin(), 0)
        with mock.patch.object(sys, "stdin", io.StringIO(json.dumps({**req, "email": 5}))), \
             contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(mag.cmd_register_stdin(), 2)
        self.assertEqual(seen, [("imagegen", "new@example.com")])
        args = mag.argparse.Namespace(provider="claude", alias="x", token=False, email="new@example.com")
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(mag.cmd_login(args), 1)
        self.assertIn("--token", err.getvalue())

    def test_an_email_that_is_already_registered_gets_the_token_attached_instead(self):
        reset = time.time() + 3 * DAY
        write = {}
        self.patch("store_oauth", lambda slug, o: write.update({slug: o}))
        self.add_account(mag.slug_for("claude", "old@example.com"), email="old@example.com", label="old")
        slug = mag.slug_for("claude", "old@example.com")
        mag.write_json(mag.ORCH_USAGE_PATH, {slug: {**usage(24, 3), "seven_day": {"pct": 24, "resets_at": reset}}})
        rc, _out, err = self.register("whatever", headers=long_headers(25, reset), email="old@example.com")
        self.assertEqual(rc, 0, err)
        self.assertTrue(write[slug]["longLived"])
        self.assertEqual(mag.find_account(slug)["label"], "old")
        self.assertIsNone(mag.find_account("whatever"))

    def test_the_token_replaces_the_accounts_sign_in_and_ends_lending(self):
        reset = time.time() + 3 * DAY
        write = {}
        self.patch("store_oauth", lambda slug, o: write.update({slug: o}))
        accs = mag.accounts()
        accs[0]["lent"] = "laptop"
        mag.save_accounts(accs)
        mag.write_json(mag.ORCH_USAGE_PATH, {"a": {**usage(24, 3), "seven_day": {"pct": 24, "resets_at": reset}}})
        rc, out, err = self.register("a", headers=long_headers(25, reset))
        self.assertEqual(rc, 0, err)
        self.assertIn("a:", out)
        self.assertTrue(write["a"]["longLived"])
        self.assertNotIn("refreshToken", write["a"])
        self.assertGreater(write["a"]["expiresAt"] / 1000, time.time() + 360 * DAY)
        self.assertNotIn("lent", mag.find_account("a"))

    def test_a_token_from_another_account_is_refused(self):
        mag.write_json(mag.ORCH_USAGE_PATH, {"a": usage(24, 3)})
        self.patch("store_oauth", lambda slug, o: self.fail("must not store"))
        rc, _out, err = self.register("a", headers=long_headers(80, time.time() + 6 * DAY))
        self.assertEqual(rc, 1)
        self.assertIn("a", err)

    def test_a_refused_token_or_unknown_account_is_not_stored(self):
        self.patch("store_oauth", lambda slug, o: self.fail("must not store"))
        self.assertEqual(self.register("a", status=401)[0], 1)
        self.assertEqual(self.register("nobody", headers=long_headers(1, time.time() + DAY))[0], 1)

    def test_usage_is_read_from_a_one_token_conversation(self):
        reset = time.time() + 2 * DAY
        self.patch("stored_oauth", lambda slug: mag.long_token_oauth(LONG))
        self.patch("inference_probe", lambda tok, timeout=30.0, **kw: (200, long_headers(40, reset)))
        real = mag.probe_long("a", mag.long_token_oauth(LONG), {"ok": False})
        self.assertTrue(real["ok"])
        self.assertEqual(real["seven_day"]["pct"], 40.0)
        self.assertAlmostEqual(real["seven_day"]["resets_at"], reset, delta=1)
        self.assertFalse(real["metered"]["enabled"])

    def test_a_revoked_or_expired_token_marks_the_account_dead(self):
        self.patch("inference_probe", lambda tok, timeout=30.0, **kw: (401, {}))
        self.assertTrue(mag.probe_long("a", mag.long_token_oauth(LONG), {})["dead"])
        old = {**mag.long_token_oauth(LONG), "expiresAt": (time.time() - 1) * 1000}
        self.assertTrue(mag.probe_long("a", old, {})["dead"])

    def test_the_server_does_not_spend_a_request_while_conversations_keep_the_reading_fresh(self):
        self.patch("stored_oauth", lambda slug: mag.long_token_oauth(LONG))
        calls = []
        self.patch("probe", lambda slug: (calls.append(slug), usage(10, 2))[1])
        orch = self.orchestrator(a={**usage(30, 2), "ts": 0, "seen": time.time()})
        orch.refresh("a")
        self.assertEqual(calls, [])
        orch._usage["a"]["seen"] = time.time() - 2 * mag.LONG_PROBE_EVERY
        orch.refresh("a")
        self.assertEqual(calls, ["a"])

    def test_a_model_window_is_learned_from_a_conversation_when_no_usage_api_names_it(self):
        # A long-lived token cannot read the usage API, the only place that names "Fable".
        reset = time.time() + 2 * DAY
        self.patch("stored_oauth", lambda slug: mag.long_token_oauth(LONG))
        measured = []
        self.patch("probe", lambda slug: (measured.append(slug), usage(40, 3))[1])
        orch = self.orchestrator(a=usage(40, 1), b=usage(40, 3))
        self.assertEqual(orch.pool_of("claude", "claude-fable-5-2"), "")
        self.serve(orch, FakeUpstream(lambda req: response(headers=(
            "anthropic-ratelimit-unified-7d-utilization: 0.41", f"anthropic-ratelimit-unified-7d-reset: {reset:.0f}",
            "anthropic-ratelimit-unified-7d_oi-utilization: 0.33",
            f"anthropic-ratelimit-unified-7d_oi-reset: {reset:.0f}"))))
        res, _ = self.post(model="claude-fable-5-2", extra={"User-Agent": "claude-cli/2.1.337 (external, cli)"})
        self.assertEqual(res.getheader("X-Magazine-Pool"), "Fable")
        self.assertEqual(orch._usage["a"]["scoped"], [{"model": "Fable", "pct": 33.0, "resets_at": float(f"{reset:.0f}")}])
        self.assertEqual(orch.pool_of("claude", "claude-fable-5-2"), "Fable")
        self.assertEqual(orch.pool_of("claude", "claude-sonnet-5-5"), "")
        learned = mag.known_pools()["Fable"]
        self.assertEqual((learned["model"], learned["ua"]), ("claude-fable-5-2", "claude-cli/2.1.337 (external, cli)"))
        # Every account's Fable window is now measured, even ones read a moment ago.
        orch.tick(3600)
        deadline = time.time() + 3            # the server's own loop may have picked the work up first
        while set(measured) != {"a", "b", "c"} and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(set(measured), {"a", "b", "c"})
        self.assertEqual(mag.Orchestrator().pool_of("claude", "claude-fable-5-2"), "Fable")   # survives a restart

    def test_a_known_model_window_is_measured_with_that_model(self):
        reset = time.time() + 2 * DAY
        mag.write_json(mag.ORCH_POOLS_PATH, {"Fable": {"model": "claude-fable-5-2", "ua": "claude-cli/9", "ts": 1}})
        sent = []

        def fake(tok, timeout=30.0, model=None, ua=None):
            sent.append((model, ua))
            extra = {"anthropic-ratelimit-unified-7d_oi-utilization": "0.6",
                     "anthropic-ratelimit-unified-7d_oi-reset": f"{reset:.0f}"} if model else {}
            return 200, {**long_headers(40, reset), **extra}
        self.patch("inference_probe", fake)
        got = mag.probe_long("a", mag.long_token_oauth(LONG), {"ok": False})
        self.assertEqual(sent, [(None, None), ("claude-fable-5-2", "claude-cli/9")])
        self.assertEqual(got["scoped"], [{"model": "Fable", "pct": 60.0, "resets_at": float(f"{reset:.0f}")}])

    def test_a_model_window_that_could_not_be_measured_keeps_its_last_reading(self):
        self.patch("stored_oauth", lambda slug: mag.long_token_oauth(LONG))
        self.readings["a"] = usage(50, 2)                      # the measurement came back without Fable
        orch = self.orchestrator()
        orch._usage["a"] = {**usage(40, 2, fable=70), "ts": 0}
        orch.refresh("a")
        self.assertEqual(orch._usage["a"]["seven_day"]["pct"], 50)
        self.assertEqual([sc["pct"] for sc in orch._usage["a"]["scoped"]], [70])

    def test_list_shows_when_a_sign_in_ends(self):
        self.patch("stored_oauth", lambda slug: {**oauth(slug), "refreshTokenExpiresAt": (time.time() + 3 * DAY) * 1000})
        self.assertIn("mag login claude", mag.sign_in_note("claude", "a"))
        self.patch("stored_oauth", lambda slug: mag.long_token_oauth(LONG))
        note = mag.sign_in_note("claude", "a")
        self.assertNotIn("⚠", note)
        self.assertEqual(mag.sign_in_note("codex", "a"), "")
