from __future__ import annotations

import importlib
import os
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from ..common import (
    HOME,
    HUB_HEIGHT_PCT,
    HUB_VIEW_INBOX,
    HUB_WIDTH_PCT,
    PEEK_HEIGHT_PCT,
    PEEK_WIDTH_PCT,
    USER_VAR_HC_HUB,
    USER_VAR_HC_PEEK,
    addr_machine,
    make_peek_cmd,
    normalize_hub_view,
)
from ..rpc import find_hc_binary

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

_FLOAT_SPEC = (
    f"size={HUB_WIDTH_PCT}%x{HUB_HEIGHT_PCT}% anchor=center opacity=0.95 "
    "border-style=none border-radius=8pt "
    "shadow=24px shadow-color=#000000@0.6 shadow-offset=0,8 modal=no"
)
_PEEK_BORDER_COLORS: dict[str, str] = {
    "blocked": "#f9e2af",
    "error": "#f38ba8",
    "failed": "#f38ba8",
    "working": "#94e2d5",
    "running": "#94e2d5",
    "done": "#a6e3a1",
    "finished": "#a6e3a1",
}


def _peek_float_spec(state: str = "") -> str:
    accent = _PEEK_BORDER_COLORS.get(state, "#89b4fa")
    return (
        f"size={PEEK_WIDTH_PCT}%x{PEEK_HEIGHT_PCT}% anchor=center opacity=0.97 "
        f"border-style=solid border-width=2px border-radius=8px "
        f"border-color=#45475a border-active-color={accent} "
        "shadow=24px shadow-color=#000000@0.6 shadow-offset=0,8 modal=no"
    )


def _fdt() -> Any:
    return importlib.import_module("kitty.fast_data_types")


class HubWindowManager:
    """Manages native Kitty float-os-window Hub and live Peek popups."""

    def __init__(
        self, boss: Any, *, on_hidden: Callable[[Any], None] | None = None
    ) -> None:
        self.boss = boss
        self._on_hidden = on_hidden
        self._os_window_views: dict[int, str] = {}
        self._status_path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "status.py"
        )

    @staticmethod
    def _iter_tm_windows(tm: Any) -> Iterator[Any]:
        for tab in tm.tabs:
            yield from tab

    def _iter_tm_floats(self, tm: Any) -> Iterator[Any]:
        if tm is None:
            return
        for grp in getattr(tm, "os_window_floats", ()) or ():
            yield from grp
        yield from self._iter_tm_windows(tm)

    def is_hub_window(self, window: Any) -> bool:
        return window is not None and bool(window.user_vars.get(USER_VAR_HC_HUB))

    def is_peek_window(self, window: Any) -> bool:
        return window is not None and bool(window.user_vars.get(USER_VAR_HC_PEEK))

    def is_float_window(self, window: Any) -> bool:
        return self.is_hub_window(window) or self.is_peek_window(window)

    def find_float_in_tm(self, tm: Any) -> Any:
        return next(
            (w for w in self._iter_tm_floats(tm) if self.is_hub_window(w)),
            None,
        )

    def find_peek_in_tm(self, tm: Any) -> Any:
        return next(
            (w for w in self._iter_tm_floats(tm) if self.is_peek_window(w)),
            None,
        )

    def _float_group(self, win: Any) -> tuple[Any, Any]:
        if win is None:
            return None, None
        tm = self.boss.os_window_map.get(win.os_window_id)
        if tm is not None and hasattr(tm, "sync_os_window_docks"):
            tm.sync_os_window_docks()
        tab = win.tabref()
        if tab is None:
            return None, None
        windows = getattr(tab, "windows", None)
        if windows is None or not hasattr(windows, "float_for_window_id"):
            return tab, None
        return tab, windows.float_for_window_id(int(win.id))

    def is_float_visible(self, win: Any) -> bool:
        _, grp = self._float_group(win)
        return (
            grp is not None
            and grp.floating is not None
            and not bool(grp.floating.hidden)
        )

    def is_any_hub_visible(self) -> bool:
        for tm in self.boss.all_tab_managers:
            if (hub_win := self.find_float_in_tm(tm)) is not None and (
                self.is_float_visible(hub_win)
            ):
                return True
        return False

    def view_for_os_window(self, os_wid: int) -> str:
        return self._os_window_views.get(os_wid, HUB_VIEW_INBOX)

    def set_view_for_os_window(self, os_wid: int, view: str) -> None:
        self._os_window_views[os_wid] = normalize_hub_view(view)

    def is_hub_focused_in_tm(self, tm: Any, *, view: str | None = None) -> bool:
        if tm is None:
            return False
        os_wid = int(tm.os_window_id)
        if view is not None and self.view_for_os_window(os_wid) != normalize_hub_view(
            view
        ):
            return False
        with suppress(ImportError, RuntimeError):
            fdt = _fdt()
            if fdt.os_window_is_invisible(os_wid):
                return False
            if int(fdt.current_focused_os_window_id()) != os_wid:
                return False
        hub_win = self.find_float_in_tm(tm)
        return (
            hub_win is not None
            and self.is_float_visible(hub_win)
            and tm.active_window is hub_win
        )

    def show_in_tm(
        self,
        tm: Any,
        *,
        view: str = HUB_VIEW_INBOX,
        focus_os_window: bool = True,
    ) -> tuple[Any, bool]:
        os_wid = int(tm.os_window_id)
        target_view = normalize_hub_view(view)
        prev_view = self._os_window_views.get(os_wid)
        self._os_window_views[os_wid] = target_view
        self.close_all_peeks()
        self.hide_all_floats(except_os_wid=os_wid)
        hub_win = self.find_float_in_tm(tm)
        if hub_win is not None:
            was_visible = self.is_float_visible(hub_win)
            was_focused = self.is_hub_focused_in_tm(tm)
            tab, grp = self._float_group(hub_win)
            if tab is not None and grp is not None and grp.floating is not None:
                new_spec = grp.floating._replace(
                    width=HUB_WIDTH_PCT,
                    width_is_percent=True,
                    height=HUB_HEIGHT_PCT,
                    height_is_percent=True,
                    hidden=False,
                )
                if new_spec != grp.floating:
                    tab.set_float_spec(hub_win, new_spec)
                else:
                    tab.set_float_hidden(hub_win, False)
            self.boss.set_active_window(hub_win.id, switch_os_window_if_needed=False)
            if focus_os_window:
                self.boss.focus_os_window(os_wid)
            return hub_win, (
                not was_visible or not was_focused or prev_view != target_view
            )

        target_tab = tm.active_tab or (tm.tabs[0] if tm.tabs else None)
        if target_tab is None:
            return None, False
        launch_mod = importlib.import_module("kitty.launch")
        kitty_exe = importlib.import_module("kitty.constants").kitty_exe()
        opts, _ = launch_mod.parse_launch_args(
            [
                "--type=float-os-window",
                f"--float-spec={_FLOAT_SPEC}",
                f"--var={USER_VAR_HC_HUB}=1",
                f"--cwd={HOME}",
                "--allow-remote-control",
            ]
        )
        win = launch_mod.launch(
            self.boss,
            opts,
            [kitty_exe, "+kitten", self._status_path, "--view", target_view],
            target_tab=target_tab,
            force_target_tab=True,
        )
        if win is not None and focus_os_window:
            self.boss.focus_os_window(os_wid)
        return win, True

    def open_peek_in_tm(
        self,
        tm: Any,
        hc_id: str,
        *,
        is_task: bool = False,
        state: str = "",
        cwd: str | None = None,
        title: str = "",
    ) -> Any:
        if tm is None or not hc_id:
            return None
        target_tab = tm.active_tab or (tm.tabs[0] if tm.tabs else None)
        if target_tab is None:
            return None
        os_wid = int(tm.os_window_id)
        self.close_all_peeks()
        self.hide_all_floats()

        launch_args = [
            "--type=float-os-window",
            f"--float-spec={_peek_float_spec(state)}",
            f"--var={USER_VAR_HC_PEEK}={hc_id}",
        ]
        if title:
            launch_args.append(f"--title={title}")
        if addr_machine(hc_id) is None and cwd and os.path.isdir(cwd):
            launch_args.append(f"--cwd={cwd}")
        else:
            launch_args.append(f"--cwd={HOME}")

        launch_mod = importlib.import_module("kitty.launch")
        opts, _ = launch_mod.parse_launch_args(launch_args)
        cmd = make_peek_cmd(find_hc_binary(), hc_id, is_task=is_task)
        win = launch_mod.launch(
            self.boss,
            opts,
            cmd,
            target_tab=target_tab,
            force_target_tab=True,
        )
        if win is not None:
            self.boss.set_active_window(win.id, switch_os_window_if_needed=False)
            self.boss.focus_os_window(os_wid)
        return win

    def close_peek_in_os_window(self, os_wid: int) -> bool:
        tm = self.boss.os_window_map.get(os_wid)
        closed = False
        for w in list(self._iter_tm_floats(tm)):
            if self.is_peek_window(w):
                self.boss.mark_window_for_close(w)
                closed = True
        return closed

    def close_all_peeks(self) -> bool:
        closed = False
        for tm in list(self.boss.all_tab_managers):
            if self.close_peek_in_os_window(int(tm.os_window_id)):
                closed = True
        return closed

    def hide_in_os_window(self, os_wid: int) -> bool:
        tm = self.boss.os_window_map.get(os_wid)
        hub_win = self.find_float_in_tm(tm)
        if hub_win is None:
            return False
        tab, grp = self._float_group(hub_win)
        if tab is None or grp is None or grp.floating is None or grp.floating.hidden:
            return False
        hid = bool(tab.set_float_hidden(hub_win, True))
        if hid and self._on_hidden is not None:
            self._on_hidden(hub_win)
        return hid

    def hide_all_floats(self, *, except_os_wid: int | None = None) -> bool:
        hid = False
        for tm in list(self.boss.all_tab_managers):
            os_wid = int(tm.os_window_id)
            if except_os_wid is not None and os_wid == except_os_wid:
                continue
            if self.hide_in_os_window(os_wid):
                hid = True
        return hid

    def focus_session_and_hide_hub(self, target_os_wid: int) -> None:
        self.close_all_peeks()
        self.hide_all_floats()
        self.boss.focus_os_window(target_os_wid)
