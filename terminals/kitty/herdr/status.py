from __future__ import annotations

import asyncio
import importlib.util
import os
import sys
from typing import TYPE_CHECKING, Any


def _register_herdr_package() -> None:
    if "herdr" in sys.modules:
        return
    herdr_dir = os.path.dirname(
        os.path.abspath(_register_herdr_package.__code__.co_filename)
    )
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

from herdr.activity import ActivityView
from herdr.common import (
    HUB_COLUMNS,
    HUB_MIN_ROWS,
    HUB_VIEW_ACTIVITY,
    HUB_VIEW_SESSIONS,
    StatusEntry,
    StatusSnapshot,
    clamp_hub_rows,
    decode_hub_snapshot,
    encode_hub_osc,
    encode_kitty_cmd,
    normalize_hub_view,
)
from herdr.sessions import SessionsView
from herdr.tui import (
    POINTER_POP,
    POINTER_PUSH_HAND,
    BaseHandler,
    EventType,
    MouseButton,
    MouseTracking,
    Prompt,
    TuiLoop,
    VisibleRow,
    confirm_delete_text,
    delete_action_for_entry,
    edit_line_key,
    make_line_edit,
    pending_update,
    render_edit_footer,
    render_top_border,
    spinner,
    styled,
    truncate,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

_ANIM_INTERVAL = 0.1
_GROUP_COLORS = {"NEEDS ATTENTION": "yellow", "WORKING": "cyan", "DONE": "green"}
_MOVE_DELTAS = {"j": 1, "k": -1, "g": -10_000, "G": 10_000}
_MOVE_SPECS = (
    (("down", "j"), 1),
    (("up", "k"), -1),
    (("g",), -10_000),
    (("shift+g",), 10_000),
)
_NAV_SPECS = ((("h", "left"), "left"), (("l", "right"), "right"))
_SPEC_KEYS = (("space", "space"), ("tab", "tab"), ("shift+m", "M"), ("shift+d", "D"))


def _matches_any(ev: Any, *specs: str) -> bool:
    return any(ev.matches(s) for s in specs)


def _is_plain(ev: Any) -> bool:
    return bool(ev.text) and not (ev.ctrl or ev.alt or ev.super)


class _StatusHandler(BaseHandler):
    if MouseTracking is not None:
        mouse_tracking = MouseTracking.buttons_only

    def __init__(self, *, view: str = HUB_VIEW_ACTIVITY) -> None:
        self._views: dict[str, ActivityView | SessionsView] = {
            HUB_VIEW_ACTIVITY: ActivityView(),
            HUB_VIEW_SESSIONS: SessionsView(),
        }
        self._view: ActivityView | SessionsView = self._views[normalize_hub_view(view)]
        self.snapshot = StatusSnapshot(entries=[], session_panes={})
        self.visible_rows: list[VisibleRow] = []
        self._rendered_body: list[str | int] = []
        self.selected_idx = self.scroll_offset = self._next_req_id = (
            self._anim_frame
        ) = 0
        self.status_note = ""
        self._filter_edit = make_line_edit()
        self._prompt_edit = make_line_edit()
        self.mode = "normal"  # "normal" | "filter" | "prompt" | "confirm_rm"
        self._show_hint = self._closing = self._has_snapshot = False
        self._hiding = self._action_in_flight = False
        self._prompt: Prompt | None = None
        self.pending_rm: StatusEntry | None = None
        self._pending_action: tuple[int, str, bool] | None = None
        self._requested_rows: int | None = None
        self._anim_task: asyncio.Task[None] | None = None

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
        self._draw()

    def move(self, delta: int) -> None:
        if rows := self.visible_rows:
            self.selected_idx = max(0, min(len(rows) - 1, self.selected_idx + delta))
            self.status_note = ""
            self._draw()

    def select_key(self, key: str) -> bool:
        for idx, row in enumerate(self.visible_rows):
            if row.entry.key == key:
                self.selected_idx = idx
                return True
        return False

    def open_prompt(self, prompt: Prompt) -> None:
        self._prompt = prompt
        self._prompt_edit = make_line_edit(prompt.text)
        self.mode = "prompt"
        self._draw()

    def fail_prompt(self, msg: str) -> None:
        if self._prompt is not None:
            self._prompt.error = msg
        self._draw()

    def close_prompt(self) -> None:
        self._reset_transient(clear_filter=False)

    def cancel_mode(self) -> None:
        was_filter = self.mode == "filter"
        self._reset_transient(clear_filter=was_filter)
        if was_filter:
            self._rebuild_visible()
        self._draw()

    def confirm_delete(self, entry: StatusEntry) -> None:
        self.pending_rm, self.mode = entry, "confirm_rm"
        self._draw()

    def rebuild_and_draw(self, *, preserve_key: str | None = None) -> None:
        self._rebuild_visible(preserve_key=preserve_key)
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
            self._show_hint = False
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
        if self.mode in ("filter", "prompt"):
            return False
        if hasattr(super(), "perform_default_key_action"):
            return bool(super().perform_default_key_action(ev))
        return False

    def on_resize(self, new_size: Any) -> None:
        if hasattr(super(), "on_resize"):
            super().on_resize(new_size)
        if not self._hiding:
            self._draw()

    def on_interrupt(self) -> None:
        self.cancel_mode() if self.mode != "normal" else self._on_escape_normal()

    def on_eot(self) -> None:
        self.run_action({"action": "back"})

    def _needs_animation(self) -> bool:
        if self._closing or self._hiding:
            return False
        return (
            not self._has_snapshot
            or (self._action_in_flight and bool(self.status_note))
            or self._view.border_animates(self.snapshot)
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
        write_fn = getattr(self, "write", None)
        if not callable(write_fn):
            return False
        write_fn(data)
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

    def _sync_hub_height(self, desired_rows: int) -> None:
        clamped = clamp_hub_rows(desired_rows)
        if (
            self._closing
            or self._hiding
            or not self._has_snapshot
            or self._requested_rows == clamped
        ):
            return
        if self._requested_rows is None and clamped == int(self.screen_size.rows):
            self._requested_rows = clamped
            return
        self._requested_rows = clamped
        self._write_pty_cmds(
            (
                "set-float-spec",
                {"settings": [f"size={HUB_COLUMNS}x{clamped}"], "self": True},
            )
        )

    def _apply_snapshot(
        self, snap: StatusSnapshot, *, shown: bool = False, view: str | None = None
    ) -> None:
        if self._closing:
            return
        self._has_snapshot, self.snapshot = True, snap
        view_changed = False
        if view is not None:
            target = normalize_hub_view(view)
            view_changed = target != self._view.name
            self._view = self._views[target]
        if shown or view_changed:
            self._hiding = self._show_hint = False
            self._anim_frame = self.scroll_offset = 0
            self._requested_rows = None
            self._reset_transient(clear_filter=True)
            self._view.reset_view_state()
            if not self._action_in_flight:
                self.status_note = ""
            self.visible_rows = self._view.build_rows(self.snapshot, self.filter_text)
            self.selected_idx = self._view.default_index(self.visible_rows)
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

    # --- State & selection ---

    def _current_row(self) -> VisibleRow | None:
        rows = self.visible_rows
        return rows[max(0, min(self.selected_idx, len(rows) - 1))] if rows else None

    def _reset_transient(self, *, clear_filter: bool = True) -> None:
        self.mode, self._prompt, self.pending_rm = "normal", None, None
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
        found = target_key is not None and self.select_key(target_key)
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

    # --- Mouse & keyboard input ---

    def on_mouse_event(self, mouse_event: Any) -> None:
        if self._closing or self._hiding:
            return
        is_press = (
            mouse_event.type is EventType.PRESS
            if EventType is not None
            else getattr(mouse_event, "type", None) == "press"
        )
        if is_press and self.mode in ("normal", "filter"):
            w_up = MouseButton.WHEEL_UP if MouseButton is not None else -1
            w_dn = MouseButton.WHEEL_DOWN if MouseButton is not None else -2
            if mouse_event.buttons == w_up:
                self.move(-1)
                return
            if mouse_event.buttons == w_dn:
                self.move(1)
                return
        if hasattr(super(), "on_mouse_event"):
            super().on_mouse_event(mouse_event)

    def on_click(self, mouse_event: Any) -> None:
        left = MouseButton.LEFT if MouseButton is not None else 1
        if (
            self._closing
            or self._hiding
            or not self._has_snapshot
            or mouse_event.buttons != left
            or self.mode == "prompt"
        ):
            return
        if self.mode == "confirm_rm":
            self.cancel_mode()
            return
        body_idx = int(mouse_event.cell_y) - 1
        if not (0 <= body_idx < len(self._rendered_body)):
            return
        item = self._rendered_body[body_idx]
        if isinstance(item, str) or not (0 <= item < len(self.visible_rows)):
            return
        row = self.visible_rows[item]
        inner_x = int(mouse_event.cell_x) - 1
        if (
            row.chevron_cols is not None
            and row.chevron_cols[0] <= inner_x <= row.chevron_cols[1]
        ):
            self.selected_idx, self.status_note = item, ""
            if self._view.on_chevron_click(row, self):
                return
        if item == self.selected_idx:
            if self.mode == "filter":
                self.mode = "normal"
            self._view.on_activate(row, self)
            return
        self.selected_idx, self.status_note = item, ""
        self._draw()

    def _on_escape_normal(self) -> None:
        if self.filter_text:
            self.filter_text = ""
            self._rebuild_visible()
            self._draw()
        elif self._show_hint:
            self._show_hint = False
            self._draw()
        else:
            self.run_action({"action": "back"})

    def _confirm_rm(self, ch: str) -> None:
        entry, self.pending_rm, self.mode = self.pending_rm, None, "normal"
        if ch.lower() != "y" or entry is None:
            self.note("cancelled")
            return
        if spec := delete_action_for_entry(entry):
            payload, ok_note, busy_note = spec
            self.run_action(payload, ok_note=ok_note, busy_note=busy_note)

    def _handle_normal_char(self, ch: str) -> bool:
        if ch in _MOVE_DELTAS:
            self.move(_MOVE_DELTAS[ch])
            return True
        if ch in ("h", "l", " "):
            mapped = {"h": "left", "l": "right", " ": "space"}[ch]
            return self._view.on_key(mapped, self._current_row(), self.snapshot, self)
        if ch == "/":
            self.mode = "filter"
            self.note("")
            return True
        if ch == "?":
            self._show_hint = not self._show_hint
            self._draw()
            return True
        if ch == "q":
            self.run_action({"action": "back"})
            return True
        if ch == "o":
            if (row := self._current_row()) is not None:
                self._view.on_activate(row, self)
            return True
        return self._view.on_key(ch, self._current_row(), self.snapshot, self)

    def on_text(self, text: str, _in_bracketed_paste: bool = False) -> None:
        if not _in_bracketed_paste and text == "\x1b":
            self.on_interrupt()
            return
        printable = "".join(c for c in text if c.isprintable())
        if not printable:
            return
        if self.mode == "filter":
            self._filter_edit.add_text(printable)
            self._rebuild_visible(snap_filter=True)
            self._draw()
        elif self.mode == "prompt" and self._prompt is not None:
            self._prompt_edit.add_text(printable)
            self._prompt.text = str(self._prompt_edit.current_input)
            self._prompt.error = ""
            self._draw()
        elif not _in_bracketed_paste:
            if self.mode == "confirm_rm":
                self._confirm_rm(printable[0])
                return
            for idx, ch in enumerate(printable):
                if self.mode != "normal":
                    self.on_text(printable[idx:], False)
                    return
                if self._handle_normal_char(ch) and ch == "q":
                    return

    def on_key_event(self, ev: Any, _in_bracketed_paste: bool = False) -> None:
        if ev.type not in (1, 2) or ev.key.endswith(
            ("_SHIFT", "_CONTROL", "_ALT", "_SUPER", "_HYPER", "_META", "_LOCK")
        ):
            return
        if self.mode == "confirm_rm":
            if ev.type == 1:
                yes = _matches_any(ev, "y", "shift+y") or ev.text.lower() == "y"
                self._confirm_rm("y" if yes else "n")
            return
        if self.mode == "filter":
            if _matches_any(ev, "esc", "ctrl+c"):
                self.cancel_mode()
            elif _matches_any(ev, "enter", "kp_enter"):
                self.mode = "normal"
                if (row := self._current_row()) is not None:
                    self._view.on_activate(row, self)
            elif _matches_any(ev, "down", "ctrl+n"):
                self.move(1)
            elif _matches_any(ev, "up", "ctrl+p"):
                self.move(-1)
            elif edit_line_key(self._filter_edit, ev):
                self._rebuild_visible(snap_filter=True)
                self._draw()
            elif _is_plain(ev):
                self.on_text(ev.text)
            return
        if self.mode == "prompt" and (pr := self._prompt) is not None:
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
            mapped := next((m for spec, m in _SPEC_KEYS if ev.matches(spec)), None)
        ) is not None:
            self._view.on_key(mapped, self._current_row(), self.snapshot, self)
        elif _is_plain(ev):
            self._handle_normal_char(ev.text[0])
        elif (
            fallback := next(
                (k for k in ("a", "r", "x", "d", "m", "c", "/", "?") if ev.matches(k)),
                None,
            )
        ) is not None:
            self._handle_normal_char(fallback)

    # --- Rendering ---

    def _has_footer(self) -> bool:
        return (
            self.mode != "normal"
            or self._show_hint
            or bool(self.filter_text or self.status_note or self.snapshot.error)
        )

    def _render_footer(self, inner_cols: int) -> tuple[str, int | None]:
        if self.mode == "filter":
            empty = bool(self.filter_text.strip()) and not self.visible_rows
            hint = "  (no matches · Esc)" if empty else "  (Enter open · Esc)"
            text, cur_x = render_edit_footer(" / ", self._filter_edit, hint, inner_cols)
            return styled(text, fg="red" if empty else "cyan", bold=True), cur_x
        if self.mode == "prompt" and (pr := self._prompt) is not None:
            prefix = (
                f" {pr.error} | {pr.label}: {pr.prefix}"
                if pr.error
                else f" {pr.label}: {pr.prefix}"
            )
            hint = "" if pr.error else f"  ({pr.hint})"
            text, cur_x = render_edit_footer(
                prefix, self._prompt_edit, hint, inner_cols
            )
            return styled(text, fg="red" if pr.error else "cyan", bold=True), cur_x
        if self.mode == "confirm_rm" and self.pending_rm is not None:
            return (
                styled(
                    truncate(
                        f" {confirm_delete_text(self.pending_rm)} [y/N]", inner_cols
                    ),
                    fg="yellow",
                    bold=True,
                ),
                None,
            )
        if self.filter_text:
            return (
                styled(
                    truncate(f" [/{self.filter_text}] · Esc clear", inner_cols),
                    dim=True,
                ),
                None,
            )
        if self.status_note:
            note = (
                f" {spinner(self._anim_frame)} {self.status_note}"
                if self._action_in_flight
                else f" {self.status_note}"
            )
            return (
                styled(
                    truncate(note, inner_cols),
                    fg="cyan" if self._action_in_flight else None,
                    dim=not self._action_in_flight,
                ),
                None,
            )
        if self._show_hint:
            return (
                styled(truncate(f" {self._view.hint_text}", inner_cols), dim=True),
                None,
            )
        if self.snapshot.error:
            return (
                styled(truncate(f" err: {self.snapshot.error}", inner_cols), fg="red"),
                None,
            )
        return "", None

    def _write_frame(
        self,
        *,
        top_border: str,
        body: list[str],
        cols: int,
        rows: int,
        list_rows: int,
        show_footer: bool,
    ) -> None:
        inner = max(1, cols - 2)
        vbar = styled("│", dim=True)

        def _box(line: str) -> str:
            return f"{vbar}{line}\x1b[{cols}G{vbar}\x1b[K"

        max_body = max(0, rows - (4 if show_footer else 2))
        framed = [
            top_border,
            *(_box(line) for line in body[: min(list_rows, max_body)]),
        ]
        cursor_xy: tuple[int, int] | None = None
        if show_footer:
            if len(framed) + 3 <= rows:
                framed.append(styled(f"├{'─' * inner}┤", dim=True))
            footer_y = len(framed)
            footer_text, cur_x = self._render_footer(inner)
            framed.append(_box(footer_text))
            if cur_x is not None and footer_y < rows:
                cursor_xy = (1 + cur_x, footer_y)
        framed.append(styled(f"╰{'─' * inner}╯", dim=True))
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
        cols = max(4, int(self.screen_size.cols))
        rows = max(HUB_MIN_ROWS, int(self.screen_size.rows))
        inner = max(1, cols - 2)
        show_footer = self._has_footer()
        chrome = 4 if show_footer else 2
        max_body = max(0, rows - chrome)
        list_rows = max(1, max_body)
        frame = self._anim_frame

        if not self._has_snapshot:
            self._rendered_body = []
            self._write_frame(
                top_border=render_top_border(inner_cols=inner, label=self._view.name),
                body=[
                    styled(truncate(f" {spinner(frame)} Loading…", inner), fg="cyan")
                ],
                cols=cols,
                rows=rows,
                list_rows=list_rows,
                show_footer=show_footer,
            )
            return

        visible = self.visible_rows
        items: list[str | int] = []
        last_group, sel_row = "", 0
        for idx, vrow in enumerate(visible):
            if (group := vrow.entry.group) and group != last_group:
                last_group = group
                items.append(group)
            if idx == self.selected_idx:
                sel_row = len(items)
            items.append(idx)

        desired = chrome + max(1, len(items))
        if self.mode == "filter" or self.filter_text:
            cur = max(rows, self._requested_rows or rows)
            self._sync_hub_height(max(cur, desired))
        else:
            self._sync_hub_height(desired)

        max_scroll = max(0, len(items) - list_rows)
        self.scroll_offset = max(0, min(self.scroll_offset, max_scroll))
        if sel_row < self.scroll_offset:
            self.scroll_offset = max(0, sel_row - 1)
        elif sel_row >= self.scroll_offset + list_rows:
            self.scroll_offset = min(max_scroll, sel_row - list_rows + 1)

        page = items[self.scroll_offset : self.scroll_offset + list_rows]
        self._rendered_body = page[:max_body]
        body = (
            [
                styled(
                    truncate(
                        self._view.empty_message(filtering=bool(self.filter_text)),
                        inner,
                    ),
                    fg="gray",
                )
            ]
            if not page
            else [
                styled(
                    truncate(f"  {it}", inner),
                    fg=_GROUP_COLORS.get(it, "blue"),
                    bold=True,
                )
                if isinstance(it, str)
                else self._view.render_row(
                    visible[it], inner, selected=(it == self.selected_idx), frame=frame
                )
                for it in page
            ]
        )
        self._write_frame(
            top_border=self._view.top_border(
                self.snapshot, inner_cols=inner, frame=frame
            ),
            body=body,
            cols=cols,
            rows=rows,
            list_rows=list_rows,
            show_footer=show_footer,
        )


def _parse_initial_view(args: Sequence[str]) -> str:
    for idx, arg in enumerate(args):
        if arg == "--view" and idx + 1 < len(args):
            return normalize_hub_view(args[idx + 1])
        if arg.startswith("--view="):
            return normalize_hub_view(arg.split("=", 1)[1])
    return HUB_VIEW_ACTIVITY


def main(args: list[str]) -> None:
    if TuiLoop is None:
        raise RuntimeError("kittens.tui.loop is required to run status.py")
    TuiLoop().loop(_StatusHandler(view=_parse_initial_view(args)))
