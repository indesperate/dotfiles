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
    decode_hub_snapshot,
    encode_hub_osc,
    normalize_hub_view,
)
from .model import Mode
from .render import render_frame, render_loading_frame
from .state import HubController, delete_word_backward, printable_text
from .theme import POINTER_POP, POINTER_PUSH_HAND

if TYPE_CHECKING:
    from collections.abc import Sequence

    class LineEdit:
        current_input: str
        cursor_pos: int

        def clear(self) -> None: ...
        def add_text(self, text: str) -> None: ...
        def delete(self) -> bool: ...
        def split_at_cursor(self) -> tuple[str, str]: ...
        def on_key(self, ev: Any) -> bool: ...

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
    from kittens.tui.line_edit import LineEdit
    from kittens.tui.loop import EventType, MouseButton
    from kittens.tui.loop import Loop as TuiLoop
    from kittens.tui.operations import MouseTracking, pending_update

_ANIM_INTERVAL = 0.1
_SHIFT_ASCII = {"\\": "|", ";": ":", "-": "_"}
_ARROW_TO_VIM = {"left": "h", "down": "j", "up": "k", "right": "l"}


def _is_key_release(ev: Any) -> bool:
    return bool(ev.type == 4)


def _event_char(ev: Any) -> str:
    if ev.ctrl or ev.alt or ev.super:
        return ""
    if len(ev.text) == 1 and printable_text(ev.text):
        return str(ev.text)
    if not ev.text and len(ev.key) == 1 and printable_text(ev.key):
        if ev.shift:
            if len(ev.shifted_key) == 1:
                return str(ev.shifted_key)
            return _SHIFT_ASCII.get(
                ev.key, ev.key.upper() if ev.key.isalpha() else str(ev.key)
            )
        return str(ev.key)
    return ""


class _StatusHandler(Handler):
    """Thin Kitty TUI Handler shell delegating all Hub state & logic to HubController."""

    mouse_tracking = MouseTracking.full

    def __init__(self, *, view: str = HUB_VIEW_INBOX) -> None:
        self._prompt_edit = LineEdit()
        self.ctrl = HubController(
            view=view,
            prompt_edit=self._prompt_edit,
            emit_action=self._emit_action,
            on_hide=self._on_hide,
        )
        self._anim_task: asyncio.Task[None] | None = None
        self._last_frame: tuple[tuple[str, ...], tuple[int, int] | None] | None = None

    def _emit_action(self, payload: dict[str, Any]) -> None:
        self.write(encode_hub_osc(payload))

    def _on_hide(self) -> None:
        self._stop_anim()
        self._last_frame = None

    # --- Kitty lifecycle & IPC ---

    def initialize(self) -> None:
        self.cmd.set_cursor_visible(False)
        self.cmd.set_line_wrapping(False)
        self.write(POINTER_PUSH_HAND)
        self._draw(force=True)
        self._emit_action({"action": "ready"})

    def finalize(self) -> None:
        self.ctrl.closing = True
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
        if self.ctrl.handle_interrupt():
            self._draw()

    def on_eot(self) -> None:
        if self.ctrl.handle_eot():
            self._draw()

    def on_resize(self, new_size: Any) -> None:
        super().on_resize(new_size)
        self._draw(force=True)

    def on_kitty_cmd_response(self, response: dict[str, Any]) -> None:
        kind = response.get("herdr")
        if kind == "snapshot":
            snap, shown, view = decode_hub_snapshot(response)
            if shown:
                self._last_frame = None
            if self.ctrl.apply_snapshot(snap, shown=shown, view=view):
                self._draw(force=shown)
        elif kind == "reply":
            if self.ctrl.apply_reply(response):
                self._draw()
        elif kind == "hidden":
            self.ctrl.begin_hide()

    # --- Animation ---

    def _stop_anim(self) -> None:
        if self._anim_task is not None:
            self._anim_task.cancel()
            self._anim_task = None

    def _sync_anim(self) -> None:
        if not self.ctrl.needs_animation():
            self._stop_anim()
            return
        if self._anim_task is not None and not self._anim_task.done():
            return
        if (loop := getattr(self, "asyncio_loop", None)) is None:
            return

        async def _tick() -> None:
            try:
                while not self.ctrl.closing and self.ctrl.needs_animation():
                    await asyncio.sleep(_ANIM_INTERVAL)
                    if self.ctrl.closing or not self.ctrl.needs_animation():
                        break
                    self.ctrl.advance_anim()
                    self._draw()
            except asyncio.CancelledError:
                return

        self._anim_task = loop.create_task(_tick())

    # --- Keyboard & mouse input ---

    def _on_prompt_key(self, ev: Any) -> bool:
        if ev.matches("escape") or ev.matches("ctrl+c"):
            return self.ctrl.cancel_mode()
        if ev.matches("enter"):
            return self.ctrl.submit_prompt()
        changed = False
        if ev.matches("ctrl+u"):
            self._prompt_edit.clear()
            changed = True
        elif ev.matches("ctrl+w"):
            changed = delete_word_backward(self._prompt_edit)
        elif self._prompt_edit.on_key(ev):
            changed = True
        elif ev.text and not (ev.ctrl or ev.alt or ev.super):
            if clean := printable_text(str(ev.text)):
                self._prompt_edit.add_text(clean)
                changed = True
        elif ch := _event_char(ev):
            self._prompt_edit.add_text(ch)
            changed = True
        return self.ctrl.prompt_edited() if changed else False

    def on_key(self, ev: Any) -> None:
        self.on_key_event(ev)

    def on_text(self, text: str, in_bracketed_paste: bool = False) -> None:
        if self.ctrl.handle_text(text, in_bracketed_paste=in_bracketed_paste):
            self._draw()

    def on_key_event(self, ev: Any, _in_bracketed_paste: bool = False) -> None:
        ctrl = self.ctrl
        if ctrl.closing or ctrl.hiding or _is_key_release(ev):
            return
        if ctrl.mode == Mode.PROMPT:
            if self._on_prompt_key(ev):
                self._draw()
            return
        if ctrl.mode == Mode.CONFIRM_RM:
            if ctrl.confirm_delete(_event_char(ev).lower() == "y" or ev.matches("y")):
                self._draw()
            return

        ch = _event_char(ev)
        if ev.matches("escape") or ch == "q" or ev.matches("q"):
            ctrl.run_action({"action": "back"})
            return
        if ev.matches("tab") or ev.matches("shift+tab"):
            if ctrl.toggle_section():
                self._draw()
            return
        if not ctrl.has_snapshot:
            return
        if ev.matches("enter"):
            if ctrl.trigger_action("↵"):
                self._draw()
            return
        for arrow, vim_ch in _ARROW_TO_VIM.items():
            if ev.matches(arrow):
                if ctrl.handle_char(vim_ch):
                    self._draw()
                return
        if ch and ctrl.handle_char(ch):
            self._draw()

    def on_mouse_event(self, mouse_event: Any) -> None:
        if self.ctrl.closing or self.ctrl.hiding:
            return
        if (
            mouse_event.type is EventType.PRESS
            and self.ctrl.mode == Mode.NORMAL
            and mouse_event.buttons in (MouseButton.WHEEL_UP, MouseButton.WHEEL_DOWN)
        ):
            if self.ctrl.handle_mouse_wheel(
                int(mouse_event.cell_x),
                up=mouse_event.buttons == MouseButton.WHEEL_UP,
            ):
                self._draw()
            return
        super().on_mouse_event(mouse_event)

    def on_mouse_move(self, mouse_event: Any) -> None:
        if self.ctrl.handle_mouse_move(
            int(mouse_event.cell_x), int(mouse_event.cell_y)
        ):
            self._draw()

    def on_click(self, mouse_event: Any) -> None:
        if self.ctrl.handle_click(
            int(mouse_event.cell_x),
            int(mouse_event.cell_y),
            right=mouse_event.buttons == MouseButton.RIGHT,
        ):
            self._draw()

    # --- Drawing ---

    def _draw(self, *, force: bool = False) -> None:
        cols = max(8, int(self.screen_size.cols))
        term_rows = max(HUB_MIN_ROWS, int(self.screen_size.rows))
        if not self.ctrl.has_snapshot:
            rendered = render_loading_frame(
                cols,
                term_rows,
                focused_pane=self.ctrl.focused_pane,
                frame=self.ctrl.anim_frame,
            )
        else:
            rendered = render_frame(self.ctrl.view_state(), cols, term_rows)
            if self.ctrl.clamp_after_render(rendered.hit_map):
                rendered = render_frame(self.ctrl.view_state(), cols, term_rows)

        self.ctrl.commit_render(rendered)
        frame_key = (tuple(rendered.lines), rendered.cursor_xy)
        if force or frame_key != self._last_frame:
            self._last_frame = frame_key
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
