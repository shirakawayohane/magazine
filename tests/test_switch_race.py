"""The monitor's reconcile must not undo an account switch that is still in progress."""
import threading

from test_mag import Base, mag


class ReconcileDuringManualSwitch(Base):
    def setUp(self):
        super().setUp()
        for slug in ("main", "spare"):
            self.add_account(slug)
        self.live = {"accessToken": "sk-ant-main", "refreshToken": "rt-main"}
        self.patch("stored_oauth", lambda slug: {"accessToken": f"sk-ant-{slug}",
                                                 "refreshToken": f"rt-{slug}"})
        self.patch("sync_live_credentials", lambda: None)
        self.patch("ensure_fresh", lambda slug, oauth: oauth)
        self.patch("install_oauth", lambda oauth: self.live.update(oauth))
        self.patch("relay_enabled", lambda: False)
        self.patch("codex_sync_live", lambda: None)
        self.patch("agy_sync_live", lambda: None)
        mag.set_current("claude", "main")

    def test_manual_switch_survives_a_reconcile_that_read_the_old_slot(self):
        # The monitor reads the slot just before `mag use spare` installs the new
        # credential. Without exclusion the switch then finishes, the monitor sees
        # state=spare but slot=main, writes main back, and the manual mark is lost.
        switched = threading.Event()
        switcher = threading.Thread(
            target=lambda: (mag.do_load("spare", "manual"), switched.set()))
        reads = []

        def current_oauth():
            snapshot = dict(self.live)
            if not reads:
                switcher.start()
                switched.wait(timeout=1.0)
            reads.append(snapshot)
            return snapshot

        self.patch("current_oauth", current_oauth)
        mag.reconcile_current()
        switcher.join(timeout=10)
        self.assertFalse(switcher.is_alive())
        self.assertEqual(mag.get_current("claude"), "spare")
        self.assertTrue(mag.manually_selected("spare"))

        # A later pass sees the installed slot and keeps the manual choice.
        mag.reconcile_current()
        self.assertTrue(mag.manually_selected("spare"))

    def test_reconcile_still_follows_an_outside_login(self):
        mag.set_current("claude", "main", manual=True)
        self.live.update({"accessToken": "sk-ant-spare", "refreshToken": "rt-spare"})
        self.patch("current_oauth", lambda: dict(self.live))
        self.assertEqual(mag.reconcile_current(), {"claude": "spare"})
        self.assertEqual(mag.get_current("claude"), "spare")
        self.assertFalse(mag.manually_selected("spare"))

    def test_switch_lock_is_reentrant_within_a_thread(self):
        with mag.claude_switch_lock():
            self.assertTrue(mag.do_load("spare", "manual"))
        self.assertTrue(mag.manually_selected("spare"))
