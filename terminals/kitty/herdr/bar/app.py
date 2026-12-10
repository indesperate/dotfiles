from __future__ import annotations

import importlib.util
import os
import sys
import time
from contextlib import suppress
from typing import TYPE_CHECKING, Any


def _bootstrap_package() -> None:
    if __package__:
        return
    bar_dir = os.path.dirname(os.path.abspath(__file__))
    herdr_dir = os.path.dirname(bar_dir)
    for mod_name, pkg_dir in (("herdr", herdr_dir), ("herdr.bar", bar_dir)):
        if mod_name in sys.modules:
            continue
        spec = importlib.util.spec_from_file_location(
            mod_name,
            os.path.join(pkg_dir, "__init__.py"),
            submodule_search_locations=[pkg_dir],
        )
        if spec is None or spec.loader is None:
            raise ImportError(f"Could not bootstrap {mod_name} from {pkg_dir}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = mod
        spec.loader.exec_module(mod)


_bootstrap_package()

from herdr.bar.render import (
    BarHit,
    BarState,
    bar_state_from_dict,
    render_bar,
)
from herdr.common import encode_hub_osc
from herdr.hub import theme as T

if TYPE_CHECKING:

    class Handler:
        screen_size: Any
        asyncio_loop: Any

        def write(self, data: bytes | str) -> None: ...
        def quit_loop(self, return_code: int = 0) -> None: ...
        def on_mouse_event(self, mouse_event: Any) -> None: ...

    class Loop:
        handler: Any

        def _on_csi(self, csi: str) -> None: ...
        def loop(self, handler: Any) -> None: ...

    EventType: Any
    MouseButton: Any
    MouseTracking: Any
else:
    from kittens.tui.handler import Handler
    from kittens.tui.loop import EventType, Loop, MouseButton
    from kittens.tui.operations import MouseTracking

_ANIM_INTERVAL_S = 0.12
_DOUBLE_CLICK_S = 0.35
_LEAVE_INDICATOR = 1 << 8


class _BarLoop(Loop):
    """Loop subclass that forwards Kitty SGR-pixel mouse-leave events to the handler."""

    def _on_csi(self, csi: str) -> None:
        if len(csi) >= 4 and csi[0] == "<" and csi[-1] in "mM":
            semi = csi.find(";")
            if semi > 1:
                try:
                    cb = int(csi[1:semi])
                except ValueError:
                    cb = 0
                if cb & _LEAVE_INDICATOR:
                    on_leave = getattr(self.handler, "on_mouse_leave", None)
                    if callable(on_leave):
                        on_leave()
                    return
        super()._on_csi(csi)


class _BarHandler(Handler):
    use_alternate_screen = True
    mouse_tracking = MouseTracking.full

    def __init__(self) -> None:
        super().__init__()
        self.state = BarState()
        self.frame = 0
        self._hits: tuple[BarHit, ...] = ()
        self._hover_kind = ""
        self._hover_tab_id = 0
        self._pointer_pushed = False
        self._anim_timer: Any = None
        self._last_line = ""
        self._last_empty_click_at = 0.0

    def _emit_action(self, payload: dict[str, Any]) -> None:
        self.write(encode_hub_osc(payload))

    def _set_pointer(self, hand: bool) -> None:
        if hand == self._pointer_pushed:
            return
        self._pointer_pushed = hand
        self.write(T.POINTER_PUSH_HAND if hand else T.POINTER_POP)

    def _start_anim(self) -> None:
        if self._anim_timer is not None:
            return
        tui_loop = getattr(self, "_tui_loop", None)
        aio_loop = getattr(tui_loop, "asyncio_loop", None)
        if aio_loop is None:
            return
        self._anim_timer = aio_loop.call_later(_ANIM_INTERVAL_S, self._on_anim_tick)

    def _stop_anim(self) -> None:
        if self._anim_timer is not None:
            with suppress(Exception):
                self._anim_timer.cancel()
            self._anim_timer = None

    def _on_anim_tick(self) -> None:
        self._anim_timer = None
        self.frame = (self.frame + 1) % 120
        self._draw()

    def _hit_at(self, cell_x: int, cell_y: int) -> BarHit | None:
        if cell_y != 0:
            return None
        for hit in self._hits:
            if hit.x0 <= cell_x < hit.x1:
                return hit
        return None

    def _draw(self, *, force: bool = False) -> None:
        cols = max(1, int(getattr(self.screen_size, "cols", 80)))
        rendered = render_bar(
            self.state,
            cols,
            hovered_kind=self._hover_kind,
            hovered_tab_id=self._hover_tab_id,
            frame=self.frame,
        )
        self._hits = rendered.hits
        if rendered.animated:
            self._start_anim()
        else:
            self._stop_anim()
        if not force and rendered.line == self._last_line:
            return
        self._last_line = rendered.line
        self.write(f"\x1b[?2026h\x1b[1;1H{rendered.line}\x1b[K\x1b[?2026l")

    def initialize(self) -> None:
        self.write("\x1b[?25l\x1b[?7l\x1b[2J")
        self._emit_action({"action": "bar_ready"})
        self._draw(force=True)

    def finalize(self) -> None:
        self._stop_anim()
        # Clear any half-flushed UTF-8 chunk before Kitty's loop decodes write_buf on exit.
        tui_loop = getattr(self, "_tui_loop", None)
        if tui_loop is not None and isinstance(
            wb := getattr(tui_loop, "write_buf", None), list
        ):
            wb.clear()
        self._set_pointer(False)
        self.write("\x1b[?7h\x1b[?25h")

    def on_interrupt(self) -> None:
        self.quit_loop(0)

    def on_eot(self) -> None:
        self.quit_loop(0)

    def on_resize(self, _screen_size: Any) -> None:
        self._draw(force=True)

    def on_kitty_cmd_response(self, response: dict[str, Any]) -> None:
        if not isinstance(response, dict) or response.get("herdr") != "bar":
            return
        self.state = bar_state_from_dict(response)
        if self._hover_kind in ("tab", "close"):
            if not any(t.tab_id == self._hover_tab_id for t in self.state.tabs):
                self._hover_kind = ""
                self._hover_tab_id = 0
                self._set_pointer(False)
            elif self._hover_kind == "close" and len(self.state.tabs) <= 1:
                self._hover_kind = "tab"
        self._draw()

    def on_mouse_leave(self) -> None:
        if not self._hover_kind and not self._pointer_pushed:
            return
        self._hover_kind = ""
        self._hover_tab_id = 0
        self._set_pointer(False)
        self._draw()

    def on_mouse_event(self, mouse_event: Any) -> None:
        if mouse_event.type is EventType.PRESS:
            if mouse_event.buttons == MouseButton.WHEEL_UP:
                self._emit_action({"action": "cycle_tab", "delta": -1})
                return
            if mouse_event.buttons == MouseButton.WHEEL_DOWN:
                self._emit_action({"action": "cycle_tab", "delta": 1})
                return
        super().on_mouse_event(mouse_event)

    def on_mouse_move(self, mouse_event: Any) -> None:
        hit = self._hit_at(int(mouse_event.cell_x), int(mouse_event.cell_y))
        new_kind = hit.kind if hit is not None else ""
        new_tid = hit.tab_id if hit is not None else 0
        self._set_pointer(hit is not None)
        if new_kind == self._hover_kind and new_tid == self._hover_tab_id:
            return
        self._hover_kind = new_kind
        self._hover_tab_id = new_tid
        self._draw()

    def on_click(self, mouse_event: Any) -> None:
        btn = mouse_event.buttons
        hit = self._hit_at(int(mouse_event.cell_x), int(mouse_event.cell_y))
        if hit is None:
            if btn & MouseButton.LEFT:
                now = time.monotonic()
                if now - self._last_empty_click_at <= _DOUBLE_CLICK_S:
                    self._last_empty_click_at = 0.0
                    self._emit_action({"action": "new_tab"})
                else:
                    self._last_empty_click_at = now
            return

        self._last_empty_click_at = 0.0
        if hit.kind == "session":
            if btn & MouseButton.RIGHT:
                self._emit_action({"action": "toggle_hub", "view": "inbox"})
            elif btn & MouseButton.LEFT:
                self._emit_action({"action": "toggle_hub", "view": "tree"})
            return
        if hit.kind == "alerts":
            if btn & (MouseButton.LEFT | MouseButton.RIGHT):
                self._emit_action({"action": "toggle_hub", "view": "inbox"})
            return
        if hit.kind == "newtab":
            if btn & MouseButton.LEFT:
                self._emit_action({"action": "new_tab"})
            return
        if hit.kind == "close":
            if btn & (MouseButton.LEFT | MouseButton.MIDDLE):
                self._emit_action({"action": "close_tab", "tab_id": hit.tab_id})
            return
        if hit.kind == "tab":
            if btn & MouseButton.MIDDLE:
                self._emit_action({"action": "close_tab", "tab_id": hit.tab_id})
            elif btn & MouseButton.LEFT:
                self._emit_action({"action": "focus_tab", "tab_id": hit.tab_id})


def main(_args: list[str]) -> None:
    _BarLoop().loop(_BarHandler())
