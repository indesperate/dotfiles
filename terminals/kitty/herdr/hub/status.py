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
    StatusEntry,
    StatusSnapshot,
    decode_hub_snapshot,
    encode_hub_osc,
    encode_kitty_cmd,
    normalize_hub_view,
    random_session_name,
    split_session_display,
    validate_session_name,
)
from .render import (
    ConfirmState,
    HitMap,
    LeftRow,
    Mode,
    PromptState,
    ViewState,
    actions_for,
    build_left_rows,
    has_animated_entries,
    render_frame,
    render_loading_frame,
)
from .theme import POINTER_POP, POINTER_PUSH_HAND, make_line_edit
from .tiles import Tile, spatial_move

if TYPE_CHECKING:
    from collections.abc import Sequence

    class Handler:
        screen_size: Any
        cmd: Any
        asyncio_loop: asyncio.AbstractEventLoop

        def write(self, data: bytes | str) -> None: ...
        def on_resize(self, new_size: Any) -> None: ...
        def on_mouse_event(self, mouse_event: Any) -> None: ...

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
_SHIFT_ASCII = {"\\": "|", ";": ":", "-": "_"}


def _is_key_release(ev: Any) -> bool:
    ev_type = getattr(ev, "type", 1)
    return getattr(ev_type, "name", None) == "RELEASE" or ev_type == 4


def _event_char(ev: Any) -> str:
    if ev.ctrl or ev.alt or ev.super:
        return ""
    text = str(getattr(ev, "text", "") or "")
    if len(text) == 1 and ord(text) >= 0x20 and text != "\x7f":
        return text
    key = str(getattr(ev, "key", "") or "")
    if not text and len(key) == 1 and ord(key) >= 0x20:
        if ev.shift:
            shifted = str(getattr(ev, "shifted_key", "") or "")
            if len(shifted) == 1:
                return shifted
            return _SHIFT_ASCII.get(key, key.upper() if key.isalpha() else key)
        return key
    return ""


def _delete_word_backward(edit: Any) -> bool:
    before, after = edit.split_at_cursor()
    if not before:
        return False
    idx = len(before)
    while idx > 0 and before[idx - 1].isspace():
        idx -= 1
    while idx > 0 and not before[idx - 1].isspace():
        idx -= 1
    edit.clear()
    edit.add_text(before[:idx] + after)
    edit.cursor_pos = idx
    return True


class _StatusHandler(Handler):
    mouse_tracking = MouseTracking.full

    def __init__(self, *, view: str = HUB_VIEW_INBOX) -> None:
        self._focused_pane = normalize_hub_view(view)
        self._pane_last_key: dict[str, str] = {}
        self.snapshot = StatusSnapshot(entries=[], session_panes={})
        self.rows: list[LeftRow] = []
        self.selected_key = ""
        self.detail_focus = False
        self.detail_sel_idx = 0
        self.nav_x = 0.0
        self._tree_scroll = self._agent_scroll = 0
        self._hover_left = self._hover_detail = self._hover_btn = ""
        self._last_hover_cell: tuple[int, int] | None = None
        self._hit_map = HitMap()
        self._pending_tile_key = ""

        self.mode = Mode.NORMAL
        self.prompt: PromptState | None = None
        self.confirm: ConfirmState | None = None
        self._prompt_edit = make_line_edit()

        self.status_note = ""
        self._anim_frame = 0
        self._anim_task: asyncio.Task[None] | None = None
        self._has_snapshot = self._closing = self._hiding = False
        self._next_req_id = 0
        self._pending_action: tuple[int, str] | None = None

    @property
    def view(self) -> str:
        return self._focused_pane

    def _current_row(self) -> LeftRow | None:
        return next((r for r in self.rows if r.key == self.selected_key), None)

    def _current_tile(self) -> Tile | None:
        tiles = self._hit_map.tiles
        return (
            tiles[self.detail_sel_idx]
            if self.detail_focus and 0 <= self.detail_sel_idx < len(tiles)
            else None
        )

    def _sync_focused_pane(self) -> None:
        if (row := self._current_row()) is None:
            return
        self._pane_last_key[row.pane] = row.key
        if row.pane != self._focused_pane:
            self._focused_pane = row.pane
            self._emit_action({"action": "set_view", "view": self._focused_pane})

    def _clear_hover(self, *, reset_cell: bool = True) -> None:
        self._hover_left = self._hover_detail = self._hover_btn = ""
        if reset_cell:
            self._last_hover_cell = None

    def _select_row(self, row: LeftRow) -> None:
        changed = self.selected_key != row.key or self.detail_focus
        self.selected_key, self.detail_focus, self.detail_sel_idx, self.nav_x = (
            row.key,
            False,
            0,
            0.0,
        )
        self._hover_detail = self._hover_btn = self.status_note = ""
        self._sync_focused_pane()
        if changed:
            self._draw()

    def _select_tile(self, idx: int, *, update_nav_x: bool = True) -> None:
        tiles = self._hit_map.tiles
        if not (0 <= idx < len(tiles)):
            return
        self.detail_focus, self.detail_sel_idx = True, idx
        if update_nav_x:
            self.nav_x = (tiles[idx].x0 + tiles[idx].x1) / 2.0
        self._hover_btn = self.status_note = ""
        self._draw()

    def _focus_section(self, target_pane: str) -> None:
        norm = normalize_hub_view(target_pane)
        pane_rows = [r for r in self.rows if r.pane == norm]
        if not pane_rows:
            if self.detail_focus:
                self.detail_focus = False
                self._draw()
            return
        saved = self._pane_last_key.get(norm, "")
        self._select_row(next((r for r in pane_rows if r.key == saved), pane_rows[0]))

    def _default_row(self, pane: str) -> LeftRow | None:
        return next(
            (r for r in self.rows if r.pane == pane),
            self.rows[0] if self.rows else None,
        )

    def _rebuild_rows(self, *, shown: bool, pane_changed: bool) -> None:
        prev_key = self.selected_key
        prev_tile = (
            self._hit_map.tiles[self.detail_sel_idx].key
            if self._current_tile() is not None
            else ""
        )
        self.rows = build_left_rows(self.snapshot)
        if not self.rows:
            self.selected_key, self.detail_focus, self.detail_sel_idx = "", False, 0
            return
        if shown or pane_changed:
            self.detail_focus, self.detail_sel_idx, self.nav_x = False, 0, 0.0
            keep = (
                next(
                    (
                        r
                        for r in self.rows
                        if r.key == prev_key and r.pane == self._focused_pane
                    ),
                    None,
                )
                if not pane_changed and prev_key
                else None
            )
            chosen = keep or self._default_row(self._focused_pane)
            self.selected_key = chosen.key if chosen is not None else ""
            self._sync_focused_pane()
            return
        if not any(r.key == prev_key for r in self.rows):
            chosen = self._default_row(self._focused_pane)
            self.selected_key = chosen.key if chosen is not None else ""
            self.detail_focus, self.detail_sel_idx = False, 0
        self._sync_focused_pane()
        if self.detail_focus and prev_tile:
            self._pending_tile_key = prev_tile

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

    def run_action(self, payload: dict[str, Any], *, ok_note: str = "") -> None:
        act = str(payload.get("action") or "")
        if act in ("back", "focus", "open", "attach") or (
            act == "new_pane" and bool(payload.get("hide_hub", True))
        ):
            self._hide_float_locally()
            if act == "focus" and payload.get("window_id") is not None:
                self._emit_kitty_cmd(
                    "focus-window", {"match": f"id:{int(payload['window_id'])}"}
                )
                return
            self._emit_action(payload)
            return
        self._next_req_id += 1
        self._pending_action = (self._next_req_id, ok_note)
        self._emit_action({**payload, "id": self._next_req_id})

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
        if self.mode != Mode.NORMAL:
            self._cancel_mode()
        else:
            self.run_action({"action": "back"})

    def on_eot(self) -> None:
        if self.mode == Mode.PROMPT and self.prompt is not None:
            self._prompt_edit.delete()
            self.prompt.text = str(self._prompt_edit.current_input)
            self.prompt.error = ""
            self._draw()
        else:
            self.run_action({"action": "back"})

    def on_resize(self, new_size: Any) -> None:
        super().on_resize(new_size)
        self._draw()

    def on_kitty_cmd_response(self, response: dict[str, Any]) -> None:
        kind = response.get("herdr")
        if kind == "snapshot":
            snap, shown, view = decode_hub_snapshot(response)
            self._apply_snapshot(snap, shown=shown, view=view)
        elif kind == "reply":
            err = str(response["error"]) if response.get("error") else None
            if (
                self._pending_action is not None
                and response.get("id") == self._pending_action[0]
            ):
                _, ok_note = self._pending_action
                self._pending_action = None
                if not self._closing:
                    self.status_note = err or ok_note
                    if not self._hiding:
                        self._draw()
            elif err and not self._closing:
                self.status_note = err
                if not self._hiding:
                    self._draw()
        elif kind == "hidden":
            self._hiding = True
            self._clear_hover()
            self._stop_anim()

    def _apply_snapshot(
        self, snap: StatusSnapshot, *, shown: bool = False, view: str | None = None
    ) -> None:
        if self._closing:
            return
        self._has_snapshot, self.snapshot = True, snap
        pane_changed = False
        if view is not None:
            target = normalize_hub_view(view)
            pane_changed = target != self._focused_pane
            self._focused_pane = target
        if shown or pane_changed:
            self._hiding = False
            self._anim_frame = self._tree_scroll = self._agent_scroll = 0
            self.mode, self.prompt, self.confirm, self.status_note = (
                Mode.NORMAL,
                None,
                None,
                "",
            )
            self._clear_hover()
        self._rebuild_rows(shown=shown, pane_changed=pane_changed)
        if not self._hiding:
            self._draw()

    # --- Animation ---

    def _needs_animation(self) -> bool:
        if self._closing or self._hiding:
            return False
        if not self._has_snapshot:
            return True
        return self.mode == Mode.NORMAL and has_animated_entries(self.snapshot)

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
        if (loop := getattr(self, "asyncio_loop", None)) is None:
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

    # --- Prompt & Confirm ---

    def _cancel_mode(self) -> None:
        self.mode, self.prompt, self.confirm, self._hover_btn = (
            Mode.NORMAL,
            None,
            None,
            "",
        )
        self._draw()

    def _open_prompt(self, prompt: PromptState) -> None:
        self.mode, self.prompt, self.confirm = Mode.PROMPT, prompt, None
        self.detail_focus, self.status_note = False, ""
        self._prompt_edit.clear()
        if prompt.text:
            self._prompt_edit.add_text(prompt.text)
        self._clear_hover()
        self._draw()

    def _session_exists(self, full: str) -> bool:
        return any(
            e.section == "session" and e.session == full for e in self.snapshot.entries
        )

    def _unique_random_name(self, machine: str | None) -> str:
        for _ in range(32):
            cand = random_session_name()
            full = f"{machine}:{cand}" if machine else cand
            if not self._session_exists(full):
                return cand
        return random_session_name()

    def _machine_state(self, machine: str | None) -> str | None:
        if machine is None:
            return "connected"
        return next(
            (st for name, st in self.snapshot.machines if name == machine),
            None,
        )

    def _set_prompt_machine(self, machine: str | None) -> None:
        if (pr := self.prompt) is None or pr.kind != "new":
            return
        state = self._machine_state(machine)
        if machine is not None and state is not None and state != "connected":
            pr.error = f"{machine} is offline"
            self._draw()
            return
        pr.machine = machine
        pr.error = ""
        self._draw()

    def _cycle_prompt_machine(self, delta: int = 1) -> None:
        if (pr := self.prompt) is None or pr.kind != "new":
            return
        connected: list[str | None] = [
            None,
            *(name for name, st in self.snapshot.machines if st == "connected"),
        ]
        if len(connected) <= 1:
            return
        idx = connected.index(pr.machine) if pr.machine in connected else 0
        self._set_prompt_machine(connected[(idx + delta) % len(connected)])

    def _submit_prompt(self) -> None:
        if (pr := self.prompt) is None:
            return
        raw = str(self._prompt_edit.current_input).strip()
        pr.text = str(self._prompt_edit.current_input)
        if pr.kind == "new":
            machine = pr.machine
            if not raw:
                short = self._unique_random_name(machine)
            elif ":" in raw:
                m_part, _, s_part = raw.partition(":")
                machine = m_part.strip() or None
                short = s_part.strip() or self._unique_random_name(machine)
            else:
                short = raw
            if (
                machine is not None
                and (m_state := self._machine_state(machine)) is not None
                and m_state != "connected"
            ):
                pr.error = f"{machine} is offline"
                self._draw()
                return
            try:
                short = validate_session_name(short)
            except ValueError:
                pr.error = "Invalid session name"
                self._draw()
                return
            full = f"{machine}:{short}" if machine else short
            if self._session_exists(full):
                pr.error = f"{full} already exists"
                self._draw()
                return
            self.mode, self.prompt = Mode.NORMAL, None
            self.run_action({"action": "open", "session": full})
            return

        try:
            short = validate_session_name(raw)
        except ValueError:
            pr.error = "Invalid session name"
            self._draw()
            return
        full = f"{pr.machine}:{short}" if pr.machine else short
        if full == pr.session_key:
            self._cancel_mode()
            return
        if self._session_exists(full):
            pr.error = f"{full} already exists"
            self._draw()
            return
        old = pr.session_key
        self.mode, self.prompt, self.selected_key = Mode.NORMAL, None, f"session:{full}"
        self.run_action(
            {"action": "rename", "session": old, "new_name": short},
            ok_note=f"renamed to {full}",
        )
        self._draw()

    def _confirm_delete(self, yes: bool) -> None:
        cf = self.confirm
        self.mode, self.confirm, self._hover_btn = Mode.NORMAL, None, ""
        if yes and cf is not None:
            self.run_action(cf.payload, ok_note=cf.ok_note)
        self._draw()

    # --- Actions ---

    def _peek_entry(self, e: StatusEntry, *, session: str = "") -> None:
        if not e.hc_id:
            return
        sess = session or e.session
        label = e.title if e.section == "task" else (e.app or e.title or e.hc_id)
        self.run_action(
            {
                "action": "peek_float",
                "hc_id": e.hc_id,
                "is_task": e.section == "task" or e.kind == "task",
                "state": e.state,
                "cwd": e.cwd,
                "title": f"{sess} · {label}" if sess else label,
            }
        )

    def _activate_pane(self, e: StatusEntry, *, session: str = "") -> None:
        if e.window_id is not None:
            self.run_action({"action": "focus", "window_id": e.window_id})
        elif e.hc_id:
            self.run_action(
                {
                    "action": "attach",
                    "hc_id": e.hc_id,
                    "session": session or e.session,
                    "is_task": e.section == "task" or e.kind == "task",
                    "cwd": e.cwd,
                    "title": e.title or e.app,
                }
            )

    def _open_confirm(self, cf: ConfirmState) -> None:
        self.mode, self.confirm = Mode.CONFIRM_RM, cf
        self._clear_hover()
        self._draw()

    def _trigger_action(self, key: str) -> None:
        row = self._current_row()
        if key != "↵" and not any(
            a.key == key
            for a in actions_for(
                row, detail_focus=self.detail_focus, snapshot=self.snapshot
            )
        ):
            return
        if key == "a":
            machine = (
                split_session_display(row.entry.session)[0]
                if (row and row.kind == "session")
                else None
            )
            if (
                machine is not None
                and (m_state := self._machine_state(machine)) is not None
                and m_state != "connected"
            ):
                machine = None
            self._open_prompt(PromptState("new", machine))
            return
        if row is None:
            return
        tile = self._current_tile()

        if key == "↵":
            if tile is not None:
                self._activate_pane(tile.entry, session=tile.session)
            elif row.kind == "session":
                self.run_action({"action": "open", "session": row.entry.session})
            else:
                self._activate_pane(row.entry)
        elif key == "p":
            if tile is not None:
                self._peek_entry(tile.entry, session=tile.session)
            elif row.pane == HUB_VIEW_INBOX:
                self._peek_entry(row.entry)
        elif key in ("t", "|", "-") and tile is not None:
            payload: dict[str, Any] = {
                "action": "new_pane",
                "session": tile.session,
                "location": {"t": "tab", "|": "vsplit", "-": "hsplit"}[key],
            }
            if tile.entry.window_id is not None:
                payload["window_id"] = tile.entry.window_id
            if tile.entry.cwd:
                payload["cwd"] = tile.entry.cwd
            self.run_action(payload)
        elif key == "r":
            if row.kind == "session":
                m, short = split_session_display(row.entry.session)
                self._open_prompt(PromptState("rename", m, row.entry.session, short))
            elif row.kind == "task" and row.entry.state != "running":
                e = row.entry
                self.run_action(
                    {
                        "action": "rerun_task",
                        "hc_id": e.hc_id,
                        "line": e.title,
                        "session": e.session,
                        "cwd": e.cwd,
                    },
                    ok_note=f"reran {e.title}",
                )
        elif key == "x":
            if tile is not None:
                name = tile.entry.title or tile.entry.hc_id
                self._open_confirm(
                    ConfirmState(
                        "pane",
                        "close pane",
                        name,
                        {"action": "rm_terminal", "hc_id": tile.entry.hc_id},
                        f"closed {name}",
                    )
                )
            elif row.kind == "task" and row.entry.state != "running":
                self.run_action(
                    {"action": "rm_terminal", "hc_id": row.entry.hc_id},
                    ok_note=f"removed {row.entry.title}",
                )
            elif row.kind == "session":
                s = row.entry.session
                self._open_confirm(
                    ConfirmState(
                        "session",
                        "delete",
                        s,
                        {"action": "rm", "session": s},
                        f"deleted {s}",
                    )
                )
            else:
                name = row.entry.app or row.entry.title or row.entry.hc_id
                self._open_confirm(
                    ConfirmState(
                        "program",
                        "delete",
                        name,
                        {"action": "rm_terminal", "hc_id": row.entry.hc_id},
                        f"killed {name}",
                    )
                )
        elif key == "X" and tile is not None:
            hc_ids = list(tile.tab_panes) or (
                [tile.entry.hc_id] if tile.entry.hc_id else []
            )
            if hc_ids:
                self._open_confirm(
                    ConfirmState(
                        "tab",
                        "close tab",
                        tile.tab_title,
                        {"action": "rm_terminals", "hc_ids": hc_ids},
                        f"closed tab {tile.tab_title}",
                    )
                )

    # --- Keyboard & Mouse input ---

    def _on_prompt_key(self, ev: Any) -> None:
        if ev.matches("escape") or ev.matches("ctrl+c"):
            self._cancel_mode()
            return
        if ev.matches("enter"):
            self._submit_prompt()
            return
        if self.prompt is not None and self.prompt.kind == "new":
            if ev.matches("shift+tab"):
                self._cycle_prompt_machine(-1)
                return
            if ev.matches("tab"):
                self._cycle_prompt_machine(1)
                return
        changed = False
        if ev.matches("ctrl+u"):
            self._prompt_edit.clear()
            changed = True
        elif ev.matches("ctrl+w"):
            changed = _delete_word_backward(self._prompt_edit)
        elif self._prompt_edit.on_key(ev):
            changed = True
        elif (raw := str(getattr(ev, "text", "") or "")) and not (
            ev.ctrl or ev.alt or ev.super
        ):
            if clean := "".join(c for c in raw if ord(c) >= 0x20 and c != "\x7f"):
                self._prompt_edit.add_text(clean)
                changed = True
        elif ch := _event_char(ev):
            self._prompt_edit.add_text(ch)
            changed = True
        if changed and self.prompt is not None:
            self.prompt.text = str(self._prompt_edit.current_input)
            self.prompt.error = ""
            self._draw()

    def _move_left(self, delta: int) -> None:
        if not self.rows:
            return
        idx = next(
            (i for i, r in enumerate(self.rows) if r.key == self.selected_key), 0
        )
        nxt = max(0, min(len(self.rows) - 1, idx + delta))
        if nxt != idx:
            self._select_row(self.rows[nxt])

    def _handle_char(self, ch: str) -> None:
        if not ch:
            return
        if self.mode == Mode.CONFIRM_RM:
            self._confirm_delete(ch.lower() == "y")
            return
        if ch == "q":
            self.run_action({"action": "back"})
            return
        if not self._has_snapshot:
            return

        if self.detail_focus:
            tiles = self._hit_map.tiles
            if ch == "l":
                if (
                    nxt := spatial_move(tiles, self.detail_sel_idx, "right", self.nav_x)
                ) != -1:
                    self._select_tile(nxt, update_nav_x=True)
            elif ch == "h":
                if (
                    nxt := spatial_move(tiles, self.detail_sel_idx, "left", self.nav_x)
                ) != -1:
                    self._select_tile(nxt, update_nav_x=True)
                else:
                    self.detail_focus, self._hover_btn = False, ""
                    self._draw()
            elif ch == "j":
                if (
                    nxt := spatial_move(tiles, self.detail_sel_idx, "down", self.nav_x)
                ) != -1:
                    self._select_tile(nxt, update_nav_x=False)
            elif ch == "k":
                if (
                    nxt := spatial_move(tiles, self.detail_sel_idx, "up", self.nav_x)
                ) != -1:
                    self._select_tile(nxt, update_nav_x=False)
            elif ch in "123456789":
                if (ti := int(ch) - 1) < len(tiles):
                    if self.detail_sel_idx == ti:
                        self._trigger_action("↵")
                    else:
                        self._select_tile(ti)
            elif ch == "\\":
                self._trigger_action("|")
            elif ch in ("p", "t", "|", "-", "x", "X"):
                self._trigger_action(ch)
            return

        if ch == "l":
            if tiles := self._hit_map.tiles:
                cur = self._current_row()
                own = next(
                    (
                        i
                        for i, t in enumerate(tiles)
                        if cur and cur.entry.hc_id and t.entry.hc_id == cur.entry.hc_id
                    ),
                    -1,
                )
                self._select_tile(max(own, 0))
        elif ch == "j":
            self._move_left(1)
        elif ch == "k":
            self._move_left(-1)
        elif ch in "123456789":
            if (
                m := next(
                    (
                        r
                        for r in self.rows
                        if r.pane == self._focused_pane and r.digit == int(ch)
                    ),
                    None,
                )
            ) is not None:
                if m.key == self.selected_key:
                    self._trigger_action("↵")
                else:
                    self._select_row(m)
        elif ch in ("a", "p", "r", "x"):
            self._trigger_action(ch)

    def on_key(self, ev: Any) -> None:
        self.on_key_event(ev)

    def on_text(self, text: str, in_bracketed_paste: bool = False) -> None:
        if self._closing or self._hiding or not text:
            return
        if self.mode == Mode.PROMPT:
            if not in_bracketed_paste and "\x1b" in text:
                self._cancel_mode()
                return
            if (
                not in_bracketed_paste
                and "\t" in text
                and self.prompt is not None
                and self.prompt.kind == "new"
            ):
                for _ in range(text.count("\t")):
                    self._cycle_prompt_machine(1)
                text = text.replace("\t", "")
                if not text:
                    return
            submit = not in_bracketed_paste and ("\r" in text or "\n" in text)
            clean = "".join(c for c in text if ord(c) >= 0x20 and c != "\x7f")
            if clean and self.prompt is not None:
                self._prompt_edit.add_text(clean)
                self.prompt.text = str(self._prompt_edit.current_input)
                self.prompt.error = ""
                if not submit:
                    self._draw()
            if submit:
                self._submit_prompt()
            return

        for ch in text:
            if self._closing or self._hiding:
                break
            if self.mode == Mode.PROMPT:
                if ord(ch) >= 0x20 and ch != "\x7f" and self.prompt is not None:
                    self._prompt_edit.add_text(ch)
                    self.prompt.text = str(self._prompt_edit.current_input)
                    self.prompt.error = ""
                    self._draw()
                elif ch in ("\r", "\n"):
                    self._submit_prompt()
                elif ch == "\x1b":
                    self._cancel_mode()
            elif ch == "\x1b":
                if self.mode == Mode.CONFIRM_RM:
                    self._confirm_delete(False)
                else:
                    self.run_action({"action": "back"})
            elif ch == "\t" and self.mode == Mode.NORMAL:
                self._focus_section(
                    HUB_VIEW_INBOX
                    if self._focused_pane == HUB_VIEW_TREE
                    else HUB_VIEW_TREE
                )
            elif ch in ("\r", "\n") and self.mode == Mode.NORMAL:
                self._trigger_action("↵")
            else:
                self._handle_char(ch)

    def on_key_event(self, ev: Any, _in_bracketed_paste: bool = False) -> None:
        if self._closing or self._hiding or _is_key_release(ev):
            return
        if self.mode == Mode.PROMPT:
            self._on_prompt_key(ev)
            return
        if self.mode == Mode.CONFIRM_RM:
            self._confirm_delete(_event_char(ev).lower() == "y" or ev.matches("y"))
            return

        ch = _event_char(ev)
        if ev.matches("escape") or ch == "q" or ev.matches("q"):
            self.run_action({"action": "back"})
            return
        if ev.matches("tab") or ev.matches("shift+tab"):
            self._focus_section(
                HUB_VIEW_INBOX if self._focused_pane == HUB_VIEW_TREE else HUB_VIEW_TREE
            )
            return
        if not self._has_snapshot:
            return
        if ev.matches("enter"):
            self._trigger_action("↵")
            return
        if ev.matches("right"):
            self._handle_char("l")
            return
        if ev.matches("left"):
            self._handle_char("h")
            return
        if ev.matches("down"):
            self._handle_char("j")
            return
        if ev.matches("up"):
            self._handle_char("k")
            return
        if ch:
            self._handle_char(ch)

    def _hit_button(self, cx: int, cy: int) -> str:
        return next(
            (
                k
                for by, x0, x1, k in self._hit_map.buttons
                if cy == by and x0 <= cx < x1
            ),
            "",
        )

    def _hit_tile(self, cx: int, cy: int) -> int:
        return next(
            (
                i
                for i, t in enumerate(self._hit_map.tiles)
                if t.x0 <= cx < t.x1 and t.y0 <= cy < t.y1
            ),
            -1,
        )

    def on_mouse_event(self, mouse_event: Any) -> None:
        if self._closing or self._hiding:
            return
        if (
            mouse_event.type is EventType.PRESS
            and self.mode == Mode.NORMAL
            and mouse_event.buttons in (MouseButton.WHEEL_UP, MouseButton.WHEEL_DOWN)
        ):
            up = mouse_event.buttons == MouseButton.WHEEL_UP
            if self.detail_focus:
                nxt = spatial_move(
                    self._hit_map.tiles,
                    self.detail_sel_idx,
                    "up" if up else "down",
                    self.nav_x,
                )
                if nxt != -1:
                    self._select_tile(nxt, update_nav_x=False)
            else:
                self._move_left(-1 if up else 1)
            return
        super().on_mouse_event(mouse_event)

    def on_mouse_move(self, mouse_event: Any) -> None:
        if self._closing or self._hiding or not self._has_snapshot:
            return
        cx, cy = int(mouse_event.cell_x), int(mouse_event.cell_y)
        if (cx, cy) == self._last_hover_cell:
            return
        self._last_hover_cell = (cx, cy)
        n_left = n_detail = ""
        n_btn = self._hit_button(cx, cy)
        if self.mode == Mode.NORMAL and not n_btn:
            if (
                self._hit_map.left_x0 <= cx < self._hit_map.left_x1
                and (ri := self._hit_map.left_rows.get(cy)) is not None
            ):
                n_left = self.rows[ri].key
            elif (ti := self._hit_tile(cx, cy)) >= 0:
                n_detail = self._hit_map.tiles[ti].key
        if (n_left, n_detail, n_btn) != (
            self._hover_left,
            self._hover_detail,
            self._hover_btn,
        ):
            self._hover_left, self._hover_detail, self._hover_btn = (
                n_left,
                n_detail,
                n_btn,
            )
            self._draw()

    def on_click(self, mouse_event: Any) -> None:
        if self._closing or self._hiding or not self._has_snapshot:
            return
        cx, cy = int(mouse_event.cell_x), int(mouse_event.cell_y)
        right = mouse_event.buttons == MouseButton.RIGHT

        if self.mode == Mode.PROMPT:
            if not right and (btn := self._hit_button(cx, cy)):
                if btn == "↵":
                    self._submit_prompt()
                elif btn == "esc":
                    self._cancel_mode()
                elif btn == "host:cycle":
                    self._cycle_prompt_machine(1)
                elif btn.startswith("host:"):
                    self._set_prompt_machine(btn[5:] or None)
            return
        if self.mode == Mode.CONFIRM_RM:
            if not right:
                self._confirm_delete(self._hit_button(cx, cy) == "y")
            return
        if cy == 0 and not right:
            for x0, x1, v in self._hit_map.top_tabs:
                if x0 <= cx < x1:
                    self._focus_section(v)
                    return
        if not right and (btn := self._hit_button(cx, cy)):
            self._trigger_action(btn)
            return
        if (
            not right
            and (chip := self._hit_map.session_chip) is not None
            and cy == chip[0]
            and chip[1] <= cx < chip[2]
        ):
            if (
                sr := next(
                    (
                        r
                        for r in self.rows
                        if r.kind == "session" and r.entry.session == chip[3]
                    ),
                    None,
                )
            ) is not None:
                self._select_row(sr)
            return
        if (
            self._hit_map.left_x0 <= cx < self._hit_map.left_x1
            and (ri := self._hit_map.left_rows.get(cy)) is not None
        ):
            row = self.rows[ri]
            if right:
                if row.entry.hc_id:
                    self._peek_entry(row.entry)
            elif self.selected_key == row.key and not self.detail_focus:
                self._trigger_action("↵")
            else:
                self._select_row(row)
            return
        if (ti := self._hit_tile(cx, cy)) >= 0:
            tile = self._hit_map.tiles[ti]
            if right:
                self._peek_entry(tile.entry, session=tile.session)
            elif self.detail_focus and self.detail_sel_idx == ti:
                self._activate_pane(tile.entry, session=tile.session)
            else:
                self._select_tile(ti)

    # --- Drawing ---

    def _render(self, cols: int, term_rows: int) -> Any:
        before, after = self._prompt_edit.split_at_cursor()
        return render_frame(
            ViewState(
                self.snapshot,
                self.rows,
                self.selected_key,
                self._focused_pane,
                self.detail_focus,
                self.detail_sel_idx,
                self._hover_left,
                self._hover_detail,
                self._hover_btn,
                self._tree_scroll,
                self._agent_scroll,
                self.mode,
                self.prompt,
                before,
                after,
                self.confirm,
                self.status_note,
                self._anim_frame,
            ),
            cols,
            term_rows,
        )

    def _draw(self) -> None:
        cols = max(8, int(self.screen_size.cols))
        term_rows = max(HUB_MIN_ROWS, int(self.screen_size.rows))
        if not self._has_snapshot:
            rendered = render_loading_frame(
                cols, term_rows, focused_pane=self._focused_pane, frame=self._anim_frame
            )
        else:
            rendered = self._render(cols, term_rows)
            if self._pending_tile_key:
                key, self._pending_tile_key = self._pending_tile_key, ""
                tiles = rendered.hit_map.tiles
                if tiles:
                    ni = next(
                        (i for i, t in enumerate(tiles) if t.key == key),
                        min(self.detail_sel_idx, len(tiles) - 1),
                    )
                    if ni != self.detail_sel_idx:
                        self.detail_sel_idx = ni
                        rendered = self._render(cols, term_rows)
                else:
                    self.detail_focus, self.detail_sel_idx = False, 0
            if self.detail_focus and not rendered.hit_map.tiles:
                self.detail_focus, self.detail_sel_idx = False, 0
                rendered = self._render(cols, term_rows)
            elif self.detail_focus and self.detail_sel_idx >= len(
                rendered.hit_map.tiles
            ):
                self.detail_sel_idx = len(rendered.hit_map.tiles) - 1
                rendered = self._render(cols, term_rows)

        self._hit_map = rendered.hit_map
        self._tree_scroll, self._agent_scroll = (
            rendered.tree_scroll,
            rendered.agent_scroll,
        )
        with pending_update(self.write):
            self.cmd.clear_screen()
            self.cmd.set_cursor_position(0, 0)
            self.write("\r\n".join(rendered.lines))
            if rendered.cursor_xy is not None:
                self.cmd.set_cursor_shape("beam")
                self.cmd.set_cursor_position(*rendered.cursor_xy)
                self.cmd.set_cursor_visible(True)
            else:
                self.cmd.set_cursor_visible(False)
        self._sync_anim()


def _parse_initial_view(args: Sequence[str]) -> str:
    for idx, arg in enumerate(args):
        if arg == "--view" and idx + 1 < len(args):
            return normalize_hub_view(args[idx + 1])
        if arg.startswith("--view="):
            return normalize_hub_view(arg.split("=", 1)[1])
    return HUB_VIEW_INBOX


def main(args: list[str]) -> None:
    TuiLoop().loop(_StatusHandler(view=_parse_initial_view(args)))
