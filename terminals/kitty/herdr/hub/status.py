from __future__ import annotations

import asyncio
import os
import sys
from typing import TYPE_CHECKING, Any

if not __package__:
    _KITTY_DIR = os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    )
    if _KITTY_DIR not in sys.path:
        sys.path.insert(0, _KITTY_DIR)
    __package__ = "herdr.hub"

from ..common import (
    HUB_MIN_ROWS,
    HUB_VIEW_INBOX,
    HUB_VIEW_TREE,
    INBOX_SECTIONS,
    StatusEntry,
    StatusSnapshot,
    decode_hub_snapshot,
    encode_hub_osc,
    encode_kitty_cmd,
    normalize_hub_view,
    random_session_name,
)
from .details import render_details
from .ui import (
    BORDER,
    CYAN,
    DIVIDER,
    GREEN,
    ICON_BOLT,
    ICON_CHECK,
    ICON_INBOX,
    ICON_JUMP,
    ICON_PLUS,
    ICON_SEARCH,
    ICON_TERM,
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
    DetailHit,
    Mode,
    Prompt,
    Seg,
    VisibleRow,
    action_for_entry,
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
from .view import HubView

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
_DETAILS_MIN_COLS = 72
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
)
_FALLBACK_CHAR_KEYS = "acdprtix/123456789"


def _matches_any(ev: Any, *specs: str) -> bool:
    return any(ev.matches(s) for s in specs)


def _is_plain(ev: Any) -> bool:
    return bool(ev.text) and not (ev.ctrl or ev.alt or ev.super)


class _StatusHandler(Handler):
    mouse_tracking = MouseTracking.full

    def __init__(self, *, view: str = HUB_VIEW_INBOX) -> None:
        self._view = HubView()
        self._focused_pane = normalize_hub_view(view)
        self._pane_last_key: dict[str, str] = {}
        self.snapshot = StatusSnapshot(entries=[], session_panes={})
        self.visible_rows: list[VisibleRow] = []
        self._rendered_lines: list[BodyLine] = []
        self._action_hits: list[tuple[int, int, str]] = []
        self._detail_hits: list[DetailHit] = []
        self._action_y = -1
        self._last_left_w = 0
        self._last_has_details = False
        self._hover_btn = ""
        self._hover_detail_key = ""
        self._last_hover_cell: tuple[int, int] | None = None
        self.selected_idx = 0
        self._tree_scroll = 0
        self._agent_scroll = 0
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
        self._anim_task: asyncio.Task[None] | None = None

    @property
    def view(self) -> str:
        return self._focused_pane

    @property
    def filter_text(self) -> str:
        return str(self._filter_edit.current_input)

    def _current_row(self) -> VisibleRow | None:
        if 0 <= self.selected_idx < len(self.visible_rows):
            return self.visible_rows[self.selected_idx]
        return None

    def _sync_focused_pane(self) -> None:
        if (row := self._current_row()) is None:
            return
        self._pane_last_key[row.pane] = row.entry.key
        if row.pane != self._focused_pane:
            self._focused_pane = row.pane
            self._emit_action({"action": "set_view", "view": self._focused_pane})

    # --- Host interface exposed to HubView ---

    def random_name(self) -> str:
        return random_session_name()

    def note(self, text: str) -> None:
        self.status_note = text
        self._draw()

    def draw(self) -> None:
        self._draw()

    def rebuild_and_draw(self) -> None:
        self._rebuild_visible()
        self._draw()

    def select_key(self, key: str) -> None:
        for idx, row in enumerate(self.visible_rows):
            if row.entry.key == key:
                self.selected_idx = idx
                self._sync_focused_pane()
                self._draw()
                return

    def _clear_hover(self, *, reset_cell: bool = True) -> None:
        self._hover_btn = ""
        self._hover_detail_key = ""
        if reset_cell:
            self._last_hover_cell = None

    def _hit_detail(self, dx: int, dy: int) -> DetailHit | None:
        for h in self._detail_hits:
            if h.x0 < dx < h.x1 and h.y0 < dy < h.y1:
                return h
        for h in self._detail_hits:
            if h.x0 <= dx <= h.x1 and h.y0 <= dy <= h.y1:
                return h
        return None

    def _activate_detail_entry(self, entry: StatusEntry) -> None:
        if (action := action_for_entry(entry)) is None:
            self.note("no action for item")
            return
        busy = f"attaching {entry.hc_id}…" if action["action"] == "attach" else ""
        self.run_action(action, busy_note=busy)

    def open_prompt(self, prompt: Prompt) -> None:
        self.mode = Mode.PROMPT
        self._prompt = prompt
        self._prompt_edit.clear()
        if prompt.text:
            self._prompt_edit.add_text(prompt.text)
        self.pending_rm = None
        self.status_note = ""
        self._clear_hover()
        self._draw()

    def close_prompt(self) -> None:
        self.mode = Mode.NORMAL
        self._prompt = None

    def confirm_delete(self, entry: StatusEntry) -> None:
        self.mode = Mode.CONFIRM_RM
        self.pending_rm = entry
        self.status_note = ""
        self._clear_hover()
        self._draw()

    def cancel_mode(self, *, clear_filter: bool = False) -> None:
        self._reset_transient(clear_filter=clear_filter)
        if clear_filter:
            self._rebuild_visible()
        self._draw()

    # --- Kitty IPC & lifecycle ---

    def _emit_action(self, payload: dict[str, Any]) -> None:
        self.write(encode_hub_osc(payload))

    def _emit_kitty_cmd(self, name: str, payload: dict[str, Any]) -> None:
        self.write(encode_kitty_cmd(name, payload, no_response=True))

    def _hide_float_locally(self) -> None:
        self._hiding = True
        self._clear_hover()
        self._stop_anim()
        self._emit_kitty_cmd(
            "set-float-spec", {"match": "self", "settings": ["hidden=yes"]}
        )

    def run_action(
        self,
        payload: dict[str, Any],
        *,
        ok_note: str = "",
        busy_note: str = "",
    ) -> None:
        act = str(payload.get("action") or "")
        if act in ("back", "focus", "open", "attach", "new_pane"):
            self._hide_float_locally()
            if act == "focus" and payload.get("window_id") is not None:
                self._emit_kitty_cmd(
                    "focus-window", {"match": f"id:{int(payload['window_id'])}"}
                )
                return
            self._emit_action(payload)
            return

        self._next_req_id += 1
        req_id = self._next_req_id
        self._pending_action = (req_id, ok_note, True)
        self._action_in_flight = True
        if busy_note:
            self.status_note = busy_note
            self._draw()
        self._emit_action({**payload, "id": req_id})

    def initialize(self) -> None:
        self.cmd.set_cursor_visible(False)
        self.cmd.set_line_wrapping(False)
        self.write(POINTER_PUSH_HAND)
        self._draw()
        self._emit_action({"action": "ready"})

    def finalize(self) -> None:
        self._closing = True
        self._stop_anim()
        self.write(POINTER_POP)
        self.cmd.set_cursor_visible(True)
        self.cmd.set_line_wrapping(True)

    def on_interrupt(self) -> None:
        self.run_action({"action": "back"})

    def on_eot(self) -> None:
        if self.mode == Mode.FILTER:
            self._filter_edit.delete()
            self._rebuild_visible(snap_filter=True)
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
                elif e.state in ("working", "running"):
                    working += 1
        return urgent, working

    def _needs_animation(self) -> bool:
        if self._closing or self._hiding:
            return False
        urgent, working = self._counts()
        return (
            not self._has_snapshot
            or (self._action_in_flight and bool(self.status_note))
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
        loop = getattr(self, "asyncio_loop", None)
        if loop is None:
            return

        async def _tick() -> None:
            try:
                while not self._closing and self._needs_animation():
                    await asyncio.sleep(_ANIM_INTERVAL)
                    if self._closing or not self._needs_animation():
                        break
                    self._anim_frame = (self._anim_frame + 1) % 1000
                    self._draw()
            except asyncio.CancelledError:
                return

        self._anim_task = loop.create_task(_tick())

    def on_resize(self, new_size: Any) -> None:
        super().on_resize(new_size)
        self._draw()

    def on_kitty_cmd_response(self, response: dict[str, Any]) -> None:
        kind = response.get("herdr")
        if kind == "snapshot":
            snap, shown, view = decode_hub_snapshot(response)
            self._apply_snapshot(snap, shown=shown, view=view)
        elif kind == "reply":
            raw_id = response.get("id")
            err = str(response["error"]) if response.get("error") else None
            if self._pending_action is not None and raw_id == self._pending_action[0]:
                _, ok_note, track_busy = self._pending_action
                self._pending_action = None
                self._finish_action(err, ok_note=ok_note, track_busy=track_busy)
            elif err:
                self.note(err)
        elif kind == "hidden":
            self._hiding = True
            self._clear_hover()
            self._stop_anim()

    # --- State & selection ---

    def _reset_transient(self, *, clear_filter: bool = False) -> None:
        self.mode = Mode.NORMAL
        self._prompt = None
        self.pending_rm = None
        self._clear_hover()
        if clear_filter:
            self._filter_edit.clear()

    def _focus_pane(self, target_pane: str) -> None:
        norm = normalize_hub_view(target_pane)
        indices = self._view.pane_indices(self.visible_rows, norm)
        if not indices:
            return
        if (cur := self._current_row()) is not None:
            self._pane_last_key[cur.pane] = cur.entry.key
        changed = norm != self._focused_pane
        self._focused_pane = norm
        if changed:
            self._emit_action({"action": "set_view", "view": norm})
        saved_key = self._pane_last_key.get(norm)
        target_idx = next(
            (i for i in indices if self.visible_rows[i].entry.key == saved_key),
            None,
        )
        if target_idx is None:
            target_idx = self._view.default_index(self.visible_rows, norm)
            if target_idx not in indices:
                target_idx = indices[0]
        self.selected_idx = target_idx
        self._pane_last_key[norm] = self.visible_rows[target_idx].entry.key
        self._clear_hover(reset_cell=False)
        self._draw()

    def _apply_snapshot(
        self, snap: StatusSnapshot, *, shown: bool = False, view: str | None = None
    ) -> None:
        if self._closing:
            return
        self._has_snapshot = True
        self.snapshot = snap
        pane_changed = False
        if view is not None:
            target = normalize_hub_view(view)
            pane_changed = target != self._focused_pane
            self._focused_pane = target
        if shown or pane_changed:
            self._hiding = False
            self._anim_frame = 0
            self._tree_scroll = 0
            self._agent_scroll = 0
            self._reset_transient(clear_filter=True)
            self._view.reset_view_state()
            if not self._action_in_flight:
                self.status_note = ""
            self.visible_rows = self._view.build_rows(self.snapshot, self.filter_text)
            self.selected_idx = self._view.default_index(
                self.visible_rows, self._focused_pane
            )
            self._sync_focused_pane()
        else:
            self._rebuild_visible()
        if not self._hiding:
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

    def _rebuild_visible(self, *, snap_filter: bool = False) -> None:
        prev_key = (
            self.visible_rows[self.selected_idx].entry.key
            if 0 <= self.selected_idx < len(self.visible_rows)
            else None
        )
        rows = self._view.build_rows(self.snapshot, self.filter_text)
        self.visible_rows = rows

        found = False
        if prev_key is not None:
            for idx, r in enumerate(rows):
                if r.entry.key == prev_key:
                    self.selected_idx = idx
                    found = True
                    break

        if snap_filter and rows:
            if not found or rows[self.selected_idx].match_score < 2:
                self.selected_idx = max(
                    range(len(rows)), key=lambda i: rows[i].match_score
                )
                self._tree_scroll = 0
                self._agent_scroll = 0
        elif not found:
            self.selected_idx = (
                self._view.default_index(rows, self._focused_pane) if rows else 0
            )
        self._sync_focused_pane()

    def _jump_digit(self, digit: int) -> None:
        for idx, row in enumerate(self.visible_rows):
            if row.pane == self._focused_pane and row.digit == digit:
                if idx == self.selected_idx:
                    self._view.on_activate(row, self)
                else:
                    self.selected_idx = idx
                    self.status_note = ""
                    self._clear_hover(reset_cell=False)
                    self._sync_focused_pane()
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

    def on_mouse_move(self, mouse_event: Any) -> None:
        if (
            self._closing
            or self._hiding
            or not self._has_snapshot
            or self.mode != Mode.NORMAL
        ):
            return
        cx, cy = int(mouse_event.cell_x), int(mouse_event.cell_y)
        cell = (cx, cy)
        if cell == self._last_hover_cell:
            return
        self._last_hover_cell = cell

        line_idx = cy - 1
        if 1 <= cx <= self._last_left_w and 0 <= line_idx < len(self._rendered_lines):
            body_line = self._rendered_lines[line_idx]
            row_changed = False
            if (
                body_line.row_idx is not None
                and 0 <= body_line.row_idx < len(self.visible_rows)
                and body_line.row_idx != self.selected_idx
            ):
                self.selected_idx = body_line.row_idx
                if not self._action_in_flight:
                    self.status_note = ""
                self._sync_focused_pane()
                row_changed = True
            hover_changed = bool(self._hover_btn or self._hover_detail_key)
            self._hover_btn = ""
            self._hover_detail_key = ""
            if row_changed or hover_changed:
                self._draw()
            return

        new_btn = ""
        new_detail = ""
        if self._last_has_details and cx >= 2 + self._last_left_w:
            details_x = cx - (2 + self._last_left_w)
            if cy == self._action_y:
                for start_x, end_x, key in self._action_hits:
                    if start_x <= details_x <= end_x:
                        new_btn = key
                        break
            elif (hit := self._hit_detail(details_x, cy - 1)) is not None:
                new_detail = hit.entry.key

        if new_btn != self._hover_btn or new_detail != self._hover_detail_key:
            self._hover_btn = new_btn
            self._hover_detail_key = new_detail
            self._draw()

    def on_click(self, mouse_event: Any) -> None:
        if (
            self._closing
            or self._hiding
            or not self._has_snapshot
            or self.mode == Mode.PROMPT
        ):
            return
        cx, cy = int(mouse_event.cell_x), int(mouse_event.cell_y)
        if mouse_event.buttons == MouseButton.RIGHT:
            if self.mode != Mode.NORMAL:
                return
            if self._last_has_details and cx >= 2 + self._last_left_w:
                hit = self._hit_detail(cx - (2 + self._last_left_w), cy - 1)
                if hit is not None and hit.entry.hc_id:
                    self._view.open_peek(hit.entry, self)
                return
            line_idx = cy - 1
            if 1 <= cx <= self._last_left_w and 0 <= line_idx < len(
                self._rendered_lines
            ):
                body_line = self._rendered_lines[line_idx]
                if body_line.row_idx is not None and 0 <= body_line.row_idx < len(
                    self.visible_rows
                ):
                    row = self.visible_rows[body_line.row_idx]
                    if row.entry.hc_id:
                        self._view.open_peek(row.entry, self)
            return

        if mouse_event.buttons != MouseButton.LEFT:
            return
        if self.mode == Mode.CONFIRM_RM:
            self.cancel_mode()
            return

        if cy == 0:
            if 5 <= cx <= 6:
                self._focus_pane(HUB_VIEW_TREE)
            elif 7 <= cx <= 9:
                self._focus_pane(HUB_VIEW_INBOX)
            return

        if self._last_has_details and cx >= 2 + self._last_left_w:
            details_x = cx - (2 + self._last_left_w)
            if cy == self._action_y:
                for start_x, end_x, key in self._action_hits:
                    if start_x <= details_x <= end_x:
                        if key == "↵":
                            if (cur := self._current_row()) is not None:
                                self._view.on_activate(cur, self)
                        else:
                            self._dispatch_normal_key(key)
                        return
                return
            if (hit := self._hit_detail(details_x, cy - 1)) is not None:
                self._activate_detail_entry(hit.entry)
                return
            return

        line_idx = cy - 1
        if (
            not (0 <= line_idx < len(self._rendered_lines))
            or cx <= 0
            or cx > self._last_left_w
        ):
            return
        body_line = self._rendered_lines[line_idx]
        if body_line.row_idx is None:
            if body_line.section_click:
                self._focus_pane(body_line.section_click)
            return
        row_idx = body_line.row_idx
        if not (0 <= row_idx < len(self.visible_rows)):
            return
        row = self.visible_rows[row_idx]
        left_col = cx - 1
        if (
            row.chevron_cols is not None
            and row.chevron_cols[0] <= left_col <= row.chevron_cols[1]
            and self._view.on_chevron_click(row, self)
        ):
            return
        if row_idx == self.selected_idx:
            self._view.on_activate(row, self)
        else:
            self.selected_idx = row_idx
            self.status_note = ""
            self._clear_hover(reset_cell=False)
            self._sync_focused_pane()
            self._draw()

    def move(self, delta: int) -> None:
        if not self.visible_rows:
            return
        if delta <= -10_000 or delta >= 10_000:
            indices = self._view.pane_indices(self.visible_rows, self._focused_pane)
            target = (
                (indices[0] if delta < 0 else indices[-1])
                if indices
                else (0 if delta < 0 else len(self.visible_rows) - 1)
            )
            self.selected_idx = target
        else:
            self.selected_idx = max(
                0, min(len(self.visible_rows) - 1, self.selected_idx + delta)
            )
        self.status_note = ""
        self._clear_hover(reset_cell=False)
        self._sync_focused_pane()
        self._draw()

    def _on_escape_normal(self) -> None:
        if self.filter_text:
            self.cancel_mode(clear_filter=True)
        elif self.status_note:
            self.note("")
        else:
            self.run_action({"action": "back"})

    def _dispatch_normal_key(self, key: str) -> None:
        if key == "tab":
            target = (
                HUB_VIEW_TREE
                if self._focused_pane == HUB_VIEW_INBOX
                else HUB_VIEW_INBOX
            )
            self._focus_pane(target)
            return
        if key in _MOVE_DELTAS:
            self.move(_MOVE_DELTAS[key])
            return
        if key == "/":
            self.mode = Mode.FILTER
            self.status_note = ""
            self._draw()
            return
        if len(key) == 1 and "1" <= key <= "9":
            self._jump_digit(int(key))
            return
        self._view.on_key(key, self._current_row(), self.snapshot, self)

    def on_text(
        self, text: str, in_bracketed_paste: bool = False, in_repeat: bool = False
    ) -> None:
        del in_bracketed_paste, in_repeat
        if self._closing or self._hiding or not text:
            return
        if self.mode == Mode.NORMAL and text == "\t":
            self._dispatch_normal_key("tab")
            return
        printable = "".join(ch for ch in text if ch.isprintable())
        if not printable:
            return
        if self.mode == Mode.FILTER:
            self._filter_edit.add_text(printable)
            self._rebuild_visible(snap_filter=True)
            self._draw()
        elif self.mode == Mode.PROMPT and self._prompt is not None:
            self._prompt_edit.add_text(printable)
            self._prompt.text = str(self._prompt_edit.current_input)
            self._prompt.error = ""
            self._draw()
        elif self.mode == Mode.CONFIRM_RM:
            self._handle_confirm_char(printable[0])
        elif printable.startswith("/") and len(printable) > 1:
            self.mode = Mode.FILTER
            self.status_note = ""
            self._filter_edit.add_text(printable[1:])
            self._rebuild_visible(snap_filter=True)
            self._draw()
        elif len(printable) == 1:
            ch = printable
            if ch == "q":
                self.run_action({"action": "back"})
            elif ch == "o":
                if (row := self._current_row()) is not None:
                    self._view.on_activate(row, self)
            elif ch == " ":
                self._dispatch_normal_key("space")
            elif ch == "h":
                self._dispatch_normal_key("left")
            elif ch == "l":
                self._dispatch_normal_key("right")
            else:
                self._dispatch_normal_key(ch)

    def _handle_confirm_char(self, ch: str) -> None:
        if ch.lower() == "y" and self.pending_rm is not None:
            entry = self.pending_rm
            self._reset_transient()
            if (spec := delete_action_for_entry(entry)) is not None:
                action, ok_note, busy_note = spec
                self.run_action(action, ok_note=ok_note, busy_note=busy_note)
            else:
                self._draw()
            return
        self._reset_transient()
        self.note("cancelled")

    def _on_key_confirm_rm(self, ev: Any) -> None:
        if ev.type != 1:
            return
        if ev.matches("y") or (ev.text and ev.text.lower() == "y"):
            self._handle_confirm_char("y")
        elif _matches_any(ev, "esc", "ctrl+c", "n") or ev.text:
            self._handle_confirm_char("n")

    def _on_key_filter(self, ev: Any, *, in_bracketed_paste: bool = False) -> None:
        if ev.type not in (1, 2):
            return
        if _matches_any(ev, "esc", "ctrl+c"):
            self.cancel_mode(clear_filter=True)
        elif _matches_any(ev, "enter", "kp_enter"):
            self.mode = Mode.NORMAL
            if (row := self._current_row()) is not None:
                self._view.on_activate(row, self)
            else:
                self._draw()
        elif _matches_any(ev, "down", "ctrl+n"):
            self.move(1)
        elif _matches_any(ev, "up", "ctrl+p"):
            self.move(-1)
        elif edit_line_key(self._filter_edit, ev):
            self._rebuild_visible(snap_filter=True)
            self._draw()
        elif ev.text and not (ev.ctrl or ev.super):
            self.on_text(ev.text, in_bracketed_paste=in_bracketed_paste)

    def _on_key_prompt(self, ev: Any, *, in_bracketed_paste: bool = False) -> None:
        if ev.type not in (1, 2) or self._prompt is None:
            return
        if _matches_any(ev, "esc", "ctrl+c"):
            self.cancel_mode()
        elif _matches_any(ev, "enter", "kp_enter"):
            self._prompt.text = str(self._prompt_edit.current_input)
            self._view.submit_prompt(self._prompt, self.snapshot, self)
        elif edit_line_key(self._prompt_edit, ev):
            self._prompt.text = str(self._prompt_edit.current_input)
            self._prompt.error = ""
            self._draw()
        elif ev.text and not (ev.ctrl or ev.super):
            self.on_text(ev.text, in_bracketed_paste=in_bracketed_paste)

    def on_key(self, key_event: Any) -> None:
        self.on_key_event(key_event)

    def on_key_event(self, key_event: Any, in_bracketed_paste: bool = False) -> None:
        if self._closing or self._hiding:
            return
        ev = key_event
        if self.mode == Mode.CONFIRM_RM:
            self._on_key_confirm_rm(ev)
            return
        if self.mode == Mode.FILTER:
            self._on_key_filter(ev, in_bracketed_paste=in_bracketed_paste)
            return
        if self.mode == Mode.PROMPT:
            self._on_key_prompt(ev, in_bracketed_paste=in_bracketed_paste)
            return
        if ev.type not in (1, 2):
            return
        for specs, delta in _MOVE_SPECS:
            if _matches_any(ev, *specs):
                self.move(delta)
                return
        for specs, nav in _NAV_SPECS:
            if _matches_any(ev, *specs):
                self._dispatch_normal_key(nav)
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
        in_tree = self._focused_pane == HUB_VIEW_TREE
        bolt_col = (
            YELLOW if (urgent and pulse_bright(self._anim_frame)) or urgent else CYAN
        )
        left = [
            Seg(" "),
            Seg(f"{ICON_BOLT} ", bolt_col, bold=urgent > 0),
            Seg(f"{ICON_TREE} ", TEXT if in_tree else SURFACE2, bold=in_tree),
            Seg(f"{ICON_INBOX} ", TEXT if not in_tree else SURFACE2, bold=not in_tree),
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
            in_agents = self._focused_pane == HUB_VIEW_INBOX
            pane_idxs = self._view.pane_indices(self.visible_rows, self._focused_pane)
            max_d = max((self.visible_rows[i].digit or 0 for i in pane_idxs), default=0)
            other_ic = ICON_TREE if in_agents else ICON_INBOX
            left = [Seg(" ")]
            if in_agents:
                left.extend([Seg("p", SUB1, bold=True), Seg(f" {ICON_TERM}  ", OV0)])
            else:
                left.extend([Seg("a", SUB1, bold=True), Seg(f" {ICON_PLUS}  ", OV0)])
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
            if pane_idxs:
                pos = (
                    pane_idxs.index(self.selected_idx) + 1
                    if self.selected_idx in pane_idxs
                    else 1
                )
                right = [Seg(f" {pos}/{len(pane_idxs)} ", OV1)]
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
            prefix = f" {pr.error} | {pr.label}: " if pr.error else f" {pr.label}: "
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
            self._action_hits = []
            self._detail_hits = []
            self._action_y = -1
            self._last_has_details = False
            blank = fit_segs([], inner)
            self._write_frame(
                top=self._top_border(cols),
                body=[
                    fit_segs([Seg(f" {spinner(frame)}", CYAN)], inner),
                    *([blank] * max(0, max_body - 1)),
                ],
                tray=[],
                tray_cursor_x=None,
                bottom=self._bottom_border(cols),
                cols=cols,
                rows=rows,
            )
            return

        show_details = cols >= _DETAILS_MIN_COLS
        left_w = max(28, min(58, (inner * 42) // 100)) if show_details else inner
        details_w = max(0, inner - left_w - 1) if show_details else 0

        page, self._tree_scroll, self._agent_scroll = self._view.render_split_body(
            self.visible_rows,
            left_w,
            max_body,
            selected_idx=self.selected_idx,
            focused_pane=self._focused_pane,
            tree_scroll=self._tree_scroll,
            agent_scroll=self._agent_scroll,
            filtering=bool(self.filter_text),
            frame=frame,
        )
        self._rendered_lines = page
        self._last_left_w = left_w
        self._last_has_details = show_details and details_w > 0

        cur_row = self._current_row()
        cur_entry = cur_row.entry if cur_row is not None else None
        blank_left = fit_segs([], left_w)
        if show_details and details_w > 0:
            detail_lines, action_hits, detail_hits = render_details(
                cur_entry,
                self.snapshot,
                details_w,
                max_body,
                frame=frame,
                hovered_btn=self._hover_btn,
                hovered_detail=self._hover_detail_key,
            )
            self._action_hits = action_hits
            self._detail_hits = detail_hits
            self._action_y = 1 + max_body - 1 if action_hits else -1
            sep = style("│", fg=DIVIDER)
            combined = [
                f"{page[i].text if i < len(page) else blank_left}{sep}{detail_lines[i]}"
                for i in range(max_body)
            ]
        else:
            self._action_hits = []
            self._detail_hits = []
            self._action_y = -1
            combined = [
                page[i].text if i < len(page) else blank_left for i in range(max_body)
            ]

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
