"""Unit tests for Spec 008: Actionable time requests, 30s lockout prompt & lock-screen continuity."""

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from curfewd.engine.evaluator import EvaluationResult
from curfewd.engine.runtime import EnforcementRuntime, _format_lock_message
from curfewd.engine.screenlock import ScreenLockEnforcer
from curfewd.history import HistoryStore
from curfewd.models import DaemonConfig, LockResult, TimeWindow, UserPolicy
from curfewd.storage import AtomicJsonStore
from curfewd.tray.app import DesktopNotifier, TrayController
from curfewd.tray.prompt import LockoutPromptDialog, _format_prompt_header


class _FakeSessionMonitor:
    def __init__(self, username: str = "alice", uid: int = 1001) -> None:
        self.username = username
        self.uid = uid
        self.active = True
        self.locked = False
        self.lock_calls: list[tuple[str, str, str]] = []
        self.lock_screen_messages: list[str] = []
        self.reverify_calls: int = 0

    def list_user_sessions(self, _tracked_types: list[str]) -> dict[str, list[dict]]:
        return {
            self.username: [
                {
                    "session_id": "s1",
                    "username": self.username,
                    "uid": self.uid,
                    "session_type": "x11",
                    "desktop": "X-Cinnamon",
                    "active": self.active,
                    "locked": self.locked,
                    "idle": False,
                    "display": ":0",
                    "leader_pid": 4321,
                }
            ]
        }

    def summarize_sessions(self, sessions: list[dict]) -> list[dict]:
        return list(sessions)

    def enforce_lockout_action(
        self,
        action: str,
        username: str,
        _uid: int,
        _sessions: list[dict],
        _config: DaemonConfig,
        *,
        lock_message: str = "",
        on_lock_result=None,
    ) -> None:
        self.lock_calls.append((username, action, lock_message))
        if on_lock_result is not None:
            on_lock_result(
                LockResult(
                    session_id="s1",
                    username=username,
                    locked=True,
                    verified=True,
                    backend="cinnamon",
                    stage="dbus_or_cli",
                )
            )

    def notify_lock_screen(self, _sessions: list[dict], message: str) -> None:
        self.lock_screen_messages.append(message)

    def verify_user_sessions_locked(self, _sessions, _config, on_complete=None) -> None:
        self.reverify_calls += 1


class _StubTrayClient:
    def __init__(self, *, locked_immediately: bool = False, fail_msg: str = "") -> None:
        self.requests: list[dict] = []
        self.lock_now_calls = 0
        self.locked_immediately = locked_immediately
        self.fail_msg = fail_msg

    def request_more_time(
        self,
        requested_sec: int = 900,
        kind: str = "daily",
        target: str = "",
        target_label: str = "",
        reason: str = "",
    ) -> dict:
        if self.fail_msg:
            from curfewd.dbus.client import CurfewError

            raise CurfewError(self.fail_msg)
        payload = {
            "id": len(self.requests) + 1,
            "requested_sec": requested_sec,
            "kind": kind,
            "target": target,
            "target_label": target_label,
            "reason": reason,
            "locked_immediately": self.locked_immediately,
        }
        self.requests.append(payload)
        return payload

    def lock_my_session_now(self) -> bool:
        self.lock_now_calls += 1
        return True


class _StubNotifier:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self._action_handler = None
        self._fullscreen_probe = lambda: False

    def set_action_handler(self, cb) -> None:
        self._action_handler = cb

    def send(self, summary: str, body: str, **kwargs) -> None:
        self.sent.append({"summary": summary, "body": body, **kwargs})


class _StubPromptDialog:
    def __init__(self) -> None:
        self.shown: list[dict] = []
        self.hide_calls = 0

    def show(self, **kwargs) -> None:
        self.shown.append(kwargs)

    def hide(self) -> None:
        self.hide_calls += 1


class TestSpec008LockoutPromptAndContinuity(unittest.TestCase):
    def _make_runtime(
        self,
        tmp: str,
        *,
        now_local: datetime,
        prompt_sec: int = 30,
        cooldown_sec: int = 300,
        spent_balance: int = 3600,
    ) -> tuple[EnforcementRuntime, _FakeSessionMonitor, list[tuple[str, dict]]]:
        store = AtomicJsonStore(config_dir=f"{tmp}/etc", state_dir=f"{tmp}/lib")
        store.ensure_dirs()
        store.save_daemon_config(
            DaemonConfig(
                final_countdown_sec=0,
                lockout_prompt_sec=prompt_sec,
                lockout_prompt_cooldown_sec=cooldown_sec,
                use_locked_hint=False,
            )
        )
        pol = UserPolicy(
            username="alice",
            daily_limits=dict.fromkeys(("mon", "tue", "wed", "thu", "fri", "sat", "sun"), 3600),
            curfew_windows={
                d: [TimeWindow("08:00", "22:00")]
                for d in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
            },
            lockout_action="lock",
        )
        store.save_user_policy(pol)
        hist = HistoryStore(f"{tmp}/lib/history.db")
        sess_mon = _FakeSessionMonitor("alice")
        notifs: list[tuple[str, dict]] = []
        clock = [now_local]

        rt = EnforcementRuntime(
            store=store,
            history=hist,
            session_monitor=sess_mon,  # type: ignore[arg-type]
            now_fn=lambda: clock[0],
            on_client_notification=lambda u, p: notifs.append((u, p)),
        )
        st = rt.get_state("alice")
        st.date = now_local.date().isoformat()
        st.spent_balance = spent_balance
        st.last_checked_utc = (
            (now_local - timedelta(seconds=3)).astimezone(timezone.utc).isoformat()
        )
        store.save_user_state(st)
        return rt, sess_mon, notifs

    def test_daemon_config_prompt_defaults_and_clamping(self):
        cfg = DaemonConfig.from_dict({"schema_version": 3})
        self.assertEqual(cfg.lockout_prompt_sec, 30)
        self.assertEqual(cfg.lockout_prompt_cooldown_sec, 300)

        clamped_low = DaemonConfig(lockout_prompt_sec=-5, lockout_prompt_cooldown_sec=10)
        self.assertEqual(clamped_low.lockout_prompt_sec, 0)
        self.assertEqual(clamped_low.lockout_prompt_cooldown_sec, 60)

        clamped_high = DaemonConfig(lockout_prompt_sec=999, lockout_prompt_cooldown_sec=99999)
        self.assertEqual(clamped_high.lockout_prompt_sec, 60)
        self.assertEqual(clamped_high.lockout_prompt_cooldown_sec, 3600)

    def test_format_lock_message_variants_stay_within_sanitize_limit(self):
        ev = EvaluationResult(
            enforcement_state="locked_out",
            time_left_today=0,
            time_left_continuous=0,
            daily_limit_today=3600,
            should_enforce=True,
            pause_active=False,
            pause_expired=False,
            hide_tray_effective=False,
            next_allowed_at="2026-12-12T08:00:00-06:00",
        )
        pending_msg = _format_lock_message(ev, pending_requests=1, unlock_to_request=True)
        self.assertIn("waiting for parent approval", pending_msg)
        self.assertEqual(ScreenLockEnforcer._sanitize_lock_message(pending_msg), pending_msg)
        self.assertLessEqual(len(pending_msg), 140)

        unlock_msg = _format_lock_message(ev, pending_requests=0, unlock_to_request=True)
        self.assertIn("Unlock to ask for more time", unlock_msg)
        self.assertIn("Switch User", unlock_msg)
        self.assertEqual(ScreenLockEnforcer._sanitize_lock_message(unlock_msg), unlock_msg)
        self.assertLessEqual(len(unlock_msg), 140)

    def test_fresh_lockout_prompt_opens_with_live_tray_and_locks_on_expiry(self):
        now_local = datetime(2026, 12, 12, 15, 0, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            rt, sess_mon, notifs = self._make_runtime(tmp, now_local=now_local)
            try:
                mono = [1000.0]
                with mock.patch(
                    "curfewd.engine.runtime.time.monotonic", side_effect=lambda: mono[0]
                ):
                    rt._tray_telemetry_mono["alice"] = mono[0]
                    rt._tray_screensaver_active["alice"] = False

                    # Tick at expiry opens 30s prompt without locking yet
                    rt.tick()
                    self.assertEqual(len(sess_mon.lock_calls), 0)
                    prompt_events = [p for _, p in notifs if p.get("kind") == "lockout_prompt"]
                    self.assertEqual(len(prompt_events), 1)
                    self.assertEqual(prompt_events[0]["seconds_left"], 30)

                    # Still unlocked at t+15s
                    mono[0] += 15.0
                    rt._tray_telemetry_mono["alice"] = mono[0]
                    rt.tick()
                    self.assertEqual(len(sess_mon.lock_calls), 0)

                    # At t+31s prompt expires -> closed + forcibly locked
                    mono[0] += 16.0
                    rt._tray_telemetry_mono["alice"] = mono[0]
                    rt.tick()
                    self.assertEqual(len(sess_mon.lock_calls), 1)
                    self.assertIn("Unlock to ask for more time", sess_mon.lock_calls[0][2])
                    closed = [p for _, p in notifs if p.get("kind") == "lockout_prompt_closed"]
                    self.assertEqual(len(closed), 1)
                    self.assertEqual(closed[0]["reason"], "expired")
            finally:
                rt.history.close()

    def test_request_during_prompt_locks_immediately_and_blocks_cooldown_bypass(self):
        now_local = datetime(2026, 12, 12, 15, 0, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            rt, sess_mon, notifs = self._make_runtime(tmp, now_local=now_local, cooldown_sec=300)
            try:
                mono = [2000.0]
                with mock.patch(
                    "curfewd.engine.runtime.time.monotonic", side_effect=lambda: mono[0]
                ):
                    rt._tray_telemetry_mono["alice"] = mono[0]
                    rt._tray_screensaver_active["alice"] = False
                    rt.tick()
                    self.assertEqual(len(sess_mon.lock_calls), 0)

                    # Submit request during active 30s prompt -> locks immediately!
                    req = rt.request_more_time(
                        "alice", {"requested_sec": 1800, "reason": "Finishing round"}
                    )
                    self.assertTrue(req["locked_immediately"])
                    self.assertEqual(len(sess_mon.lock_calls), 1)
                    self.assertIn("Time request sent (+30m)", sess_mon.lock_calls[0][2])
                    self.assertNotIn("alice", rt._prompt_deadlines)

                    # Unlocking while request is pending re-locks immediately (no 30s prompt)
                    mono[0] += 10.0
                    rt._tray_telemetry_mono["alice"] = mono[0]
                    rt._tray_screensaver_active["alice"] = False
                    rt.record_lock_result(
                        LockResult(
                            session_id="s1",
                            username="alice",
                            locked=False,
                            verified=True,
                            backend="cinnamon",
                            stage="verify_unlocked",
                        )
                    )
                    rt._was_verified_locked.add("alice")
                    rt.tick()
                    self.assertEqual(len(sess_mon.lock_calls), 2)
                    self.assertEqual(
                        len([p for _, p in notifs if p.get("kind") == "lockout_prompt"]), 1
                    )
            finally:
                rt.history.close()

    def test_unlock_to_request_allowed_after_cooldown_and_blocked_when_tray_dead(self):
        now_local = datetime(2026, 12, 12, 15, 0, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            rt, sess_mon, notifs = self._make_runtime(tmp, now_local=now_local, cooldown_sec=300)
            try:
                mono = [3000.0]
                with mock.patch(
                    "curfewd.engine.runtime.time.monotonic", side_effect=lambda: mono[0]
                ):
                    # Dead/missing tray -> immediate lock, zero prompt (even if NotifySessionUnlocked spoofed)
                    rt.tick()
                    self.assertEqual(len(sess_mon.lock_calls), 1)
                    self.assertTrue(rt.trigger_unlock_reverify("alice"))
                    self.assertNotIn("alice", rt._tray_telemetry_mono)
                    self.assertEqual(
                        len([p for _, p in notifs if p.get("kind") == "lockout_prompt"]), 0
                    )

                    # Simulate confirmed locked, then user unlocks with live tray -> opens 30s prompt!
                    mono[0] += 5.0
                    rt._was_verified_locked.add("alice")
                    rt.record_lock_result(
                        LockResult(
                            session_id="s1",
                            username="alice",
                            locked=False,
                            verified=True,
                            backend="cinnamon",
                            stage="verify_unlocked",
                        )
                    )
                    rt._tray_telemetry_mono["alice"] = mono[0]
                    rt._tray_screensaver_active["alice"] = False
                    rt.tick()
                    self.assertEqual(len(sess_mon.lock_calls), 1)
                    self.assertEqual(
                        len([p for _, p in notifs if p.get("kind") == "lockout_prompt"]), 1
                    )

                    # User clicks Lock Now -> locks immediately
                    self.assertTrue(rt.dismiss_lockout_prompt_and_lock("alice"))
                    self.assertEqual(len(sess_mon.lock_calls), 2)

                    # Unlocking 60s later (inside 300s cooldown) -> immediate re-lock, no 2nd prompt
                    mono[0] += 60.0
                    rt._was_verified_locked.add("alice")
                    rt.record_lock_result(
                        LockResult(
                            session_id="s1",
                            username="alice",
                            locked=False,
                            verified=True,
                            backend="cinnamon",
                            stage="verify_unlocked",
                        )
                    )
                    rt._tray_telemetry_mono["alice"] = mono[0]
                    rt._tray_screensaver_active["alice"] = False
                    rt.tick()
                    self.assertEqual(len(sess_mon.lock_calls), 3)
                    self.assertEqual(
                        len([p for _, p in notifs if p.get("kind") == "lockout_prompt"]), 1
                    )

                    # After 300s cooldown expires, unlocking opens a fresh 30s prompt
                    mono[0] += 300.0
                    rt._was_verified_locked.add("alice")
                    rt.record_lock_result(
                        LockResult(
                            session_id="s1",
                            username="alice",
                            locked=False,
                            verified=True,
                            backend="cinnamon",
                            stage="verify_unlocked",
                        )
                    )
                    rt._tray_telemetry_mono["alice"] = mono[0]
                    rt._tray_screensaver_active["alice"] = False
                    rt.tick()
                    self.assertEqual(
                        len([p for _, p in notifs if p.get("kind") == "lockout_prompt"]), 2
                    )
            finally:
                rt.history.close()

    def test_lock_my_session_now_is_noop_when_time_remains(self):
        now_local = datetime(2026, 12, 12, 15, 0, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            rt, sess_mon, _ = self._make_runtime(tmp, now_local=now_local, spent_balance=600)
            try:
                rt.tick()
                self.assertFalse(rt.dismiss_lockout_prompt_and_lock("alice"))
                self.assertEqual(len(sess_mon.lock_calls), 0)
            finally:
                rt.history.close()

    def test_resolve_time_request_emits_single_notification_and_updates_lock_screen(self):
        now_local = datetime(2026, 12, 12, 15, 0, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            rt, sess_mon, notifs = self._make_runtime(tmp, now_local=now_local)
            try:
                rt.tick()
                self.assertEqual(len(sess_mon.lock_calls), 1)
                req_deny = rt.request_more_time("alice", {"requested_sec": 1800})
                notifs.clear()

                # Deny while locked -> updates Cinnamon lock screen & emits session_locked=True
                rt.resolve_time_request(
                    req_deny["id"], approve=False, grant_seconds=0, note="", actor="homeassistant"
                )
                self.assertEqual(len(notifs), 1)
                self.assertEqual(notifs[0][1]["kind"], "time_request_resolved")
                self.assertFalse(notifs[0][1]["approved"])
                self.assertTrue(notifs[0][1]["session_locked"])
                self.assertTrue(
                    any("Time request declined" in m for m in sess_mon.lock_screen_messages)
                )

                # Approve while locked -> ONE notification (no duplicate time_granted), session_locked=True,
                # updates Cinnamon lock screen away message with +30m bonus
                req_ok = rt.request_more_time("alice", {"requested_sec": 1800})
                notifs.clear()
                sess_mon.lock_screen_messages.clear()
                rt.resolve_time_request(
                    req_ok["id"],
                    approve=True,
                    grant_seconds=1800,
                    note="Approved via HA",
                    actor="homeassistant",
                )
                self.assertEqual(len(notifs), 1)
                self.assertEqual(notifs[0][1]["kind"], "time_request_resolved")
                self.assertTrue(notifs[0][1]["approved"])
                self.assertTrue(notifs[0][1]["session_locked"])
                self.assertEqual(notifs[0][1]["granted_sec"], 1800)
                self.assertTrue(
                    any(
                        "+30m" in m and "unlock to resume" in m
                        for m in sess_mon.lock_screen_messages
                    )
                )
            finally:
                rt.history.close()

    def test_tray_warning_actions_quick_request_and_lockout_prompt_dispatch(self):
        client = _StubTrayClient(locked_immediately=False)
        notifier = _StubNotifier()
        prompt = _StubPromptDialog()
        ask_opened = {"count": 0}
        ctrl = TrayController(
            username="alice",
            client=client,  # type: ignore[arg-type]
            screensaver=mock.MagicMock(),
            notifier=notifier,  # type: ignore[arg-type]
            prompt_dialog=prompt,  # type: ignore[arg-type]
            on_ask_more=lambda: ask_opened.__setitem__("count", ask_opened["count"] + 1),
        )

        # Warning popup attaches "Ask for More Time" action button
        ctrl.on_client_notification("alice", json.dumps({"kind": "warning", "seconds_left": 300}))
        self.assertEqual(notifier.sent[-1]["actions"], [("ask_more_time", "Ask for More Time")])

        # Clicking action opens Ask for More Time UI
        ctrl.handle_notification_action("ask_more_time")
        self.assertEqual(ask_opened["count"], 1)

        # 1-click quick +30m request sends 1800s & notifies user
        self.assertTrue(ctrl.quick_request_more_time(1800))
        self.assertEqual(client.requests[-1]["requested_sec"], 1800)
        self.assertEqual(notifier.sent[-1]["summary"], "Time request sent")

        # lockout_prompt opens dialog; lockout_prompt_closed hides it
        ctrl.on_client_notification(
            "alice",
            json.dumps(
                {
                    "kind": "lockout_prompt",
                    "seconds_left": 30,
                    "reason_code": "daily_limit",
                    "action": "lock",
                    "default_request_sec": 1800,
                }
            ),
        )
        self.assertEqual(len(prompt.shown), 1)
        self.assertEqual(prompt.shown[0]["seconds_left"], 30)

        ctrl.on_client_notification("alice", json.dumps({"kind": "lockout_prompt_closed"}))
        self.assertEqual(prompt.hide_calls, 1)

        # Approved while locked forwards session_locked=True & unlock hint
        ctrl.on_client_notification(
            "alice",
            json.dumps(
                {
                    "kind": "time_request_resolved",
                    "approved": True,
                    "target_label": "Daily Screen Time",
                    "granted_sec": 1800,
                    "note": "Have fun",
                    "session_locked": True,
                }
            ),
        )
        self.assertTrue(notifier.sent[-1]["session_locked"])
        self.assertIn("unlock your session now", notifier.sent[-1]["body"])
        self.assertIn("Have fun", notifier.sent[-1]["body"])

        # Prompt Lock Now triggers client.lock_my_session_now()
        ctrl.lock_now_from_prompt()
        self.assertEqual(client.lock_now_calls, 1)

    def test_desktop_notifier_action_invoked_filters_unknown_ids(self):
        received: list[str] = []
        bus_signals: dict[str, object] = {}

        class _FakeNotifBus:
            def add_signal_receiver(self, handler, signal_name="", **_kw):
                bus_signals[signal_name] = handler
                return signal_name

        notifier = DesktopNotifier(
            session_bus=_FakeNotifBus(),
            fullscreen_probe=lambda: False,
            osd_banner=mock.MagicMock(),
            on_action=received.append,
        )
        notifier._iface = mock.MagicMock()
        notifier._iface.Notify.return_value = 77
        notifier.send(
            "Screen time remaining",
            "5m left",
            actions=[("ask_more_time", "Ask for More Time")],
        )
        self.assertIn("ActionInvoked", bus_signals)
        cb = bus_signals["ActionInvoked"]
        cb(999, "ask_more_time")  # type: ignore[operator]
        cb(77, "unknown_action")  # type: ignore[operator]
        self.assertEqual(received, [])
        cb(77, "ask_more_time")  # type: ignore[operator]
        self.assertEqual(received, ["ask_more_time"])

    def test_prompt_dialog_headless_header_and_callbacks(self):
        title, sub = _format_prompt_header("curfew", "lock", "2026-12-12T08:00:00-06:00")
        self.assertEqual(title, "Curfew Hours Active")
        self.assertIn("08:00", sub)

        submitted: list[tuple[int, str]] = []
        locked = {"count": 0}
        dlg = LockoutPromptDialog(
            on_submit=lambda sec, reason: (submitted.append((sec, reason)) or True, ""),
            on_lock_now=lambda: locked.__setitem__("count", locked["count"] + 1),
        )
        dlg._handle_submit()
        self.assertEqual(submitted, [(1800, "")])
        dlg._handle_lock_now()
        self.assertEqual(locked["count"], 1)


if __name__ == "__main__":
    unittest.main()
