"""Native GTK3 30-second Time's-Up Request Prompt dialog for curfewd-tray (Spec 008)."""

import logging
from collections.abc import Callable
from contextlib import suppress
from typing import Any

logger = logging.getLogger("curfewd.tray.prompt")

_DURATION_OPTIONS: tuple[tuple[int, str], ...] = (
    (1800, "+30 minutes"),
    (900, "+15 minutes"),
    (3600, "+1 hour"),
)

_PROMPT_CSS = b"""
window.curfewd-prompt {
    background-color: #151822;
    color: #e5e8f3;
    border: 1px solid #3e455d;
    border-radius: 18px;
}
label.prompt-title {
    color: #ffffff;
    font-weight: 700;
    font-size: 18px;
}
label.prompt-sub {
    color: #c2c8dc;
    font-size: 13px;
}
label.prompt-countdown {
    color: #ffb4ab;
    font-weight: 700;
    font-size: 13px;
}
label.prompt-error {
    color: #ffdad6;
    font-size: 12px;
}
progressbar trough {
    min-height: 8px;
    border-radius: 999px;
    background-color: #282e42;
}
progressbar progress {
    min-height: 8px;
    border-radius: 999px;
    background-color: #8ab4f8;
}
entry.prompt-entry {
    background-color: #1e2333;
    color: #e5e8f3;
    border: 1px solid #444c66;
    border-radius: 10px;
    padding: 8px 10px;
    font-size: 13px;
}
button.prompt-primary {
    background-color: #2563eb;
    color: #ffffff;
    border-radius: 999px;
    padding: 8px 18px;
    font-weight: 700;
    font-size: 13px;
    border: none;
}
button.prompt-primary:disabled {
    background-color: #334155;
    color: #94a3b8;
}
button.prompt-secondary {
    background-color: #262c3f;
    color: #dce4ff;
    border-radius: 999px;
    padding: 8px 16px;
    font-weight: 600;
    font-size: 13px;
    border: 1px solid #3e455d;
}
"""


def _format_prompt_header(
    reason_code: str,
    action: str,
    next_allowed_at: str | None,
) -> tuple[str, str]:
    title = "Curfew Hours Active" if reason_code == "curfew" else "Screen Time Is Up"
    when = (
        f" Available again at {next_allowed_at[11:16]}."
        if (next_allowed_at and len(next_allowed_at) >= 16)
        else ""
    )
    verb = "log out" if action == "terminate" else "lock"
    subtitle = (
        f"Send a quick request to your parent before your screen will {verb}.{when}"
        " Your screen locks as soon as you send it."
    )
    return title, subtitle


class LockoutPromptDialog:
    """Centered, always-on-top Material 3 GTK3 prompt shown for 30s at lockout / unlock-to-request."""

    def __init__(
        self,
        on_submit: Callable[[int, str], tuple[bool, str]] | None = None,
        on_lock_now: Callable[[], None] | None = None,
    ) -> None:
        self._on_submit = on_submit
        self._on_lock_now = on_lock_now
        self._win: Any = None
        self._title_lbl: Any = None
        self._sub_lbl: Any = None
        self._countdown_lbl: Any = None
        self._progress: Any = None
        self._dur_combo: Any = None
        self._reason_entry: Any = None
        self._error_lbl: Any = None
        self._btn_submit: Any = None
        self._btn_lock: Any = None
        self._glib: Any = None
        self._timer_id: int | None = None
        self._total_sec = 30
        self._remaining_sec = 0
        self._action_verb = "Locking"
        self._available = False
        self._initialized = False
        self._visible = False

    @property
    def is_visible(self) -> bool:
        return self._visible

    def _ensure_ui(self) -> bool:
        if self._initialized:
            return self._available
        self._initialized = True
        try:
            import gi

            gi.require_version("Gdk", "3.0")
            gi.require_version("Gtk", "3.0")
            from gi.repository import Gdk, GLib, Gtk

            if Gdk.Display.get_default() is None:
                return False

            win = Gtk.Window(type=Gtk.WindowType.TOPLEVEL)
            win.set_title("curfewd — Ask for More Time")
            win.set_type_hint(Gdk.WindowTypeHint.DIALOG)
            win.set_position(Gtk.WindowPosition.CENTER_ALWAYS)
            win.set_decorated(False)
            win.set_deletable(False)
            win.set_keep_above(True)
            win.set_resizable(False)
            win.set_default_size(430, -1)
            win.set_border_width(20)
            win.get_style_context().add_class("curfewd-prompt")
            win.connect("delete-event", lambda _w, _e: True)

            css = Gtk.CssProvider()
            css.load_from_data(_PROMPT_CSS)
            screen = Gdk.Screen.get_default()
            if screen is not None:
                Gtk.StyleContext.add_provider_for_screen(
                    screen, css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
                )

            root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)

            title_lbl = Gtk.Label(label="Screen Time Is Up")
            title_lbl.set_xalign(0.0)
            title_lbl.get_style_context().add_class("prompt-title")
            root.pack_start(title_lbl, False, False, 0)

            sub_lbl = Gtk.Label(label="")
            sub_lbl.set_xalign(0.0)
            sub_lbl.set_line_wrap(True)
            sub_lbl.set_max_width_chars(46)
            sub_lbl.get_style_context().add_class("prompt-sub")
            root.pack_start(sub_lbl, False, False, 0)

            countdown_lbl = Gtk.Label(label="Locking in 30s...")
            countdown_lbl.set_xalign(0.0)
            countdown_lbl.get_style_context().add_class("prompt-countdown")
            root.pack_start(countdown_lbl, False, False, 0)

            progress = Gtk.ProgressBar()
            progress.set_fraction(1.0)
            root.pack_start(progress, False, False, 0)

            dur_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            dur_lbl = Gtk.Label(label="Extra time:")
            dur_lbl.get_style_context().add_class("prompt-sub")
            dur_combo = Gtk.ComboBoxText()
            for sec, label in _DURATION_OPTIONS:
                dur_combo.append(str(sec), label)
            dur_combo.set_active_id("1800")
            dur_row.pack_start(dur_lbl, False, False, 0)
            dur_row.pack_end(dur_combo, False, False, 0)
            root.pack_start(dur_row, False, False, 2)

            reason_entry = Gtk.Entry()
            reason_entry.set_max_length(120)
            reason_entry.set_placeholder_text("Optional reason (e.g. finishing a match / homework)")
            reason_entry.get_style_context().add_class("prompt-entry")
            reason_entry.connect("activate", lambda _w: self._handle_submit())
            root.pack_start(reason_entry, False, False, 0)

            error_lbl = Gtk.Label(label="")
            error_lbl.set_xalign(0.0)
            error_lbl.set_line_wrap(True)
            error_lbl.get_style_context().add_class("prompt-error")
            error_lbl.set_no_show_all(True)
            root.pack_start(error_lbl, False, False, 0)

            btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            btn_lock = Gtk.Button(label="Lock Now")
            btn_lock.get_style_context().add_class("prompt-secondary")
            btn_lock.connect("clicked", lambda _w: self._handle_lock_now())

            btn_submit = Gtk.Button(label="Request More Time")
            btn_submit.get_style_context().add_class("prompt-primary")
            btn_submit.connect("clicked", lambda _w: self._handle_submit())

            btn_row.pack_start(btn_lock, False, False, 0)
            btn_row.pack_end(btn_submit, False, False, 0)
            root.pack_start(btn_row, False, False, 4)

            win.add(root)
            root.show_all()

            self._win = win
            self._title_lbl = title_lbl
            self._sub_lbl = sub_lbl
            self._countdown_lbl = countdown_lbl
            self._progress = progress
            self._dur_combo = dur_combo
            self._reason_entry = reason_entry
            self._error_lbl = error_lbl
            self._btn_submit = btn_submit
            self._btn_lock = btn_lock
            self._glib = GLib
            self._available = True
            return True
        except Exception as exc:
            logger.debug("LockoutPromptDialog unavailable: %s", exc)
            return False

    def _cancel_timer(self) -> None:
        if self._timer_id is not None and self._glib is not None:
            with suppress(Exception):
                self._glib.source_remove(self._timer_id)
        self._timer_id = None

    def _update_countdown_widgets(self) -> None:
        if self._countdown_lbl is not None:
            self._countdown_lbl.set_text(f"{self._action_verb} in {self._remaining_sec}s...")
        if self._progress is not None:
            frac = max(0.0, min(1.0, self._remaining_sec / max(1, self._total_sec)))
            self._progress.set_fraction(frac)

    def _on_tick(self) -> bool:
        self._remaining_sec = max(0, self._remaining_sec - 1)
        self._update_countdown_widgets()
        if self._remaining_sec <= 0:
            self._timer_id = None
            self.hide()
            return False
        return True

    def _handle_submit(self) -> None:
        if self._btn_submit is not None:
            self._btn_submit.set_sensitive(False)
        if self._error_lbl is not None:
            self._error_lbl.hide()
        seconds = 1800
        if self._dur_combo is not None:
            raw_id = self._dur_combo.get_active_id()
            if raw_id and str(raw_id).isdigit():
                seconds = int(raw_id)
        reason = ""
        if self._reason_entry is not None:
            reason = str(self._reason_entry.get_text() or "").strip()

        if self._on_submit is None:
            self.hide()
            return
        try:
            ok, err = self._on_submit(seconds, reason)
        except Exception as exc:
            ok, err = False, str(exc)

        if ok:
            self.hide()
            return

        if self._btn_submit is not None:
            self._btn_submit.set_sensitive(True)
        if self._error_lbl is not None:
            self._error_lbl.set_text(err or "Could not send request.")
            self._error_lbl.show()

    def _handle_lock_now(self) -> None:
        self.hide()
        if self._on_lock_now is not None:
            with suppress(Exception):
                self._on_lock_now()

    def show(
        self,
        seconds_left: int = 30,
        reason_code: str = "daily_limit",
        action: str = "lock",
        next_allowed_at: str | None = None,
        default_request_sec: int = 1800,
    ) -> None:
        """Display the centered lockout request prompt and start the 1-second countdown bar."""
        self._cancel_timer()
        self._total_sec = max(1, int(seconds_left))
        self._remaining_sec = self._total_sec
        self._action_verb = "Logging out" if action == "terminate" else "Locking"

        if not self._ensure_ui() or self._win is None:
            return

        title, subtitle = _format_prompt_header(reason_code, action, next_allowed_at)
        self._title_lbl.set_text(title)
        self._sub_lbl.set_text(subtitle)
        self._btn_lock.set_label("Log Out Now" if action == "terminate" else "Lock Now")
        self._btn_submit.set_sensitive(True)
        self._reason_entry.set_text("")
        self._error_lbl.hide()
        if not self._dur_combo.set_active_id(str(int(default_request_sec))):
            self._dur_combo.set_active_id("1800")
        self._update_countdown_widgets()

        with suppress(Exception):
            self._win.stick()
            self._win.show()
            self._win.present()
            self._reason_entry.grab_focus()
        self._visible = True
        if self._glib is not None:
            self._timer_id = int(self._glib.timeout_add_seconds(1, self._on_tick))

    def hide(self) -> None:
        """Hide the lockout prompt and cancel any pending countdown timer."""
        self._cancel_timer()
        self._visible = False
        if self._win is not None:
            with suppress(Exception):
                self._win.hide()
