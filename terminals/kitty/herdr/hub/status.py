from __future__ import annotations

import asyncio
import importlib.util
import os
import sys
from typing import TYPE_CHECKING, Any


def _register_herdr_package() -> None:
    if "herdr" in sys.modules:
        return
    hub_dir = os.path.dirname(
        os.path.abspath(_register_herdr_package.__code__.co_filename)
    )
    herdr_dir = os.path.dirname(hub_dir)
    spec = importlib.util.spec_from_file_location(
        "herdr",
        os.path.join(herdr_dir, "__init__.py"),
        submodule_search_locations=[herdr_dir],
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load herdr package from {herdr_dir}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["herdr"] = module
    spec.loader.exec_module(module)


_register_herdr_package()

from herdr.common import (
    HUB_COLUMNS,
    HUB_LEFT_PEEK_COLS,
    HUB_MIN_ROWS,
    HUB_VIEW_INBOX,
    HUB_VIEW_TREE,
    INBOX_SECTIONS,
    StatusEntry,
    StatusSnapshot,
    clamp_hub_rows,
    decode_hub_peek,
    decode_hub_snapshot,
    encode_hub_osc,
    encode_kitty_cmd,
    normalize_hub_view,
)
from herdr.hub.inbox import InboxView
from herdr.hub.peek import peek_min_height, render_peek
from herdr.hub.tree import TreeView
from herdr.hub.ui import (
    BORDER,
    CYAN,
    DIVIDER,
    GREEN,
    ICON_BOLT,
    ICON_CHECK,
    ICON_INBOX,
    ICON_JUMP,
    ICON_SEARCH,
    ICON_TREE,
    ICON_WARN,
    OV0,
    OV1,
    POINTER_POP,
    POINTER_PUSH_HAND,
    RED,
    SUB1,
    SURFACE2,
    TEXT,
    YELLOW,
    BodyLine,
    Mode,
    PeekData,
    Prompt,
    Seg,
    VisibleRow,
    confirm_delete_text,
    delete_action_for_entry,
    edit_line_key,
    fit_segs,
    is_needs_you,
    make_line_edit,
    pulse_bright,
    render_border_line,
    render_edit_footer,
    spinner,
    style,
    truncate,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    class Handler:
        screen_size: Any
        cmd: Any
        asyncio_loop: asyncio.AbstractEventLoop

        def write(self, data: bytes | str) -> None: ...
        def on_resize(self, new_size: Any) -> None: ...
        def on_mouse_event(self, mouse_event: Any) -> None: ...
        def perform_default_key_action(self, key_event: Any) -> bool: ...

    TuiLoop: Any
    MouseTracking: Any
    MouseButton: Any
    EventType: Any

    def pending_update(write: Any) -> Any: ...
else:
    from kittens.tui.handler import Handler
    from kittens.tui.loop import EventType, MouseButton
    from kittens.tui.loop import Loop as TuiLoop
    from kittens.tui.operations import MouseTracking, pending_update

_ANIM_INTERVAL = 0.1
_PEEK_MIN_COLS = 72
_PEEK_LINES = 24
_MOVE_DELTAS = {"j": 1, "k": -1, "g": -10_000, "G": 10_000}
_MOVE_SPECS = (
    (("down", "j"), 1),
    (("up", "k"), -1),
    (("g",), -10_000),
    (("shift+g",), 10_000),
)
_NAV_SPECS = ((("h", "left"), "left"), (("l", "right"), "right"))
_SPECIAL_KEYS = (
    ("space", "space"),
    ("tab", "tab"),
    ("shift+m", "M"),
    ("shift+d", "D"),
)
_FALLBACK_CHAR_KEYS = "acdimnrtxy/123456789"


def _matches_any(ev: Any, *specs: str) -> bool:
    return any(ev.matches(s) for s in specs)


def _is_plain(ev: Any) -> bool:
    return bool(ev.text) and not (ev.ctrl or ev.alt or ev.super)


class _StatusHandler(Handler):
    mouse_tracking = MouseTracking.buttons_only

    def __init__(self, *, view: str = HUB_VIEW_INBOX) -> None:
        self._views: dict[str, InboxView | TreeView] = {
            HUB_VIEW_INBOX: InboxView(),
            HUB_VIEW_TREE: TreeView(),
        }
        self._view: InboxView | TreeView = self._views[normalize_hub_view(view)]
        self.snapshot = StatusSnapshot(entries=[], session_panes={})
        self.visible_rows: list[VisibleRow] = []
        self._rendered_lines: list[BodyLine] = []
        self._peek_action_hits: list[tuple[int, int, str]] = []
        self._peek_action_y = -1
        self._last_left_w = 0
        self._last_has_peek = False
        self.selected_idx = 0
        self.scroll_offset = 0
        self._next_req_id = 0
        self._anim_frame = 0
        self.status_note = ""
        self._filter_edit = make_line_edit()
        self._prompt_edit = make_line_edit()
        self.mode = Mode.NORMAL
        self._closing = False
        self._has_snapshot = False
        self._hiding = False
        self._action_in_flight = False
        self._prompt: Prompt | None = None
        self.pending_rm: StatusEntry | None = None
        self._pending_action: tuple[int, str, bool] | None = None
        self._requested_size: tuple[int, int] | None = None
        self._anim_task: asyncio.Task[None] | None = None
        self._peek = PeekData()

    @property
    def view(self) -> str:
        return self._view.name

    @property
    def filter_text(self) -> str:
        return str(self._filter_edit.current_input)

    @filter_text.setter
    def filter_text(self, value: str) -> None:
        self._filter_edit.clear()
        if value:
            self._filter_edit.add_text(value)

    # --- View host callbacks ---

    def note(self, msg: str) -> None:
        self.status_note = msg
        self._draw()

    def redraw(self) -> None:
        self._sync_peek()
        self._draw()

    def peek_lines_for(self, hc_id: str) -> list[str]:
        return self._peek.lines if (hc_id and self._peek.hc_id == hc_id) else []

    def move(self, delta: int) -> None:
        if rows := self.visible_rows:
            prev = self.selected_idx
            self.selected_idx = max(0, min(len(rows) - 1, self.selected_idx + delta))
            self.status_note = ""
            if self.selected_idx != prev:
                self._sync_peek()
            self._draw()

    def select_key(self, key: str) -> bool:
        for idx, row in enumerate(self.visible_rows):
            if row.entry.key == key:
                self.selected_idx = idx
                self._sync_peek()
                return True
        return False

    def open_prompt(self, prompt: Prompt) -> None:
        self._prompt = prompt
        self._prompt_edit = make_line_edit(prompt.text)
        self.mode = Mode.PROMPT
        self._draw()

    def fail_prompt(self, msg: str) -> None:
        if self._prompt is not None:
            self._prompt.error = msg
        self._draw()

    def close_prompt(self) -> None:
        self._reset_transient(clear_filter=False)

    def cancel_mode(self) -> None:
        was_filter = self.mode == Mode.FILTER
        self._reset_transient(clear_filter=was_filter)
        if was_filter:
            self._rebuild_visible()
        self._draw()

    def confirm_delete(self, entry: StatusEntry) -> None:
        self.pending_rm = entry
        self.mode = Mode.CONFIRM_RM
        self._draw()

    def rebuild_and_draw(self, *, preserve_key: str | None = None) -> None:
        self._rebuild_visible(preserve_key=preserve_key)
        self._sync_peek()
        self._draw()

    def run_action(
        self, payload: dict[str, Any], *, ok_note: str = "", busy_note: str = ""
    ) -> None:
        action = payload.get("action")
        is_urgent = action == "back"
        if not is_urgent and self._action_in_flight:
            return
        if action in ("back", "focus"):
            self._on_hidden()
        if action == "back":
            self._reset_transient(clear_filter=True)
            self.status_note = ""
        if self._try_pty_action(payload):
            return
        if not is_urgent:
            self._action_in_flight = True
        if busy_note:
            self.note(busy_note)
        self._next_req_id += 1
        req_id = self._next_req_id
        if not is_urgent:
            self._pending_action = (req_id, ok_note, True)
        if not self._write_pty_raw(encode_hub_osc({**payload, "id": req_id})):
            self._pending_action = None
            self._finish_action(
                "Hub PTY writer is not available",
                ok_note=ok_note,
                track_busy=not is_urgent,
            )

    # --- Kitty lifecycle & animation ---

    def initialize(self) -> None:
        self.cmd.set_cursor_visible(False)
        self.cmd.set_line_wrapping(False)
        self._write_pty_raw(POINTER_PUSH_HAND.encode("ascii"))
        self._draw()
        self._write_pty_raw(encode_hub_osc({"action": "ready"}))

    def finalize(self) -> None:
        self._closing = True
        self._stop_anim()
        self._write_pty_raw(POINTER_POP.encode("ascii"))
        self.cmd.set_cursor_visible(True)
        self.cmd.set_line_wrapping(True)

    def perform_default_key_action(self, ev: Any) -> bool:
        if self.mode in (Mode.FILTER, Mode.PROMPT):
            return False
        return bool(super().perform_default_key_action(ev))

    def on_resize(self, new_size: Any) -> None:
        super().on_resize(new_size)
        if not self._hiding:
            self._draw()

    def on_key(self, key_event: Any) -> None:
        self.on_key_event(key_event)

    def on_interrupt(self) -> None:
        if self.mode != Mode.NORMAL:
            self.cancel_mode()
        else:
            self._on_escape_normal()

    def on_eot(self) -> None:
        if self.mode == Mode.FILTER:
            self._filter_edit.delete()
            self._rebuild_visible(snap_filter=True)
            self._sync_peek()
            self._draw()
        elif self.mode == Mode.PROMPT and self._prompt is not None:
            self._prompt_edit.delete()
            self._prompt.text = str(self._prompt_edit.current_input)
            self._prompt.error = ""
            self._draw()
        else:
            self.run_action({"action": "back"})

    def _counts(self) -> tuple[int, int]:
        urgent = 0
        working = 0
        for e in self.snapshot.entries:
            if e.section in INBOX_SECTIONS and not e.record_id:
                if is_needs_you(e):
                    urgent += 1
                elif (not e.seen and e.state == "working") or e.state == "running":
                    working += 1
        return urgent, working

    def _needs_animation(self) -> bool:
        if self._closing or self._hiding:
            return False
        urgent, working = self._counts()
        return (
            not self._has_snapshot
            or (self._action_in_flight and bool(self.status_note))
            or self._peek.loading
            or urgent > 0
            or working > 0
            or any(self._view.row_animates(r) for r in self.visible_rows)
        )

    def _stop_anim(self) -> None:
        if self._anim_task is not None:
            self._anim_task.cancel()
            self._anim_task = None

    def _sync_anim(self) -> None:
        if not self._needs_animation():
            self._stop_anim()
            return
        if self._anim_task is not None and not self._anim_task.done():
            return
        try:
            loop = self.asyncio_loop
        except (AttributeError, RuntimeError):
            return

        async def _tick() -> None:
            try:
                while self._needs_animation():
                    await asyncio.sleep(_ANIM_INTERVAL)
                    if not self._needs_animation():
                        break
                    self._anim_frame = (self._anim_frame + 1) % 1000
                    self._draw()
            except asyncio.CancelledError:
                return
            finally:
                if self._anim_task is asyncio.current_task():
                    self._anim_task = None

        self._anim_task = loop.create_task(_tick())

    # --- PTY DCS / OSC protocol ---

    def _on_hidden(self) -> None:
        self._hiding = True
        self._stop_anim()

    def on_kitty_cmd_response(self, response: dict[str, Any]) -> None:
        if self._closing or not isinstance(response, dict):
            return
        kind = response.get("herdr")
        if kind == "hidden":
            self._on_hidden()
        elif kind == "snapshot":
            try:
                snap, shown, view = decode_hub_snapshot(response)
            except (TypeError, ValueError, KeyError):
                return
            self._apply_snapshot(snap, shown=shown, view=view)
        elif kind == "peek":
            hc_id, lines, err = decode_hub_peek(response)
            if hc_id and hc_id == self._peek.hc_id:
                self._peek = PeekData(
                    hc_id=hc_id, lines=lines, error=err, loading=False
                )
                if not self._hiding:
                    self._draw()
        elif kind == "reply" and (pending := self._pending_action) is not None:
            req_id, ok_note, track_busy = pending
            if response.get("id") == req_id:
                self._pending_action = None
                raw_err = response.get("error")
                self._finish_action(
                    str(raw_err) if raw_err else None,
                    ok_note=ok_note,
                    track_busy=track_busy,
                )

    def _write_pty_raw(self, data: bytes) -> bool:
        if self.__dict__.get("write") is None and not hasattr(self, "_schedule_write"):
            return False
        self.write(data)
        return True

    def _write_pty_cmds(self, *commands: tuple[str, dict[str, Any]]) -> bool:
        return self._write_pty_raw(
            b"".join(encode_kitty_cmd(n, p, no_response=True) for n, p in commands)
        )

    def _try_pty_action(self, payload: dict[str, Any]) -> bool:
        action = payload.get("action")
        if action == "back":
            return self._write_pty_cmds(
                ("set-float-spec", {"settings": ["hidden=yes"], "self": True})
            )
        if action == "focus" and payload.get("window_id") is not None:
            wid = int(payload["window_id"])
            return self._write_pty_cmds(
                ("set-float-spec", {"settings": ["hidden=yes"], "self": True}),
                ("focus-window", {"match": f"id:{wid}"}),
            )
        return False

    def _sync_hub_size(self, desired_rows: int) -> None:
        clamped_rows = clamp_hub_rows(desired_rows)
        target = (HUB_COLUMNS, clamped_rows)
        if (
            self._closing
            or self._hiding
            or not self._has_snapshot
            or self._requested_size == target
        ):
            return
        cur_size = (int(self.screen_size.cols), int(self.screen_size.rows))
        if self._requested_size is None and target == cur_size:
            self._requested_size = target
            return
        self._requested_size = target
        self._write_pty_cmds(
            (
                "set-float-spec",
                {"settings": [f"size={HUB_COLUMNS}x{clamped_rows}"], "self": True},
            )
        )

    def _sync_peek(self, *, force: bool = False) -> None:
        if self._closing or self._hiding:
            return
        row = self._current_row()
        entry = row.entry if row is not None else None
        if entry is None or entry.section in ("machine", "session") or not entry.hc_id:
            if self._peek.hc_id:
                self._peek = PeekData()
            return
        if not force and self._peek.hc_id == entry.hc_id and not self._peek.loading:
            return
        keep_lines = self._peek.lines if self._peek.hc_id == entry.hc_id else []
        self._peek = PeekData(
            hc_id=entry.hc_id, lines=keep_lines, loading=not bool(keep_lines)
        )
        self._write_pty_raw(
            encode_hub_osc(
                {
                    "action": "peek",
                    "hc_id": entry.hc_id,
                    "window_id": entry.window_id,
                    "lines": _PEEK_LINES,
                }
            )
        )

    def _switch_view(self, target_view: str) -> None:
        norm = normalize_hub_view(target_view)
        if norm == self._view.name:
            return
        self._view = self._views[norm]
        self.scroll_offset = 0
        self.status_note = ""
        self._reset_transient(clear_filter=True)
        self.visible_rows = self._view.build_rows(self.snapshot, self.filter_text)
        self.selected_idx = self._view.default_index(self.visible_rows)
        self._write_pty_raw(encode_hub_osc({"action": "set_view", "view": norm}))
        self._sync_peek(force=True)
        self._draw()

    def _apply_snapshot(
        self, snap: StatusSnapshot, *, shown: bool = False, view: str | None = None
    ) -> None:
        if self._closing:
            return
        self._has_snapshot = True
        self.snapshot = snap
        view_changed = False
        if view is not None:
            target = normalize_hub_view(view)
            view_changed = target != self._view.name
            self._view = self._views[target]
        if shown or view_changed:
            self._hiding = False
            self._anim_frame = 0
            self.scroll_offset = 0
            self._requested_size = None
            self._reset_transient(clear_filter=True)
            self._view.reset_view_state()
            if not self._action_in_flight:
                self.status_note = ""
            self.visible_rows = self._view.build_rows(self.snapshot, self.filter_text)
            self.selected_idx = self._view.default_index(self.visible_rows)
            self._peek = PeekData()
        else:
            self._rebuild_visible()
        if not self._hiding:
            self._sync_peek(force=True)
            self._draw()

    def _finish_action(
        self, err: str | None, *, ok_note: str, track_busy: bool = True
    ) -> None:
        if track_busy:
            self._action_in_flight = False
        if self._closing:
            return
        if self._hiding:
            self.status_note = err or ""
        elif err or ok_note or track_busy:
            self.note(err or ok_note)

    # --- State & selection ---

    def _current_row(self) -> VisibleRow | None:
        rows = self.visible_rows
        return rows[max(0, min(self.selected_idx, len(rows) - 1))] if rows else None

    def _reset_transient(self, *, clear_filter: bool = True) -> None:
        self.mode = Mode.NORMAL
        self._prompt = None
        self.pending_rm = None
        if clear_filter:
            self.filter_text = ""

    def _rebuild_visible(
        self, *, preserve_key: str | None = None, snap_filter: bool = False
    ) -> None:
        target_key = preserve_key or (
            prev.entry.key if (prev := self._current_row()) is not None else None
        )
        self.visible_rows = self._view.build_rows(self.snapshot, self.filter_text)
        rows = self.visible_rows
        found = target_key is not None and any(r.entry.key == target_key for r in rows)
        if found and target_key is not None:
            self.selected_idx = next(
                i for i, r in enumerate(rows) if r.entry.key == target_key
            )
        if self.filter_text.strip() and rows:
            best = max(r.match_score for r in rows)
            if not found or (
                snap_filter and rows[self.selected_idx].match_score < best
            ):
                self.selected_idx = next(
                    (i for i, r in enumerate(rows) if r.match_score == best), 0
                )
                self.scroll_offset = 0
        elif not found:
            self.selected_idx = (
                max(0, min(self.selected_idx, len(rows) - 1)) if rows else 0
            )

    def _jump_digit(self, digit: int) -> None:
        for idx, row in enumerate(self.visible_rows):
            if row.digit == digit:
                if idx == self.selected_idx:
                    self._view.on_activate(row, self)
                else:
                    self.selected_idx = idx
                    self.status_note = ""
                    self._sync_peek()
                    self._draw()
                return

    # --- Mouse & keyboard input ---

    def on_mouse_event(self, mouse_event: Any) -> None:
        if self._closing or self._hiding:
            return
        if mouse_event.type is EventType.PRESS and self.mode in (
            Mode.NORMAL,
            Mode.FILTER,
        ):
            if mouse_event.buttons == MouseButton.WHEEL_UP:
                self.move(-1)
                return
            if mouse_event.buttons == MouseButton.WHEEL_DOWN:
                self.move(1)
                return
        super().on_mouse_event(mouse_event)

    def on_click(self, mouse_event: Any) -> None:
        if (
            self._closing
            or self._hiding
            or not self._has_snapshot
            or mouse_event.buttons != MouseButton.LEFT
            or self.mode == Mode.PROMPT
        ):
            return
        if self.mode == Mode.CONFIRM_RM:
            self.cancel_mode()
            return

        cx, cy = int(mouse_event.cell_x), int(mouse_event.cell_y)
        if cy == 0:
            if 5 <= cx <= 6:
                self._switch_view(HUB_VIEW_INBOX)
            elif 7 <= cx <= 9:
                self._switch_view(HUB_VIEW_TREE)
            return

        if self._last_has_peek and cy == self._peek_action_y:
            peek_x = cx - (2 + self._last_left_w)
            for start_x, end_x, key in self._peek_action_hits:
                if start_x <= peek_x <= end_x:
                    if key == "↵":
                        if (row := self._current_row()) is not None:
                            self._view.on_activate(row, self)
                    else:
                        self._dispatch_normal_key(key)
                    return

        if self._last_has_peek and cx > self._last_left_w:
            return
        body_idx = cy - 1
        if not (0 <= body_idx < len(self._rendered_lines)):
            return
        row_idx = self._rendered_lines[body_idx].row_idx
        if row_idx is None or not (0 <= row_idx < len(self.visible_rows)):
            return
        row = self.visible_rows[row_idx]
        if (
            row.chevron_cols is not None
            and row.chevron_cols[0] <= cx - 1 <= row.chevron_cols[1]
        ):
            self.selected_idx = row_idx
            self.status_note = ""
            if self._view.on_chevron_click(row, self):
                return
        if row_idx == self.selected_idx:
            if self.mode == Mode.FILTER:
                self.mode = Mode.NORMAL
            self._view.on_activate(row, self)
            return
        self.selected_idx = row_idx
        self.status_note = ""
        self._sync_peek()
        self._draw()

    def _on_escape_normal(self) -> None:
        if self.filter_text:
            self.filter_text = ""
            self._rebuild_visible()
            self._sync_peek()
            self._draw()
        else:
            self.run_action({"action": "back"})

    def _confirm_rm(self, ch: str) -> None:
        entry = self.pending_rm
        self.pending_rm = None
        self.mode = Mode.NORMAL
        if ch.lower() != "y" or entry is None:
            self.note("cancelled")
            return
        if spec := delete_action_for_entry(entry):
            payload, ok_note, busy_note = spec
            self.run_action(payload, ok_note=ok_note, busy_note=busy_note)

    def _dispatch_normal_key(self, key: str) -> bool:
        if key in _MOVE_DELTAS:
            self.move(_MOVE_DELTAS[key])
            return True
        if len(key) == 1 and "1" <= key <= "9":
            self._jump_digit(int(key))
            return True
        if key == "tab":
            self._switch_view(
                HUB_VIEW_TREE if self._view.name == HUB_VIEW_INBOX else HUB_VIEW_INBOX
            )
            return True
        if key == "/":
            self.mode = Mode.FILTER
            self.note("")
            return True
        if key == "q":
            self.run_action({"action": "back"})
            return True
        if key == "o":
            if (row := self._current_row()) is not None:
                self._view.on_activate(row, self)
            return True
        mapped = {"h": "left", "l": "right", " ": "space"}.get(key, key)
        return self._view.on_key(mapped, self._current_row(), self.snapshot, self)

    def on_text(self, text: str, _in_bracketed_paste: bool = False) -> None:
        if not _in_bracketed_paste and text == "\x1b":
            self.on_interrupt()
            return
        if not _in_bracketed_paste and text == "\t" and self.mode == Mode.NORMAL:
            self._dispatch_normal_key("tab")
            return
        printable = "".join(c for c in text if c.isprintable())
        if not printable:
            return
        if self.mode == Mode.FILTER:
            self._filter_edit.add_text(printable)
            self._rebuild_visible(snap_filter=True)
            self._sync_peek()
            self._draw()
        elif self.mode == Mode.PROMPT and self._prompt is not None:
            self._prompt_edit.add_text(printable)
            self._prompt.text = str(self._prompt_edit.current_input)
            self._prompt.error = ""
            self._draw()
        elif not _in_bracketed_paste:
            if self.mode == Mode.CONFIRM_RM:
                self._confirm_rm(printable[0])
                return
            for idx, ch in enumerate(printable):
                if self.mode != Mode.NORMAL:
                    self.on_text(printable[idx:], False)
                    return
                if self._dispatch_normal_key(ch) and ch == "q":
                    return

    def on_key_event(self, ev: Any, _in_bracketed_paste: bool = False) -> None:
        if ev.type not in (1, 2) or ev.key.endswith(
            ("_SHIFT", "_CONTROL", "_ALT", "_SUPER", "_HYPER", "_META", "_LOCK")
        ):
            return
        if self.mode == Mode.CONFIRM_RM:
            if ev.type == 1:
                yes = _matches_any(ev, "y", "shift+y") or ev.text.lower() == "y"
                self._confirm_rm("y" if yes else "n")
            return
        if self.mode == Mode.FILTER:
            if _matches_any(ev, "esc", "ctrl+c"):
                self.cancel_mode()
            elif _matches_any(ev, "enter", "kp_enter"):
                self.mode = Mode.NORMAL
                if (row := self._current_row()) is not None:
                    self._view.on_activate(row, self)
            elif _matches_any(ev, "down", "ctrl+n"):
                self.move(1)
            elif _matches_any(ev, "up", "ctrl+p"):
                self.move(-1)
            elif edit_line_key(self._filter_edit, ev):
                self._rebuild_visible(snap_filter=True)
                self._sync_peek()
                self._draw()
            elif _is_plain(ev):
                self.on_text(ev.text)
            return
        if self.mode == Mode.PROMPT and (pr := self._prompt) is not None:
            if _matches_any(ev, "esc", "ctrl+c"):
                self.cancel_mode()
            elif _matches_any(ev, "enter", "kp_enter"):
                self._view.submit_prompt(pr, self.snapshot, self)
            elif edit_line_key(self._prompt_edit, ev):
                pr.text = str(self._prompt_edit.current_input)
                pr.error = ""
                self._draw()
            elif _is_plain(ev):
                self.on_text(ev.text)
            return

        for specs, delta in _MOVE_SPECS:
            if _matches_any(ev, *specs):
                self.move(delta)
                return
        for specs, nav in _NAV_SPECS:
            if _matches_any(ev, *specs):
                self._view.on_key(nav, self._current_row(), self.snapshot, self)
                return
        if ev.type != 1:
            return
        if ev.matches("esc"):
            self._on_escape_normal()
        elif _matches_any(ev, "ctrl+c", "q"):
            self.run_action({"action": "back"})
        elif _matches_any(ev, "enter", "kp_enter", "o"):
            if (row := self._current_row()) is not None:
                self._view.on_activate(row, self)
        elif (
            mapped := next((m for spec, m in _SPECIAL_KEYS if ev.matches(spec)), None)
        ) is not None:
            self._dispatch_normal_key(mapped)
        elif _is_plain(ev):
            self._dispatch_normal_key(ev.text[0])
        elif (
            fallback := next((k for k in _FALLBACK_CHAR_KEYS if ev.matches(k)), None)
        ) is not None:
            self._dispatch_normal_key(fallback)

    # --- Rendering ---

    def _top_border(self, cols: int) -> str:
        urgent, working = self._counts()
        in_inbox = self._view.name == HUB_VIEW_INBOX
        bolt_col = (
            YELLOW if (urgent and pulse_bright(self._anim_frame)) or urgent else CYAN
        )
        left = [
            Seg(" "),
            Seg(f"{ICON_BOLT} ", bolt_col, bold=urgent > 0),
            Seg(f"{ICON_INBOX} ", TEXT if in_inbox else SURFACE2, bold=in_inbox),
            Seg(f"{ICON_TREE} ", TEXT if not in_inbox else SURFACE2, bold=not in_inbox),
        ]
        right: list[Seg] = []
        if self._has_snapshot:
            if urgent:
                right.extend([Seg(f" {ICON_WARN} ", YELLOW), Seg(f"{urgent} ", OV1)])
            if working:
                right.extend(
                    [
                        Seg(f" {spinner(self._anim_frame)} ", CYAN),
                        Seg(f"{working} ", OV1),
                    ]
                )
            if not urgent and not working:
                right.append(Seg(f" {ICON_CHECK} ", GREEN))
        return render_border_line("╭", "╮", left, right, cols)

    def _bottom_border(self, cols: int) -> str:
        left: list[Seg] = []
        right: list[Seg] = []
        if self.snapshot.error:
            left = [Seg(f" {truncate(self.snapshot.error, max(8, cols - 8))} ", RED)]
        elif self.status_note:
            note_txt = truncate(self.status_note, max(8, cols - 10))
            left = (
                [Seg(f" {spinner(self._anim_frame)} {note_txt} ", CYAN)]
                if self._action_in_flight
                else [Seg(f" {note_txt} ", OV1)]
            )
        elif self.filter_text and self.mode == Mode.NORMAL:
            ft = truncate(self.filter_text, max(8, cols - 16))
            left = [Seg(f" {ICON_SEARCH} ", CYAN), Seg(f"{ft} · Esc ", OV1)]
        elif self._has_snapshot:
            max_d = max((r.digit or 0 for r in self.visible_rows), default=0)
            other_ic = ICON_TREE if self._view.name == HUB_VIEW_INBOX else ICON_INBOX
            left = [Seg(" ")]
            if max_d:
                left.extend(
                    [Seg(f"1-{max_d}", SUB1, bold=True), Seg(f" {ICON_JUMP}  ", OV0)]
                )
            left.extend(
                [
                    Seg("/", SUB1, bold=True),
                    Seg(f" {ICON_SEARCH}  ", OV0),
                    Seg("⇥", SUB1, bold=True),
                    Seg(f" {other_ic} ", OV0),
                ]
            )
            if self.visible_rows:
                right = [
                    Seg(f" {self.selected_idx + 1}/{len(self.visible_rows)} ", OV1)
                ]
        return render_border_line("╰", "╯", left, right, cols)

    def _render_tray(self, inner: int) -> tuple[list[str], int | None]:
        if self.mode == Mode.FILTER:
            empty = bool(self.filter_text.strip()) and not self.visible_rows
            hint = "  (no matches · Esc)" if empty else "  (↵ open · Esc)"
            text, cur_x = render_edit_footer(
                f" {ICON_SEARCH} ", self._filter_edit, hint, inner
            )
            return [
                fit_segs([Seg(text, RED if empty else CYAN, bold=True)], inner)
            ], cur_x

        if self.mode == Mode.PROMPT and (pr := self._prompt) is not None:
            prefix = (
                f" {pr.error} | {pr.label}: {pr.prefix}"
                if pr.error
                else f" {pr.label}: {pr.prefix}"
            )
            hint = "" if pr.error else f"  ({pr.hint})"
            text, cur_x = render_edit_footer(prefix, self._prompt_edit, hint, inner)
            return [
                fit_segs([Seg(text, RED if pr.error else CYAN, bold=True)], inner)
            ], cur_x

        if self.mode == Mode.CONFIRM_RM and self.pending_rm is not None:
            msg = truncate(f" {confirm_delete_text(self.pending_rm)} [y/N]", inner)
            return [fit_segs([Seg(msg, YELLOW, bold=True)], inner)], None

        return [], None

    def _write_frame(
        self,
        *,
        top: str,
        body: list[str],
        tray: list[str],
        tray_cursor_x: int | None,
        bottom: str,
        cols: int,
        rows: int,
    ) -> None:
        inner = max(1, cols - 2)
        vbar = style("│", fg=BORDER)

        def _box(line: str) -> str:
            return f"{vbar}{line}\x1b[{cols}G{vbar}\x1b[K"

        tray_h = (1 + len(tray)) if tray else 0
        max_body = max(0, rows - 2 - tray_h)
        framed = [top, *(_box(line) for line in body[:max_body])]

        cursor_xy: tuple[int, int] | None = None
        if tray:
            if len(framed) + len(tray) + 2 <= rows:
                framed.append(style(f"├{'─' * inner}┤", fg=BORDER))
            first_tray_y = len(framed)
            framed.extend(_box(tline) for tline in tray)
            if tray_cursor_x is not None and first_tray_y < rows:
                cursor_xy = (1 + tray_cursor_x, first_tray_y)

        framed.append(bottom)
        with pending_update(self.write):
            self.cmd.clear_screen()
            self.cmd.set_cursor_position(0, 0)
            self.write("\r\n".join(framed[:rows]))
            if cursor_xy is not None:
                self.cmd.set_cursor_shape("beam")
                self.cmd.set_cursor_position(*cursor_xy)
                self.cmd.set_cursor_visible(True)
            else:
                self.cmd.set_cursor_visible(False)
        self._sync_anim()

    def _draw(self) -> None:
        cols = max(8, int(self.screen_size.cols))
        rows = max(HUB_MIN_ROWS, int(self.screen_size.rows))
        inner = max(1, cols - 2)
        tray_h = 2 if self.mode in (Mode.FILTER, Mode.PROMPT, Mode.CONFIRM_RM) else 0
        max_body = max(1, rows - 2 - tray_h)
        frame = self._anim_frame

        if not self._has_snapshot:
            self._rendered_lines = []
            self._peek_action_hits = []
            self._peek_action_y = -1
            self._last_has_peek = False
            self._write_frame(
                top=self._top_border(cols),
                body=[fit_segs([Seg(f" {spinner(frame)}", CYAN)], inner)],
                tray=[],
                tray_cursor_x=None,
                bottom=self._bottom_border(cols),
                cols=cols,
                rows=rows,
            )
            return

        show_peek = cols >= _PEEK_MIN_COLS
        left_w = min(HUB_LEFT_PEEK_COLS, max(28, inner // 2)) if show_peek else inner
        peek_w = max(0, inner - left_w - 1) if show_peek else 0

        body_lines = self._view.render_body(
            self.visible_rows,
            self.snapshot,
            left_w,
            selected_idx=self.selected_idx,
            filtering=bool(self.filter_text),
            frame=frame,
        )

        cur_row = self._current_row()
        cur_entry = cur_row.entry if cur_row is not None else None
        min_peek_h = peek_min_height(cur_entry, self.snapshot)
        desired_rows = 2 + tray_h + max(1, len(body_lines), min_peek_h)
        if self.mode == Mode.FILTER or self.filter_text:
            cur_h = max(rows, self._requested_size[1] if self._requested_size else rows)
            self._sync_hub_size(max(cur_h, desired_rows))
        else:
            self._sync_hub_size(desired_rows)

        sel_indices = [
            i for i, ln in enumerate(body_lines) if ln.row_idx == self.selected_idx
        ]
        sel_start = sel_indices[0] if sel_indices else 0
        sel_end = sel_indices[-1] if sel_indices else 0

        max_scroll = max(0, len(body_lines) - max_body)
        self.scroll_offset = max(0, min(self.scroll_offset, max_scroll))
        if sel_start < self.scroll_offset:
            self.scroll_offset = sel_start
        elif sel_end >= self.scroll_offset + max_body:
            self.scroll_offset = min(max_scroll, sel_end - max_body + 1)

        page = body_lines[self.scroll_offset : self.scroll_offset + max_body]
        self._rendered_lines = page
        self._last_left_w = left_w
        self._last_has_peek = show_peek and peek_w > 0

        if show_peek and peek_w > 0:
            pane_h = max(len(page), min(max_body, min_peek_h))
            peek_lines, action_hits = render_peek(
                cur_entry, self.snapshot, self._peek, peek_w, pane_h, frame=frame
            )
            self._peek_action_hits = action_hits
            self._peek_action_y = 1 + pane_h - 1 if action_hits else -1
            sep = style("│", fg=DIVIDER)
            blank_left = fit_segs([], left_w)
            combined = [
                f"{page[i].text if i < len(page) else blank_left}{sep}{peek_lines[i]}"
                for i in range(pane_h)
            ]
        else:
            self._peek_action_hits = []
            self._peek_action_y = -1
            combined = [ln.text for ln in page]

        tray, tray_cur_x = self._render_tray(inner)
        self._write_frame(
            top=self._top_border(cols),
            body=combined,
            tray=tray,
            tray_cursor_x=tray_cur_x,
            bottom=self._bottom_border(cols),
            cols=cols,
            rows=rows,
        )


def _parse_initial_view(args: Sequence[str]) -> str:
    for idx, arg in enumerate(args):
        if arg == "--view" and idx + 1 < len(args):
            return normalize_hub_view(args[idx + 1])
        if arg.startswith("--view="):
            return normalize_hub_view(arg.split("=", 1)[1])
    return HUB_VIEW_INBOX


def main(args: list[str]) -> None:
    TuiLoop().loop(_StatusHandler(view=_parse_initial_view(args)))
