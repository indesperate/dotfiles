from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol

from ..common import (
    HUB_VIEW_INBOX,
    HUB_VIEW_TREE,
    SessionKey,
    StatusEntry,
    StatusSnapshot,
    normalize_hub_view,
    random_session_name,
    split_session_display,
    validate_machine_name,
    validate_session_name,
)
from .model import (
    MACHINE_LOCAL,
    ConfirmState,
    FocusCol,
    HitMap,
    LeftRow,
    MachineItem,
    Mode,
    PromptState,
    RenderedFrame,
    ViewState,
    actions_for,
    build_left_rows,
    build_machine_items,
    has_animated_entries,
)
from .tiles import Tile, spatial_move

if TYPE_CHECKING:
    from collections.abc import Callable

_VIM_DIRECTIONS = {"h": "left", "j": "down", "k": "up", "l": "right"}


class PromptBuffer(Protocol):
    current_input: str
    cursor_pos: int

    def clear(self) -> None: ...
    def add_text(self, text: str) -> None: ...
    def delete(self) -> bool: ...
    def split_at_cursor(self) -> tuple[str, str]: ...


def printable_text(text: str) -> str:
    return "".join(c for c in text if ord(c) >= 0x20 and c != "\x7f")


def delete_word_backward(edit: PromptBuffer) -> bool:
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


class HubController:
    """Pure state machine, navigation, prompt validation, and action builder for Hub TUI."""

    def __init__(
        self,
        *,
        view: str = HUB_VIEW_INBOX,
        prompt_edit: PromptBuffer,
        emit_action: Callable[[dict[str, Any]], None],
        on_hide: Callable[[], None] | None = None,
    ) -> None:
        self._prompt_edit = prompt_edit
        self._emit_action = emit_action
        self._on_hide = on_hide

        self.focused_pane = normalize_hub_view(view)
        self._pane_last_key: dict[str, str] = {}
        self.snapshot = StatusSnapshot(entries=[], session_panes={})
        self.machines: list[MachineItem] = []
        self.active_machine = MACHINE_LOCAL
        self.focus_col = FocusCol.MIDDLE
        self.rows: list[LeftRow] = []
        self.selected_key = ""
        self.detail_sel_idx = 0
        self.nav_x = 0.0
        self.rail_scroll = self.tree_scroll = self.agent_scroll = 0
        self.hover_rail: str | None = None
        self.hover_left = self.hover_detail = self.hover_btn = ""
        self._last_hover_cell: tuple[int, int] | None = None
        self.hit_map = HitMap()
        self._pending_tile_key = ""
        self._pending_select_key = ""
        self._pending_machine = ""
        self._return_from_peek = False

        self.mode = Mode.NORMAL
        self.prompt: PromptState | None = None
        self.confirm: ConfirmState | None = None

        self.status_note = ""
        self.anim_frame = 0
        self.has_snapshot = self.closing = self.hiding = False
        self._next_req_id = 0
        self._pending_action: tuple[int, str] | None = None

    # --- Queries & ViewState ---

    def current_row(self) -> LeftRow | None:
        return next((r for r in self.rows if r.key == self.selected_key), None)

    def current_tile(self) -> Tile | None:
        tiles = self.hit_map.tiles
        return (
            tiles[self.detail_sel_idx]
            if self.focus_col == FocusCol.RIGHT
            and 0 <= self.detail_sel_idx < len(tiles)
            else None
        )

    def needs_animation(self) -> bool:
        if self.closing or self.hiding:
            return False
        if not self.has_snapshot:
            return True
        return self.mode == Mode.NORMAL and has_animated_entries(self.snapshot)

    def advance_anim(self) -> None:
        self.anim_frame = (self.anim_frame + 1) % 1000

    def view_state(self) -> ViewState:
        before, after = self._prompt_edit.split_at_cursor()
        return ViewState(
            snapshot=self.snapshot,
            machines=self.machines,
            rows=self.rows,
            selected_key=self.selected_key,
            focused_pane=self.focused_pane,
            focus_col=self.focus_col,
            detail_sel_idx=self.detail_sel_idx,
            hover_left=self.hover_left,
            hover_detail=self.hover_detail,
            hover_btn=self.hover_btn,
            tree_scroll=self.tree_scroll,
            agent_scroll=self.agent_scroll,
            mode=self.mode,
            prompt=self.prompt,
            prompt_before=before,
            prompt_after=after,
            confirm=self.confirm,
            status_note=self.status_note,
            frame=self.anim_frame,
            active_machine=self.active_machine,
            hover_rail=self.hover_rail,
            rail_scroll=self.rail_scroll,
        )

    def clamp_after_render(self, hit_map: HitMap) -> bool:
        dirty = False
        if self.focus_col == FocusCol.RAIL and hit_map.rail_x1 <= hit_map.rail_x0:
            self.focus_col = FocusCol.MIDDLE
            dirty = True
        tiles = hit_map.tiles
        if self._pending_tile_key:
            key, self._pending_tile_key = self._pending_tile_key, ""
            if tiles:
                ni = next(
                    (i for i, t in enumerate(tiles) if t.key == key),
                    min(self.detail_sel_idx, len(tiles) - 1),
                )
                if ni != self.detail_sel_idx:
                    self.detail_sel_idx = ni
                    dirty = True
        if self.focus_col == FocusCol.RIGHT:
            if not tiles:
                self.focus_col, self.detail_sel_idx = FocusCol.MIDDLE, 0
                dirty = True
            elif self.detail_sel_idx >= len(tiles):
                self.detail_sel_idx = len(tiles) - 1
                dirty = True
        return dirty

    def commit_render(self, rendered: RenderedFrame) -> None:
        self.hit_map = rendered.hit_map
        self.rail_scroll = rendered.rail_scroll
        self.tree_scroll = rendered.tree_scroll
        self.agent_scroll = rendered.agent_scroll

    # --- Internal selection & focus transitions ---

    def _sync_focused_pane(self) -> None:
        if (row := self.current_row()) is None:
            return
        self._pane_last_key[row.pane] = row.key
        if row.pane != self.focused_pane:
            self.focused_pane = row.pane
            self._emit_action({"action": "set_view", "view": self.focused_pane})

    def clear_hover(self) -> None:
        self.hover_rail = None
        self.hover_left = self.hover_detail = self.hover_btn = ""
        self._last_hover_cell = None

    def begin_hide(self) -> None:
        self.hiding = True
        self.clear_hover()
        if self._on_hide is not None:
            self._on_hide()

    def run_action(self, payload: dict[str, Any], *, ok_note: str = "") -> None:
        act = str(payload.get("action") or "")
        if act in ("back", "focus", "open", "attach"):
            self.begin_hide()
            self._emit_action(payload)
            return
        self._next_req_id += 1
        self._pending_action = (self._next_req_id, ok_note)
        self._emit_action({**payload, "id": self._next_req_id})

    def _default_row(self, pane: str) -> LeftRow | None:
        return next(
            (r for r in self.rows if r.pane == pane),
            self.rows[0] if self.rows else None,
        )

    def exit_rail(self) -> bool:
        if self.focus_col != FocusCol.RAIL:
            return False
        self.focus_col = FocusCol.MIDDLE
        self.hover_btn = self.status_note = ""
        self._sync_focused_pane()
        return True

    def select_machine(
        self, machine_key: str, *, keep_rail_focus: bool = False
    ) -> bool:
        if not any(m.key == machine_key for m in self.machines):
            return False
        target_col = FocusCol.RAIL if keep_rail_focus else FocusCol.MIDDLE
        changed = self.active_machine != machine_key or self.focus_col != target_col
        self.active_machine = machine_key
        self.focus_col = target_col
        self.detail_sel_idx, self.nav_x = 0, 0.0
        self.tree_scroll = self.agent_scroll = 0
        self.hover_left = self.hover_detail = self.hover_btn = self.status_note = ""
        self.rows = build_left_rows(self.snapshot, machine=self.active_machine)
        chosen = self._default_row(self.focused_pane)
        self.selected_key = chosen.key if chosen is not None else ""
        if not keep_rail_focus:
            self._sync_focused_pane()
        return changed

    def move_machine(
        self, delta: int, *, keep_rail_focus: bool = True, wrap: bool = False
    ) -> bool:
        if len(self.machines) <= 1:
            return False
        idx = next(
            (i for i, m in enumerate(self.machines) if m.key == self.active_machine),
            0,
        )
        nxt = (
            (idx + delta) % len(self.machines)
            if wrap
            else max(0, min(len(self.machines) - 1, idx + delta))
        )
        target_col = FocusCol.RAIL if keep_rail_focus else FocusCol.MIDDLE
        if nxt != idx or self.focus_col != target_col:
            return self.select_machine(
                self.machines[nxt].key, keep_rail_focus=keep_rail_focus
            )
        return False

    def select_row(self, row: LeftRow) -> bool:
        changed = self.selected_key != row.key or self.focus_col != FocusCol.MIDDLE
        self.selected_key = row.key
        self.focus_col = FocusCol.MIDDLE
        self.detail_sel_idx, self.nav_x = 0, 0.0
        self.hover_rail = None
        self.hover_detail = self.hover_btn = self.status_note = ""
        self._sync_focused_pane()
        return changed

    def select_tile(self, idx: int, *, update_nav_x: bool = True) -> bool:
        tiles = self.hit_map.tiles
        if not (0 <= idx < len(tiles)):
            return False
        self.focus_col = FocusCol.RIGHT
        self.detail_sel_idx = idx
        if update_nav_x:
            self.nav_x = (tiles[idx].x0 + tiles[idx].x1) / 2.0
        self.hover_rail = None
        self.hover_btn = self.status_note = ""
        return True

    def focus_section(self, target_pane: str) -> bool:
        norm = normalize_hub_view(target_pane)
        pane_rows = [r for r in self.rows if r.pane == norm]
        if not pane_rows:
            if self.focus_col != FocusCol.MIDDLE:
                self.focus_col = FocusCol.MIDDLE
                return True
            return False
        saved = self._pane_last_key.get(norm, "")
        return self.select_row(
            next((r for r in pane_rows if r.key == saved), pane_rows[0])
        )

    def move_left(self, delta: int) -> bool:
        if not self.rows:
            return False
        idx = next(
            (i for i, r in enumerate(self.rows) if r.key == self.selected_key), 0
        )
        nxt = max(0, min(len(self.rows) - 1, idx + delta))
        if nxt != idx:
            return self.select_row(self.rows[nxt])
        return False

    def move_tile(self, direction: str) -> bool:
        nxt = spatial_move(
            self.hit_map.tiles, self.detail_sel_idx, direction, self.nav_x
        )
        if nxt == -1:
            return False
        return self.select_tile(nxt, update_nav_x=direction in ("left", "right"))

    def toggle_section(self) -> bool:
        if self.focus_col == FocusCol.RAIL:
            return self.exit_rail()
        return self.focus_section(
            HUB_VIEW_INBOX if self.focused_pane == HUB_VIEW_TREE else HUB_VIEW_TREE
        )

    # --- Snapshot & reply reconciliation ---

    def _rebuild_rows(
        self, *, shown: bool, pane_changed: bool, returning_peek: bool = False
    ) -> None:
        prev_key = self.selected_key
        prev_tile = (
            self.hit_map.tiles[self.detail_sel_idx].key
            if self.current_tile() is not None
            else ""
        )
        self.machines = build_machine_items(self.snapshot)
        valid_machines = {m.key for m in self.machines}

        if shown and not returning_peek:
            self.focus_col = FocusCol.MIDDLE
            self.detail_sel_idx, self.nav_x = 0, 0.0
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
            self.selected_key, self.detail_sel_idx = "", 0
            if self.focus_col == FocusCol.RIGHT:
                self.focus_col = FocusCol.MIDDLE
            return

        if shown or pane_changed:
            if self.focus_col == FocusCol.RIGHT:
                self.focus_col = FocusCol.MIDDLE
            self.detail_sel_idx, self.nav_x = 0, 0.0
            chosen: LeftRow | None = None
            if (
                shown
                and not returning_peek
                and (cur_sess := self.snapshot.current_session)
            ):
                if self.focused_pane == HUB_VIEW_TREE:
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
                        if r.key == prev_key and r.pane == self.focused_pane
                    ),
                    None,
                )
            if chosen is None:
                chosen = self._default_row(self.focused_pane)
            self.selected_key = chosen.key if chosen is not None else ""
            self._sync_focused_pane()
            return

        if self._pending_select_key and any(
            r.key == self._pending_select_key for r in self.rows
        ):
            self.selected_key = self._pending_select_key
            self._pending_select_key = ""
            self.focus_col = FocusCol.MIDDLE
            self.detail_sel_idx = 0
        elif not any(r.key == prev_key for r in self.rows):
            chosen = self._default_row(self.focused_pane)
            self.selected_key = chosen.key if chosen is not None else ""
            if self.focus_col == FocusCol.RIGHT:
                self.focus_col = FocusCol.MIDDLE
            self.detail_sel_idx = 0
        if self.focus_col != FocusCol.RAIL:
            self._sync_focused_pane()
        if self.focus_col == FocusCol.RIGHT and prev_tile:
            self._pending_tile_key = prev_tile

    def apply_snapshot(
        self, snap: StatusSnapshot, *, shown: bool = False, view: str | None = None
    ) -> bool:
        if self.closing:
            return False
        self.has_snapshot, self.snapshot = True, snap
        pane_changed = False
        if view is not None:
            target = normalize_hub_view(view)
            pane_changed = target != self.focused_pane
            self.focused_pane = target
        returning_peek = False
        if shown or pane_changed:
            if shown:
                returning_peek = self._return_from_peek
                self._return_from_peek = False
            self.hiding = False
            self._pending_select_key = ""
            self._pending_machine = ""
            self.anim_frame = self.rail_scroll = self.tree_scroll = (
                self.agent_scroll
            ) = 0
            self.mode, self.prompt, self.confirm, self.status_note = (
                Mode.NORMAL,
                None,
                None,
                "",
            )
            self.clear_hover()
        self._rebuild_rows(
            shown=shown, pane_changed=pane_changed, returning_peek=returning_peek
        )
        return not self.hiding

    def apply_reply(self, response: dict[str, Any]) -> bool:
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
            if not self.closing:
                if not err and added_m and any(m.key == added_m for m in self.machines):
                    self._pending_machine = ""
                    self.select_machine(
                        added_m, keep_rail_focus=self.focus_col == FocusCol.RAIL
                    )
                self.status_note = err or ok_note
                return not self.hiding
            return False
        if err and not self.closing:
            self._pending_select_key = ""
            self._pending_machine = ""
            self.status_note = err
            return not self.hiding
        return False

    # --- Prompt & Confirm ---

    def cancel_mode(self) -> bool:
        self.mode, self.prompt, self.confirm, self.hover_btn = (
            Mode.NORMAL,
            None,
            None,
            "",
        )
        return True

    def open_prompt(self, prompt: PromptState, *, initial_text: str = "") -> bool:
        self.mode, self.prompt, self.confirm = Mode.PROMPT, prompt, None
        if self.focus_col == FocusCol.RIGHT:
            self.focus_col = FocusCol.MIDDLE
        self.status_note = ""
        self._prompt_edit.clear()
        if initial_text:
            self._prompt_edit.add_text(initial_text)
        self.clear_hover()
        return True

    def prompt_edited(self) -> bool:
        if self.prompt is None:
            return False
        self.prompt.error = ""
        return True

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

    def _is_machine_offline(self, machine: str | None) -> bool:
        if machine is None:
            return False
        m_state = next(
            (st for name, st in self.snapshot.machines if name == machine),
            None,
        )
        return m_state is not None and m_state != "connected"

    def submit_prompt(self) -> bool:
        if (pr := self.prompt) is None:
            return False
        raw = str(self._prompt_edit.current_input).strip()

        def _fail(msg: str) -> bool:
            pr.error = msg
            return True

        if pr.kind == "add_machine":
            parts = raw.split()
            if not parts:
                return _fail("SSH target required")
            if len(parts) > 2:
                return _fail("Use: <ssh-target> [name]")
            target = parts[0]
            name: str | None = None
            if len(parts) == 2:
                try:
                    name = validate_machine_name(parts[1])
                except ValueError:
                    return _fail("Invalid machine name")
                if any(m.key == name for m in self.machines):
                    return _fail(f"{name} already exists")
            self.mode, self.prompt = Mode.NORMAL, None
            self._pending_machine = name or ""
            self.status_note = f"adding {name or target}…"
            payload: dict[str, Any] = {"action": "add_machine", "target": target}
            if name:
                payload["name"] = name
            self.run_action(payload, ok_note=f"added {name or target}")
            return True

        if pr.kind == "rename_machine":
            old_m = pr.machine or ""
            try:
                new_m = validate_machine_name(raw)
            except ValueError:
                return _fail("Invalid machine name")
            if new_m == old_m:
                return self.cancel_mode()
            if any(m.key == new_m for m in self.machines):
                return _fail(f"{new_m} already exists")
            self.mode, self.prompt = Mode.NORMAL, None
            self._pending_machine = new_m
            self.run_action(
                {"action": "rename_machine", "machine": old_m, "new_name": new_m},
                ok_note=f"renamed to {new_m}",
            )
            return True

        if pr.kind == "new":
            machine = pr.machine
            short = raw or self._unique_random_name(machine)
            if self._is_machine_offline(machine):
                return _fail(f"{machine} is offline")
            try:
                short = validate_session_name(short)
            except ValueError:
                return _fail("Invalid session name")
            full = SessionKey(machine, short).display
            if self._session_exists(full):
                return _fail(f"{full} already exists")
            self.mode, self.prompt = Mode.NORMAL, None
            self._pending_select_key = f"session:{full}"
            self.run_action(
                {"action": "create", "session": full},
                ok_note=f"created {full}",
            )
            return True

        try:
            short = validate_session_name(raw)
        except ValueError:
            return _fail("Invalid session name")
        full = SessionKey(pr.machine, short).display
        if full == pr.session_key:
            return self.cancel_mode()
        if self._session_exists(full):
            return _fail(f"{full} already exists")
        old = pr.session_key
        self.mode, self.prompt = Mode.NORMAL, None
        self._pending_select_key = f"session:{full}"
        self.run_action(
            {"action": "rename", "session": old, "new_name": short},
            ok_note=f"renamed to {full}",
        )
        return True

    def confirm_delete(self, yes: bool) -> bool:
        cf = self.confirm
        self.mode, self.confirm, self.hover_btn = Mode.NORMAL, None, ""
        if yes and cf is not None:
            self.run_action(cf.payload, ok_note=cf.ok_note)
        return True

    def _open_confirm(self, cf: ConfirmState) -> bool:
        self.mode, self.confirm = Mode.CONFIRM_RM, cf
        self.clear_hover()
        return True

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

    def trigger_action(self, key: str) -> bool:
        row = self.current_row()
        if key != "↵" and not any(
            a.key == key
            for a in actions_for(
                row,
                focus_col=self.focus_col,
                snapshot=self.snapshot,
                active_machine=self.active_machine,
            )
        ):
            return False

        if self.focus_col == FocusCol.RAIL:
            if key == "↵":
                return self.exit_rail()
            if key == "a":
                return self.open_prompt(PromptState("add_machine", None))
            if key == "r" and self.active_machine != MACHINE_LOCAL:
                return self.open_prompt(
                    PromptState("rename_machine", self.active_machine),
                    initial_text=self.active_machine,
                )
            if key == "x" and self.active_machine != MACHINE_LOCAL:
                m = self.active_machine
                return self._open_confirm(
                    ConfirmState(
                        "delete",
                        m,
                        {"action": "rm_machine", "machine": m},
                        f"removed {m}",
                    )
                )
            return False

        if key == "a":
            machine = self.active_machine or None
            if self._is_machine_offline(machine):
                self.status_note = f"{machine} is offline"
                return True
            return self.open_prompt(PromptState("new", machine))

        if row is None:
            return False
        tile = self.current_tile()

        if key == "↵":
            if tile is not None:
                self._activate_pane(tile.entry, session=tile.session)
            elif row.kind == "session":
                self.run_action({"action": "open", "session": row.entry.session})
            else:
                self._activate_pane(row.entry)
            return False

        if key == "p":
            if tile is not None:
                self._peek_entry(tile.entry, session=tile.session)
            elif row.pane == HUB_VIEW_INBOX:
                self._peek_entry(row.entry)
            return False

        if key in ("t", "|", "-") and tile is not None:
            payload: dict[str, Any] = {
                "action": "new_pane",
                "session": tile.session,
                "location": {"t": "tab", "|": "vsplit", "-": "hsplit"}[key],
            }
            if tile.entry.window_id is not None:
                payload["window_id"] = tile.entry.window_id
            if tile.entry.cwd:
                payload["cwd"] = tile.entry.cwd
            note = {"t": "created tab", "|": "split right", "-": "split down"}[key]
            self.run_action(payload, ok_note=note)
            return False

        if key == "r":
            if row.kind == "session":
                sess_machine, short = split_session_display(row.entry.session)
                return self.open_prompt(
                    PromptState("rename", sess_machine, row.entry.session),
                    initial_text=short,
                )
            if row.kind == "task" and row.entry.state != "running":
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
            return False

        if key == "x":
            if tile is not None:
                name = tile.entry.title or tile.entry.hc_id
                return self._open_confirm(
                    ConfirmState(
                        "close pane",
                        name,
                        {"action": "rm_terminal", "hc_id": tile.entry.hc_id},
                        f"closed {name}",
                    )
                )
            if row.kind == "task" and row.entry.state != "running":
                self.run_action(
                    {"action": "rm_terminal", "hc_id": row.entry.hc_id},
                    ok_note=f"removed {row.entry.title}",
                )
                return False
            if row.kind == "session":
                s = row.entry.session
                return self._open_confirm(
                    ConfirmState(
                        "delete",
                        s,
                        {"action": "rm", "session": s},
                        f"deleted {s}",
                    )
                )
            name = row.entry.app or row.entry.title or row.entry.hc_id
            return self._open_confirm(
                ConfirmState(
                    "delete",
                    name,
                    {"action": "rm_terminal", "hc_id": row.entry.hc_id},
                    f"killed {name}",
                )
            )

        if key == "X" and tile is not None:
            hc_ids = list(tile.tab_panes) or (
                [tile.entry.hc_id] if tile.entry.hc_id else []
            )
            if hc_ids:
                return self._open_confirm(
                    ConfirmState(
                        "close tab",
                        tile.tab_title,
                        {"action": "rm_terminals", "hc_ids": hc_ids},
                        f"closed tab {tile.tab_title}",
                    )
                )
        return False

    # --- Keyboard & mouse dispatch ---

    def handle_interrupt(self) -> bool:
        if self.mode != Mode.NORMAL:
            return self.cancel_mode()
        self.run_action({"action": "back"})
        return False

    def handle_eot(self) -> bool:
        if self.mode == Mode.PROMPT and self.prompt is not None:
            self._prompt_edit.delete()
            return self.prompt_edited()
        self.run_action({"action": "back"})
        return False

    def handle_char(self, ch: str) -> bool:
        if not ch:
            return False
        if self.mode == Mode.CONFIRM_RM:
            return self.confirm_delete(ch.lower() == "y")
        if ch == "q":
            self.run_action({"action": "back"})
            return False
        if not self.has_snapshot:
            return False
        if ch == "[":
            return self.move_machine(
                -1, keep_rail_focus=self.focus_col == FocusCol.RAIL, wrap=True
            )
        if ch == "]":
            return self.move_machine(
                1, keep_rail_focus=self.focus_col == FocusCol.RAIL, wrap=True
            )

        if self.focus_col == FocusCol.RAIL:
            if ch == "j":
                return self.move_machine(1, keep_rail_focus=True)
            if ch == "k":
                return self.move_machine(-1, keep_rail_focus=True)
            if ch == "l":
                return self.exit_rail()
            if ch in "123456789":
                if (mi := int(ch) - 1) < len(self.machines):
                    target = self.machines[mi].key
                    if target == self.active_machine:
                        return self.exit_rail()
                    return self.select_machine(target, keep_rail_focus=True)
                return False
            if ch in ("a", "r", "x"):
                return self.trigger_action(ch)
            return False

        if self.focus_col == FocusCol.RIGHT:
            tiles = self.hit_map.tiles
            if (direction := _VIM_DIRECTIONS.get(ch)) is not None:
                if self.move_tile(direction):
                    return True
                if ch == "h":
                    self.focus_col = FocusCol.MIDDLE
                    self.hover_btn = ""
                    return True
                return False
            if ch in "123456789":
                if (ti := int(ch) - 1) < len(tiles):
                    if self.detail_sel_idx == ti:
                        return self.trigger_action("↵")
                    return self.select_tile(ti)
                return False
            if ch == "\\":
                return self.trigger_action("|")
            if ch in ("p", "t", "|", "-", "x", "X"):
                return self.trigger_action(ch)
            return False

        if ch == "h":
            if self.hit_map.rail_x1 > self.hit_map.rail_x0:
                self.focus_col = FocusCol.RAIL
                self.hover_btn = ""
                return True
            return False
        if ch == "l":
            if tiles := self.hit_map.tiles:
                cur = self.current_row()
                own = next(
                    (
                        i
                        for i, t in enumerate(tiles)
                        if cur and cur.entry.hc_id and t.entry.hc_id == cur.entry.hc_id
                    ),
                    -1,
                )
                return self.select_tile(max(own, 0))
            return False
        if ch == "j":
            return self.move_left(1)
        if ch == "k":
            return self.move_left(-1)
        if ch in "123456789":
            if (
                m := next(
                    (
                        r
                        for r in self.rows
                        if r.pane == self.focused_pane and r.digit == int(ch)
                    ),
                    None,
                )
            ) is not None:
                if m.key == self.selected_key:
                    return self.trigger_action("↵")
                return self.select_row(m)
            return False
        if ch in ("a", "p", "r", "x"):
            return self.trigger_action(ch)
        return False

    def _handle_text_char(self, ch: str) -> bool:
        if self.mode == Mode.PROMPT:
            if printable_text(ch) and self.prompt is not None:
                self._prompt_edit.add_text(ch)
                return self.prompt_edited()
            if ch in ("\r", "\n"):
                return self.submit_prompt()
            if ch == "\x1b":
                return self.cancel_mode()
            return False
        if ch == "\x1b":
            if self.mode == Mode.CONFIRM_RM:
                return self.confirm_delete(False)
            self.run_action({"action": "back"})
            return False
        if ch == "\t" and self.mode == Mode.NORMAL:
            return self.toggle_section()
        if ch in ("\r", "\n") and self.mode == Mode.NORMAL:
            return self.trigger_action("↵")
        return self.handle_char(ch)

    def handle_text(self, text: str, *, in_bracketed_paste: bool = False) -> bool:
        if self.closing or self.hiding or not text:
            return False
        if self.mode == Mode.PROMPT:
            if not in_bracketed_paste and "\x1b" in text:
                return self.cancel_mode()
            submit = not in_bracketed_paste and ("\r" in text or "\n" in text)
            clean = printable_text(text)
            dirty = False
            if clean and self.prompt is not None:
                self._prompt_edit.add_text(clean)
                dirty = self.prompt_edited()
            if submit:
                dirty = self.submit_prompt() or dirty
            return dirty

        dirty = False
        i = 0
        while i < len(text):
            if self.closing or self.hiding:
                break
            ch = text[i]
            if (
                self.mode == Mode.NORMAL
                and self.has_snapshot
                and self.focus_col == FocusCol.MIDDLE
                and ch in ("j", "k")
            ):
                j = i + 1
                while j < len(text) and text[j] == ch:
                    j += 1
                dirty = self.move_left((j - i) if ch == "j" else -(j - i)) or dirty
                i = j
                continue
            i += 1
            dirty = self._handle_text_char(ch) or dirty
        return dirty and not self.hiding

    def _hit_button(self, cx: int, cy: int) -> str:
        return next(
            (k for by, x0, x1, k in self.hit_map.buttons if cy == by and x0 <= cx < x1),
            "",
        )

    def _hit_tile(self, cx: int, cy: int) -> int:
        return next(
            (
                i
                for i, t in enumerate(self.hit_map.tiles)
                if t.x0 <= cx < t.x1 and t.y0 <= cy < t.y1
            ),
            -1,
        )

    def handle_mouse_wheel(self, cx: int, *, up: bool) -> bool:
        if self.closing or self.hiding or self.mode != Mode.NORMAL:
            return False
        if self.focus_col == FocusCol.RAIL or (
            self.hit_map.rail_x0 <= cx < self.hit_map.rail_x1
        ):
            return self.move_machine(
                -1 if up else 1, keep_rail_focus=self.focus_col == FocusCol.RAIL
            )
        if self.focus_col == FocusCol.RIGHT:
            return self.move_tile("up" if up else "down")
        return self.move_left(-1 if up else 1)

    def handle_mouse_move(self, cx: int, cy: int) -> bool:
        if self.closing or self.hiding or not self.has_snapshot:
            return False
        if (cx, cy) == self._last_hover_cell:
            return False
        self._last_hover_cell = (cx, cy)
        n_rail: str | None = None
        n_left = n_detail = ""
        n_btn = self._hit_button(cx, cy)
        if self.mode == Mode.NORMAL and not n_btn:
            if (
                self.hit_map.rail_x0 <= cx < self.hit_map.rail_x1
                and (mkey := self.hit_map.rail_rows.get(cy)) is not None
            ):
                n_rail = mkey
            elif (
                self.hit_map.left_x0 <= cx < self.hit_map.left_x1
                and (ri := self.hit_map.left_rows.get(cy)) is not None
            ):
                n_left = self.rows[ri].key
            elif (ti := self._hit_tile(cx, cy)) >= 0:
                n_detail = self.hit_map.tiles[ti].key
        if (n_rail, n_left, n_detail, n_btn) == (
            self.hover_rail,
            self.hover_left,
            self.hover_detail,
            self.hover_btn,
        ):
            return False
        self.hover_rail = n_rail
        self.hover_left, self.hover_detail, self.hover_btn = n_left, n_detail, n_btn
        return True

    def handle_click(self, cx: int, cy: int, *, right: bool = False) -> bool:
        if self.closing or self.hiding or not self.has_snapshot:
            return False

        if self.mode == Mode.PROMPT:
            if not right and (btn := self._hit_button(cx, cy)):
                if btn == "↵":
                    return self.submit_prompt()
                if btn == "esc":
                    return self.cancel_mode()
            return False
        if self.mode == Mode.CONFIRM_RM:
            if not right:
                return self.confirm_delete(self._hit_button(cx, cy) == "y")
            return False

        if not right:
            for ty, x0, x1, target in self.hit_map.top_tabs:
                if cy == ty and x0 <= cx < x1:
                    if target == "rail":
                        if (
                            self.focus_col != FocusCol.RAIL
                            and self.hit_map.rail_x1 > self.hit_map.rail_x0
                        ):
                            self.focus_col = FocusCol.RAIL
                            self.hover_btn = self.status_note = ""
                            return True
                        return False
                    return self.focus_section(target)

        if not right and (btn := self._hit_button(cx, cy)):
            return self.trigger_action(btn)

        if (
            not right
            and self.hit_map.rail_x0 <= cx < self.hit_map.rail_x1
            and (mkey := self.hit_map.rail_rows.get(cy)) is not None
        ):
            return self.select_machine(mkey, keep_rail_focus=True)

        if (
            not right
            and (chip := self.hit_map.session_chip) is not None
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
                return self.select_row(sr)
            return False

        if (
            self.hit_map.left_x0 <= cx < self.hit_map.left_x1
            and (ri := self.hit_map.left_rows.get(cy)) is not None
        ):
            row = self.rows[ri]
            if right:
                if row.entry.hc_id:
                    self._peek_entry(row.entry)
                return False
            if self.selected_key == row.key and self.focus_col == FocusCol.MIDDLE:
                return self.trigger_action("↵")
            return self.select_row(row)

        if (ti := self._hit_tile(cx, cy)) >= 0:
            tile = self.hit_map.tiles[ti]
            if right:
                self._peek_entry(tile.entry, session=tile.session)
                return False
            if self.focus_col == FocusCol.RIGHT and self.detail_sel_idx == ti:
                self._activate_pane(tile.entry, session=tile.session)
                return False
            return self.select_tile(ti)
        return False
