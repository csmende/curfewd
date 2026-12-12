# Spec 008: Actionable Time Requests, 30-Second Lockout Request Prompt & Lock-Screen Continuity

- **Status:** Implemented
- **Target Version:** `v2.1.0`
- **Depends On:** [Spec 006](006-family-ergonomics-and-app-intelligence.md), [Spec 007](007-lock-indicator-and-fullscreen-notifications.md)
- **Primary Modules:**
  - `curfewd/models.py`
  - `curfewd/engine/runtime.py`
  - `curfewd/dbus/service.py`
  - `curfewd/dbus/client.py`
  - `curfewd/tray/prompt.py`
  - `curfewd/tray/app.py`
  - `curfewd/ui/web/js/events.js`

---

## 1. Problem & Motivation

Spec 006 introduced the local "Ask for More Time" request queue (`RequestMoreTime`, `TimeRequestUpdated`, `curfewctl requests list/approve/deny`), and Spec 007 added Cinnamon lock-screen away-message updates on grants. Real-world household usage surfaced four remaining friction points for child-initiated time requests:

1. **No prompt when time runs out — and native lock screens cannot host buttons:** Desktop lockers like `cinnamon-screensaver` hold an exclusive X11 grab and provide no plugin API for interactive buttons. If a user misses the 60-second corner HUD or returns to an already-locked screen, they have no guided way to submit a time request from the PC.
2. **Warning notifications are passive:** Standard `10m`/`5m`/`1m` desktop notifications show remaining time but offer no clickable action to request more time directly from the popup, and the tray menu requires opening the full WebKitGTK modal even for a routine `+30m` request.
3. **Duplicate & downgraded notifications on request approval while locked:** `EnforcementRuntime.resolve_time_request()` calls `grant_time()` (which updates the Cinnamon lock-screen away message and emits `ClientNotification(kind="time_granted", session_locked=True)`) and then immediately emits `ClientNotification(kind="time_request_resolved")` *without* `session_locked`, overwriting the lock-screen hint. Declining a request while locked also leaves the lock-screen away message unchanged.
4. **Offline-first integration boundary:** Households bridging `curfewd` to Home Assistant or other parent consoles need clean, instant, zero-bypass local D-Bus + CLI semantics without opening any TCP/UDP sockets or storing remote credentials inside `curfewd` itself.

---

## 2. Goals & Non-Goals

### Goals
- Add a daemon-enforced **30-second Time's-Up Request Prompt** (`lockout_prompt_sec = 30`) shown via a fast native GTK3 dialog (`curfewd/tray/prompt.py`) both:
  - When screen time reaches `0` while logged in (if no request is already pending), and
  - When a locked-out user unlocks the screen to request more time, strictly gated by anti-bypass daemon checks (no pending request, under the `3 requests / 10 min` rate limit, outside a `5-minute` daemon cooldown consumed immediately on open, and live `curfewd-tray` telemetry).
- Submitting a request during an active lockout prompt **immediately enforces lockout** (`policy.lockout_action`) with lock-screen away message *"Time request sent — waiting for parent approval"*. Clicking **Lock Now** or letting the 30-second timer expire also enforces lockout immediately.
- Add clickable **Ask for More Time** action buttons (`org.freedesktop.Notifications.ActionInvoked`) on desktop warning/countdown notifications and a 1-click **Ask for +30 min** item in the `curfewd-tray` menu (while keeping **Ask for More Time...** and defaulting the `curfewd-ui` modal to `+30 minutes`).
- Fix `resolve_time_request()` so approvals emit one consolidated `time_request_resolved` notification preserving `session_locked=True`, and denials while locked update the Cinnamon lock-screen away message to *"Time request declined"*.

### Non-Goals
- **No network listeners, outbound webhooks, or Home Assistant credentials inside `curfewd`:** `curfewd` remains 100% offline with zero open ports. External bridges (such as `mcp-rig` + Home Assistant) continue to integrate cleanly over local D-Bus (`TimeRequestUpdated`) and `curfewctl requests`.
- **Never auto-unlock a password-protected lock screen** or allow unprivileged clients to bypass lockout cooldowns.

---

## 3. Design & Architecture

### 3.1 Configuration (`curfewd/models.py`, Schema v3 Backwards-Compatible)
- Add two optional fields to `DaemonConfig` (defaulted in `from_dict()` for seamless migration):
  - `lockout_prompt_sec: int = 30` (clamped `0..60`; `0` disables the prompt and enforces immediate lockout).
  - `lockout_prompt_cooldown_sec: int = 300` (clamped `60..3600`; minimum seconds before another unlock-to-request prompt can open while locked out).

### 3.2 Daemon Prompt State Machine (`curfewd/engine/runtime.py`)
- Per-user runtime state tracks `_prompt_deadlines: dict[str, float]` and `_prompt_cooldown_until: dict[str, float]`.
- `_can_open_lockout_prompt(safe, now_mono)` returns `True` **only** when all five checks hold:
  1. `config.lockout_prompt_sec > 0`
  2. Fresh `curfewd-tray` telemetry (`(now_mono - tray_ts) <= 45.0`) — killing `curfewd-tray` never grants a 30s window
  3. Cooldown expired (`now_mono >= _prompt_cooldown_until.get(safe, 0.0)`)
  4. Zero `pending` time requests for `safe`
  5. Recent requests in the 10-minute window `< _MAX_REQUESTS_PER_WINDOW` (`3`)
- When opening a prompt (either at fresh `time_left_continuous <= 0` expiry or on a locked → unlocked transition while `should_enforce` is `True`):
  - Daemon sets `_prompt_deadlines[safe] = now_mono + lockout_prompt_sec` and **immediately** consumes `_prompt_cooldown_until[safe] = now_mono + lockout_prompt_sec + lockout_prompt_cooldown_sec`.
  - Emits `ClientNotification(kind="lockout_prompt", seconds_left=..., action=..., reason_code=..., next_allowed_at=..., default_request_sec=1800, chime=...)`.
- While `now_mono < _prompt_deadlines[safe]`, lockout enforcement waits. When the deadline expires, daemon clears `_prompt_deadlines[safe]`, emits `ClientNotification(kind="lockout_prompt_closed", reason="expired")`, and invokes `policy.lockout_action`.
- When `request_more_time()` is called while `safe` has an active prompt (or is already at `should_enforce and time_left_continuous <= 0`):
  - Creates the request, emits `TimeRequestUpdated`, clears `_prompt_deadlines[safe]`, emits `lockout_prompt_closed(reason="submitted")`, and immediately invokes `policy.lockout_action` with away message *"Time request sent — waiting for parent approval · To shut down: Switch User → Power"*.
  - Returns `"locked_immediately": True` in the JSON payload.
- New sender-UID-bound client D-Bus method `org.curfewd.Daemon1.Client.LockMySessionNow()` (`dismiss_lockout_prompt_and_lock(caller_user)`): if `safe` is currently in lockout / prompt state, immediately ends the prompt and invokes `policy.lockout_action`.
- `_format_lock_message()` stays within `ScreenLockEnforcer._sanitize_lock_message`'s 140-character limit and supports `pending_requests` and `unlock_to_request` hints while keeping default output backwards-compatible.
- `resolve_time_request()`:
  - Passes `emit_notification=False` to `grant_time` / `grant_app_time` / `grant_category_time` so only one `time_request_resolved` notification is emitted, carrying `session_locked` through to `curfewd-tray`.
  - On approval when time becomes available, clears `_prompt_deadlines` and `_prompt_cooldown_until`.
  - On denial while `screen_locked` is `True`, updates the Cinnamon lock-screen away message to *"Time request declined · To shut down: Switch User → Power"*.

### 3.3 Native Lockout Prompt & Actionable Tray UX (`curfewd/tray/prompt.py`, `curfewd/tray/app.py`, `curfewd/ui/web/js/events.js`)
- `LockoutPromptDialog` (`curfewd/tray/prompt.py`): fast native GTK3 Material 3 dialog (`Gtk.WindowType.TOPLEVEL`, `DIALOG` hint, `keep_above`, centered, non-deletable) showing a live 30s countdown bar, duration selector (`+30m` default, `+15m`, `+1h`), optional 1-line reason entry (Enter submits), **Request More Time** button, and **Lock Now** button. Dismissed cleanly on `lockout_prompt_closed`, approval/grant, or tray shutdown.
- `DesktopNotifier` (`curfewd/tray/app.py`): accepts `actions: list[tuple[str, str]]` and `on_action` callback, subscribes to `org.freedesktop.Notifications.ActionInvoked`, tracks notification IDs strictly owned by `curfewd`, and attaches `("ask_more_time", "Ask for More Time")` to `warning`, `app_warning`, `category_warning`, and `countdown` popups.
- `TrayController` + AppIndicator menu: adds 1-click **Ask for +30 min** (`quick_request_more_time(1800)`) alongside **Ask for More Time...**, handles `lockout_prompt` / `lockout_prompt_closed`, and respects `session_locked` + `note` on `time_request_resolved`.
- `curfewd/ui/web/js/events.js`: defaults the duration selector in `openAskTimeModal()` to `+30 minutes` (`1800`).

---

## 4. Compatibility & Migration

- **Config & Schema:** Strictly additive fields (`lockout_prompt_sec`, `lockout_prompt_cooldown_sec`) on Schema v3 `DaemonConfig`; existing `/etc/curfewd/daemon.json` files load seamlessly with defaults (`30`, `300`).
- **D-Bus:** Strictly additive client method `org.curfewd.Daemon1.Client.LockMySessionNow()` (already allowed by `org.curfewd.Daemon1.conf`), additive `RequestMoreTime` response field `locked_immediately`, and additive `ClientNotification` kinds (`lockout_prompt`, `lockout_prompt_closed`) + `session_locked` field on `time_request_resolved`.
- **Packaging:** `debian/install` glob `curfewd/tray/*.py` automatically includes `curfewd/tray/prompt.py`.

---

## 5. Security & Privacy Considerations

- **Anti-bypass enforcement:** Unlock-to-request prompts require live `curfewd-tray` telemetry, zero pending requests, valid rate-limit budget (`<3 / 10m`), and an expired 5-minute daemon cooldown consumed immediately on open. Killing `curfewd-tray` or closing the dialog never grants repeated 30-second desktop windows; unlocking during cooldown or while a request is pending re-locks immediately (~1–2s).
- **Strict UID binding:** `LockMySessionNow()` resolves the caller's real Unix UID via `GetConnectionUnixUser(sender)` and only acts when that caller is already in lockout/prompt state.
- **Zero network exposure:** `curfewd` opens no ports and makes no outbound network requests.
- **Atomic single-use resolution:** `resolve_time_request()` claims pending SQLite rows atomically so repeated approvals cannot double-grant.

---

## 6. Verification & Acceptance Criteria

1. Unit & integration tests cover:
   - `DaemonConfig` clamping/serialization of `lockout_prompt_sec` and `lockout_prompt_cooldown_sec`.
   - Fresh lockout opening a 30s `lockout_prompt`, expiring cleanly into lockout at `t >= 30s`, and immediate lock on `request_more_time()` with `"Time request sent — waiting for parent approval"` away message.
   - `LockMySessionNow()` / `dismiss_lockout_prompt_and_lock()` enforcing lockout immediately when in prompt state and acting as a safe no-op when not locked out.
   - Unlock-to-request anti-bypass: allowed once when eligible + tray alive; blocked (immediate re-lock) when tray telemetry is stale/missing, while cooldown is active, while a request is pending, or when rate-limited.
   - `resolve_time_request()` emitting a single `time_request_resolved` notification with `session_locked=True` on approval (updating Cinnamon lock-screen away message + clearing cooldown) and updating the lock-screen away message on denial while locked.
   - `DesktopNotifier` `actions` array + `ActionInvoked` filtering, `TrayController.quick_request_more_time()`, `LockoutPromptDialog` headless behavior, and `curfewd/tray/prompt.py` packaging invariants.
2. All CI, Security, and packaging gates pass with zero errors/warnings:
   - `/usr/bin/python3 -m compileall -q curfewd tests`
   - `/usr/bin/python3 -m unittest discover -s tests -v`
   - `ruff check curfewd tests`, `ruff format --check curfewd tests`, `mypy curfewd`
   - `node --check` on all JS files, `bandit -r curfewd` (`0` findings), `shellcheck`, `dpkg-parsechangelog`.
