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
    SessionKey,
    StatusEntry,
    StatusSnapshot,
    decode_hub_snapshot,
    encode_hub_osc,
    encode_kitty_cmd,
    normalize_hub_view,
    random_session_name,
    split_session_display,
    validate_machine_name,
    validate_session_name,
)
from .render import (
    MACHINE_LOCAL,
    ConfirmState,
    HitMap,
    LeftRow,
    MachineItem,
    Mode,
    PromptState,
    ViewState,
    actions_for,
    build_left_rows,
    build_machine_items,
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
_VIM_DIRECTIONS = {"h": "left", "j": "down", "k": "up", "l": "right"}
_ARROW_TO_VIM = {"left": "h", "down": "j", "up": "k", "right": "l"}


def _printable(text: str) -> str:
    return "".join(c for c in text if ord(c) >= 0x20 and c != "\x7f")


def _is_key_release(ev: Any) -> bool:
    return bool(ev.type == 4)


def _event_char(ev: Any) -> str:
    if ev.ctrl or ev.alt or ev.super:
        return ""
    if len(ev.text) == 1 and _printable(ev.text):
        return str(ev.text)
    if not ev.text and len(ev.key) == 1 and _printable(ev.key):
        if ev.shift:
            if len(ev.shifted_key) == 1:
                return str(ev.shifted_key)
            return _SHIFT_ASCII.get(
                ev.key, ev.key.upper() if ev.key.isalpha() else str(ev.key)
            )
        return str(ev.key)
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
        self._machines: list[MachineItem] = []
        self.active_machine = MACHINE_LOCAL
        self.rail_focus = False
        self.rows: list[LeftRow] = []
        self.selected_key = ""
        self.detail_focus = False
        self.detail_sel_idx = 0
        self.nav_x = 0.0
        self._rail_scroll = self._tree_scroll = self._agent_scroll = 0
        self._hover_rail: str | None = None
        self._hover_left = self._hover_detail = self._hover_btn = ""
        self._last_hover_cell: tuple[int, int] | None = None
        self._hit_map = HitMap()
        self._pending_tile_key = ""
        self._pending_select_key = ""
        self._pending_machine = ""
        self._return_from_peek = False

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
        self._hover_rail = None
        self._hover_left = self._hover_detail = self._hover_btn = ""
        if reset_cell:
            self._last_hover_cell = None

    def _exit_rail(self) -> None:
        if not self.rail_focus:
            return
        self.rail_focus = False
        self._hover_btn = self.status_note = ""
        self._sync_focused_pane()
        self._draw()

    def _select_machine(
        self, machine_key: str, *, keep_rail_focus: bool = False
    ) -> None:
        if not any(m.key == machine_key for m in self._machines):
            return
        changed = (
            self.active_machine != machine_key
            or self.rail_focus != keep_rail_focus
            or self.detail_focus
        )
        self.active_machine = machine_key
        self.rail_focus = keep_rail_focus
        self.detail_focus, self.detail_sel_idx, self.nav_x = False, 0, 0.0
        self._tree_scroll = self._agent_scroll = 0
        self._hover_left = self._hover_detail = self._hover_btn = self.status_note = ""
        self.rows = build_left_rows(self.snapshot, machine=self.active_machine)
        chosen = self._default_row(self._focused_pane)
        self.selected_key = chosen.key if chosen is not None else ""
        if not keep_rail_focus:
            self._sync_focused_pane()
        if changed:
            self._draw()

    def _move_machine(
        self, delta: int, *, keep_rail_focus: bool = True, wrap: bool = False
    ) -> None:
        if len(self._machines) <= 1:
            return
        idx = next(
            (i for i, m in enumerate(self._machines) if m.key == self.active_machine),
            0,
        )
        nxt = (
            (idx + delta) % len(self._machines)
            if wrap
            else max(0, min(len(self._machines) - 1, idx + delta))
        )
        if nxt != idx or self.rail_focus != keep_rail_focus:
            self._select_machine(
                self._machines[nxt].key, keep_rail_focus=keep_rail_focus
            )

    def _select_row(self, row: LeftRow) -> None:
        changed = self.selected_key != row.key or self.detail_focus or self.rail_focus
        self.selected_key = row.key
        self.rail_focus = self.detail_focus = False
        self.detail_sel_idx, self.nav_x = 0, 0.0
        self._hover_rail = None
        self._hover_detail = self._hover_btn = self.status_note = ""
        self._sync_focused_pane()
        if changed:
            self._draw()

    def _select_tile(self, idx: int, *, update_nav_x: bool = True) -> None:
        tiles = self._hit_map.tiles
        if not (0 <= idx < len(tiles)):
            return
        self.rail_focus = False
        self.detail_focus, self.detail_sel_idx = True, idx
        if update_nav_x:
            self.nav_x = (tiles[idx].x0 + tiles[idx].x1) / 2.0
        self._hover_rail = None
        self._hover_btn = self.status_note = ""
        self._draw()

    def _focus_section(self, target_pane: str) -> None:
        norm = normalize_hub_view(target_pane)
        pane_rows = [r for r in self.rows if r.pane == norm]
        if not pane_rows:
            if self.detail_focus or self.rail_focus:
                self.detail_focus = self.rail_focus = False
                self._draw()
            return
        saved = self._pane_last_key.get(norm, "")
        self._select_row(next((r for r in pane_rows if r.key == saved), pane_rows[0]))

    def _default_row(self, pane: str) -> LeftRow | None:
        return next(
            (r for r in self.rows if r.pane == pane),
            self.rows[0] if self.rows else None,
        )

    def _rebuild_rows(
        self, *, shown: bool, pane_changed: bool, returning_peek: bool = False
    ) -> None:
        prev_key = self.selected_key
        prev_tile = (
            self._hit_map.tiles[self.detail_sel_idx].key
            if self._current_tile() is not None
            else ""
        )
        self._machines = build_machine_items(self.snapshot)
        valid_machines = {m.key for m in self._machines}

        if shown and not returning_peek:
            self.rail_focus = False
            self.detail_focus, self.detail_sel_idx, self.nav_x = False, 0, 0.0
            if cur_sess := self.snapshot.current_session:
                cur_m = split_session_display(cur_sess)[0] or MACHINE_LOCAL
                self.active_machine = (
                    cur_m if cur_m in valid_machines else MACHINE_LOCAL
                )
            elif self.active_machine not in valid_machines:
                self.active_machine = MACHINE_LOCAL
        elif self._pending_machine and self._pending_machine in valid_machines:
            self.active_machine = self._pending_machine
            self._pending_machine = ""
        elif self.active_machine not in valid_machines:
            self.active_machine = MACHINE_LOCAL

        self.rows = build_left_rows(self.snapshot, machine=self.active_machine)
        if not self.rows:
            self.selected_key, self.detail_focus, self.detail_sel_idx = "", False, 0
            return

        if shown or pane_changed:
            self.detail_focus, self.detail_sel_idx, self.nav_x = False, 0, 0.0
            chosen: LeftRow | None = None
            if (
                shown
                and not returning_peek
                and (cur_sess := self.snapshot.current_session)
            ):
                if self._focused_pane == HUB_VIEW_TREE:
                    chosen = next(
                        (
                            r
                            for r in self.rows
                            if r.kind == "session" and r.entry.session == cur_sess
                        ),
                        None,
                    )
                else:
                    chosen = next(
                        (
                            r
                            for r in self.rows
                            if r.pane == HUB_VIEW_INBOX and r.entry.session == cur_sess
                        ),
                        None,
                    )
            if chosen is None and not pane_changed and prev_key:
                chosen = next(
                    (
                        r
                        for r in self.rows
                        if r.key == prev_key and r.pane == self._focused_pane
                    ),
                    None,
                )
            if chosen is None:
                chosen = self._default_row(self._focused_pane)
            self.selected_key = chosen.key if chosen is not None else ""
            self._sync_focused_pane()
            return

        if self._pending_select_key and any(
            r.key == self._pending_select_key for r in self.rows
        ):
            self.selected_key = self._pending_select_key
            self._pending_select_key = ""
            self.rail_focus = False
            self.detail_focus, self.detail_sel_idx = False, 0
        elif not any(r.key == prev_key for r in self.rows):
            chosen = self._default_row(self._focused_pane)
            self.selected_key = chosen.key if chosen is not None else ""
            self.detail_focus, self.detail_sel_idx = False, 0
        if not self.rail_focus:
            self._sync_focused_pane()
        if self.detail_focus and prev_tile:
            self._pending_tile_key = prev_tile

    # --- Kitty IPC & lifecycle ---

    def _emit_action(self, payload: dict[str, Any]) -> None:
        self.write(encode_hub_osc(payload))

    def _emit_kitty_cmd(self, name: str, payload: dict[str, Any]) -> None:
        self.write(encode_kitty_cmd(name, payload))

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
        # Drop any mid-frame bytes sliced across UTF-8 boundaries before Kitty's
        # loop.py decodes remaining write_buf into TermManager.extra_finalize.
        if isinstance(
            buf := getattr(getattr(self, "_tui_loop", None), "write_buf", None), list
        ):
            buf.clear()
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
            self._prompt_edited()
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
            added_m = str(response.get("machine") or "")
            if (
                self._pending_action is not None
                and response.get("id") == self._pending_action[0]
            ):
                _, ok_note = self._pending_action
                self._pending_action = None
                if err:
                    self._pending_select_key = ""
                    self._pending_machine = ""
                elif added_m:
                    self._pending_machine = added_m
                    if ok_note.startswith("added "):
                        ok_note = f"added {added_m}"
                if not self._closing:
                    if (
                        not err
                        and added_m
                        and any(m.key == added_m for m in self._machines)
                    ):
                        self._pending_machine = ""
                        self._select_machine(added_m, keep_rail_focus=self.rail_focus)
                    self.status_note = err or ok_note
                    if not self._hiding:
                        self._draw()
            elif err and not self._closing:
                self._pending_select_key = ""
                self._pending_machine = ""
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
        returning_peek = False
        if shown or pane_changed:
            if shown:
                returning_peek = self._return_from_peek
                self._return_from_peek = False
            self._hiding = False
            self._pending_select_key = ""
            self._pending_machine = ""
            self._anim_frame = self._rail_scroll = self._tree_scroll = (
                self._agent_scroll
            ) = 0
            self.mode, self.prompt, self.confirm, self.status_note = (
                Mode.NORMAL,
                None,
                None,
                "",
            )
            self._clear_hover()
        self._rebuild_rows(
            shown=shown, pane_changed=pane_changed, returning_peek=returning_peek
        )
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

    def _prompt_edited(self, *, draw: bool = True) -> None:
        if self.prompt is None:
            return
        self.prompt.text = str(self._prompt_edit.current_input)
        self.prompt.error = ""
        if draw:
            self._draw()

    def _session_exists(self, full: str) -> bool:
        return any(
            e.section == "session" and e.session == full for e in self.snapshot.entries
        )

    def _unique_random_name(self, machine: str | None) -> str:
        for _ in range(32):
            cand = random_session_name()
            if not self._session_exists(SessionKey(machine, cand).display):
                return cand
        return random_session_name()

    def _machine_state(self, machine: str | None) -> str | None:
        if machine is None:
            return "connected"
        return next(
            (st for name, st in self.snapshot.machines if name == machine),
            None,
        )

    def _submit_prompt(self) -> None:
        if (pr := self.prompt) is None:
            return
        raw = str(self._prompt_edit.current_input).strip()
        pr.text = str(self._prompt_edit.current_input)
        if pr.kind == "add_machine":
            parts = raw.split()
            if not parts:
                pr.error = "SSH target required"
                self._draw()
                return
            if len(parts) > 2:
                pr.error = "Use: <ssh-target> [name]"
                self._draw()
                return
            target = parts[0]
            name: str | None = None
            if len(parts) == 2:
                try:
                    name = validate_machine_name(parts[1])
                except ValueError:
                    pr.error = "Invalid machine name"
                    self._draw()
                    return
                if any(m.key == name for m in self._machines):
                    pr.error = f"{name} already exists"
                    self._draw()
                    return
            self.mode, self.prompt = Mode.NORMAL, None
            self._pending_machine = name or ""
            self.status_note = f"adding {name or target}…"
            payload: dict[str, Any] = {"action": "add_machine", "target": target}
            if name:
                payload["name"] = name
            self.run_action(payload, ok_note=f"added {name or target}")
            self._draw()
            return

        if pr.kind == "rename_machine":
            old_m = pr.machine or ""
            try:
                new_m = validate_machine_name(raw)
            except ValueError:
                pr.error = "Invalid machine name"
                self._draw()
                return
            if new_m == old_m:
                self._cancel_mode()
                return
            if any(m.key == new_m for m in self._machines):
                pr.error = f"{new_m} already exists"
                self._draw()
                return
            self.mode, self.prompt = Mode.NORMAL, None
            self._pending_machine = new_m
            self.run_action(
                {"action": "rename_machine", "machine": old_m, "new_name": new_m},
                ok_note=f"renamed to {new_m}",
            )
            self._draw()
            return

        if pr.kind == "new":
            machine = pr.machine
            short = raw or self._unique_random_name(machine)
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
            full = SessionKey(machine, short).display
            if self._session_exists(full):
                pr.error = f"{full} already exists"
                self._draw()
                return
            self.mode, self.prompt = Mode.NORMAL, None
            self._pending_select_key = f"session:{full}"
            self.run_action(
                {"action": "create", "session": full},
                ok_note=f"created {full}",
            )
            self._draw()
            return

        try:
            short = validate_session_name(raw)
        except ValueError:
            pr.error = "Invalid session name"
            self._draw()
            return
        full = SessionKey(pr.machine, short).display
        if full == pr.session_key:
            self._cancel_mode()
            return
        if self._session_exists(full):
            pr.error = f"{full} already exists"
            self._draw()
            return
        old = pr.session_key
        self.mode, self.prompt = Mode.NORMAL, None
        self._pending_select_key = f"session:{full}"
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
        self._return_from_peek = True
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
                row,
                detail_focus=self.detail_focus,
                snapshot=self.snapshot,
                rail_focus=self.rail_focus,
                active_machine=self.active_machine,
            )
        ):
            return
        if self.rail_focus:
            if key == "↵":
                self._exit_rail()
            elif key == "a":
                self._open_prompt(PromptState("add_machine", None))
            elif key == "r" and self.active_machine != MACHINE_LOCAL:
                self._open_prompt(
                    PromptState(
                        "rename_machine",
                        self.active_machine,
                        text=self.active_machine,
                    )
                )
            elif key == "x" and self.active_machine != MACHINE_LOCAL:
                m = self.active_machine
                self._open_confirm(
                    ConfirmState(
                        "machine",
                        "delete",
                        m,
                        {"action": "rm_machine", "machine": m},
                        f"removed {m}",
                    )
                )
            return
        if key == "a":
            machine = self.active_machine or None
            if (
                machine is not None
                and (m_state := self._machine_state(machine)) is not None
                and m_state != "connected"
            ):
                self.status_note = f"{machine} is offline"
                self._draw()
                return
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
            payload = {
                "action": "new_pane",
                "session": tile.session,
                "location": {"t": "tab", "|": "vsplit", "-": "hsplit"}[key],
                "hide_hub": False,
            }
            if tile.entry.window_id is not None:
                payload["window_id"] = tile.entry.window_id
            if tile.entry.cwd:
                payload["cwd"] = tile.entry.cwd
            note = {"t": "created tab", "|": "split right", "-": "split down"}[key]
            self.run_action(payload, ok_note=note)
        elif key == "r":
            if row.kind == "session":
                sess_machine, short = split_session_display(row.entry.session)
                self._open_prompt(
                    PromptState("rename", sess_machine, row.entry.session, short)
                )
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
        changed = False
        if ev.matches("ctrl+u"):
            self._prompt_edit.clear()
            changed = True
        elif ev.matches("ctrl+w"):
            changed = _delete_word_backward(self._prompt_edit)
        elif self._prompt_edit.on_key(ev):
            changed = True
        elif ev.text and not (ev.ctrl or ev.alt or ev.super):
            if clean := _printable(str(ev.text)):
                self._prompt_edit.add_text(clean)
                changed = True
        elif ch := _event_char(ev):
            self._prompt_edit.add_text(ch)
            changed = True
        if changed:
            self._prompt_edited()

    def _move_left(self, delta: int) -> None:
        if not self.rows:
            return
        idx = next(
            (i for i, r in enumerate(self.rows) if r.key == self.selected_key), 0
        )
        nxt = max(0, min(len(self.rows) - 1, idx + delta))
        if nxt != idx:
            self._select_row(self.rows[nxt])

    def _move_tile(self, direction: str) -> bool:
        nxt = spatial_move(
            self._hit_map.tiles, self.detail_sel_idx, direction, self.nav_x
        )
        if nxt == -1:
            return False
        self._select_tile(nxt, update_nav_x=direction in ("left", "right"))
        return True

    def _toggle_section(self) -> None:
        if self.rail_focus:
            self._exit_rail()
            return
        self._focus_section(
            HUB_VIEW_INBOX if self._focused_pane == HUB_VIEW_TREE else HUB_VIEW_TREE
        )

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
        if ch == "[":
            self._move_machine(-1, keep_rail_focus=self.rail_focus, wrap=True)
            return
        if ch == "]":
            self._move_machine(1, keep_rail_focus=self.rail_focus, wrap=True)
            return

        if self.rail_focus:
            if ch == "j":
                self._move_machine(1, keep_rail_focus=True)
            elif ch == "k":
                self._move_machine(-1, keep_rail_focus=True)
            elif ch == "l":
                self._exit_rail()
            elif ch in "123456789":
                if (mi := int(ch) - 1) < len(self._machines):
                    target = self._machines[mi].key
                    if target == self.active_machine:
                        self._exit_rail()
                    else:
                        self._select_machine(target, keep_rail_focus=True)
            elif ch in ("a", "r", "x"):
                self._trigger_action(ch)
            return

        if self.detail_focus:
            tiles = self._hit_map.tiles
            if (direction := _VIM_DIRECTIONS.get(ch)) is not None:
                if not self._move_tile(direction) and ch == "h":
                    self.detail_focus, self._hover_btn = False, ""
                    self._draw()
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

        if ch == "h":
            if self._hit_map.rail_x1 > self._hit_map.rail_x0:
                self.rail_focus, self._hover_btn = True, ""
                self._draw()
        elif ch == "l":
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
            submit = not in_bracketed_paste and ("\r" in text or "\n" in text)
            clean = _printable(text)
            if clean and self.prompt is not None:
                self._prompt_edit.add_text(clean)
                self._prompt_edited(draw=not submit)
            if submit:
                self._submit_prompt()
            return

        i = 0
        while i < len(text):
            if self._closing or self._hiding:
                break
            ch = text[i]
            if (
                self.mode == Mode.NORMAL
                and self._has_snapshot
                and not self.detail_focus
                and not self.rail_focus
                and ch in ("j", "k")
            ):
                j = i + 1
                while j < len(text) and text[j] == ch:
                    j += 1
                self._move_left((j - i) if ch == "j" else -(j - i))
                i = j
                continue
            i += 1
            if self.mode == Mode.PROMPT:
                if _printable(ch) and self.prompt is not None:
                    self._prompt_edit.add_text(ch)
                    self._prompt_edited()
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
                self._toggle_section()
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
            self._toggle_section()
            return
        if not self._has_snapshot:
            return
        if ev.matches("enter"):
            self._trigger_action("↵")
            return
        for arrow, vim_ch in _ARROW_TO_VIM.items():
            if ev.matches(arrow):
                self._handle_char(vim_ch)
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
            cx = int(mouse_event.cell_x)
            if self.rail_focus or (self._hit_map.rail_x0 <= cx < self._hit_map.rail_x1):
                self._move_machine(-1 if up else 1, keep_rail_focus=self.rail_focus)
            elif self.detail_focus:
                self._move_tile("up" if up else "down")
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
        n_rail: str | None = None
        n_left = n_detail = ""
        n_btn = self._hit_button(cx, cy)
        if self.mode == Mode.NORMAL and not n_btn:
            if (
                self._hit_map.rail_x0 <= cx < self._hit_map.rail_x1
                and (mkey := self._hit_map.rail_rows.get(cy)) is not None
            ):
                n_rail = mkey
            elif (
                self._hit_map.left_x0 <= cx < self._hit_map.left_x1
                and (ri := self._hit_map.left_rows.get(cy)) is not None
            ):
                n_left = self.rows[ri].key
            elif (ti := self._hit_tile(cx, cy)) >= 0:
                n_detail = self._hit_map.tiles[ti].key
        if (n_rail, n_left, n_detail, n_btn) != (
            self._hover_rail,
            self._hover_left,
            self._hover_detail,
            self._hover_btn,
        ):
            self._hover_rail = n_rail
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
            return
        if self.mode == Mode.CONFIRM_RM:
            if not right:
                self._confirm_delete(self._hit_button(cx, cy) == "y")
            return
        if not right:
            for ty, x0, x1, target in self._hit_map.top_tabs:
                if cy == ty and x0 <= cx < x1:
                    if target == "rail":
                        if (
                            not self.rail_focus
                            and self._hit_map.rail_x1 > self._hit_map.rail_x0
                        ):
                            self.rail_focus, self.detail_focus = True, False
                            self._hover_btn = self.status_note = ""
                            self._draw()
                    else:
                        self._focus_section(target)
                    return
        if not right and (btn := self._hit_button(cx, cy)):
            self._trigger_action(btn)
            return
        if (
            not right
            and self._hit_map.rail_x0 <= cx < self._hit_map.rail_x1
            and (mkey := self._hit_map.rail_rows.get(cy)) is not None
        ):
            self._select_machine(mkey, keep_rail_focus=True)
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
            elif (
                self.selected_key == row.key
                and not self.detail_focus
                and not self.rail_focus
            ):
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
                self.active_machine,
                self.rail_focus,
                self._hover_rail,
                self._rail_scroll,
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
            if self.rail_focus and rendered.hit_map.rail_x1 <= rendered.hit_map.rail_x0:
                self.rail_focus = False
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
        self._rail_scroll = rendered.rail_scroll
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
