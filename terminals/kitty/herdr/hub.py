from __future__ import annotations

import importlib
import os
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from .common import (
    HOME,
    HUB_COLUMNS,
    HUB_VIEW_ACTIVITY,
    USER_VAR_HC_HUB,
    clamp_hub_rows,
    normalize_hub_view,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


def _fdt() -> Any:
    return importlib.import_module("kitty.fast_data_types")


def _float_spec_str(rows: int) -> str:
    clamped = clamp_hub_rows(rows)
    return (
        f"size={HUB_COLUMNS}x{clamped} anchor=center opacity=0.95 "
        "border-style=none border-radius=8pt "
        "shadow=24px shadow-color=#000000@0.6 shadow-offset=0,8 modal=no"
    )


class HubWindowManager:
    """Manages native Kitty float-os-window Hub popups."""

    def __init__(
        self, boss: Any, *, on_hidden: Callable[[], None] | None = None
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

    def is_hub_window(self, window: Any) -> bool:
        return window is not None and bool(window.user_vars.get(USER_VAR_HC_HUB))

    def find_float_in_tm(self, tm: Any) -> Any:
        if tm is None:
            return None
        for w in self._iter_tm_windows(tm):
            if self.is_hub_window(w):
                return w
        for grp in getattr(tm, "os_window_floats", ()) or ():
            for w in grp:
                if self.is_hub_window(w):
                    return w
        return None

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
        return self._os_window_views.get(os_wid, HUB_VIEW_ACTIVITY)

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

    def _resolve_hub_window(self, window_id: int | None) -> Any:
        if window_id is not None:
            win = self.boss.window_id_map.get(window_id)
            return win if self.is_hub_window(win) else None
        active = self.boss.active_window
        if self.is_hub_window(active):
            return active
        for tm in self.boss.all_tab_managers:
            if (hub_win := self.find_float_in_tm(tm)) is not None and (
                self.is_float_visible(hub_win)
            ):
                return hub_win
        return None

    def resize_hub_window(self, rows: int, *, window_id: int | None = None) -> bool:
        win = self._resolve_hub_window(window_id)
        if win is None:
            return False
        clamped = clamp_hub_rows(rows)
        tab, grp = self._float_group(win)
        if tab is None or grp is None or grp.floating is None or grp.floating.hidden:
            return False
        new_spec = grp.floating._replace(
            width=HUB_COLUMNS,
            width_is_percent=False,
            height=clamped,
            height_is_percent=False,
        )
        if new_spec == grp.floating:
            return True
        return bool(tab.set_float_spec(win, new_spec))

    def show_in_tm(
        self,
        tm: Any,
        rows: int,
        *,
        view: str = HUB_VIEW_ACTIVITY,
        focus_os_window: bool = True,
    ) -> tuple[Any, bool]:
        os_wid = int(tm.os_window_id)
        target_view = normalize_hub_view(view)
        prev_view = self._os_window_views.get(os_wid)
        self._os_window_views[os_wid] = target_view
        self.hide_all_floats(except_os_wid=os_wid, notify=False)
        hub_win = self.find_float_in_tm(tm)
        if hub_win is not None:
            was_visible = self.is_float_visible(hub_win)
            was_focused = self.is_hub_focused_in_tm(tm)
            tab, grp = self._float_group(hub_win)
            if tab is not None and grp is not None and grp.floating is not None:
                clamped = clamp_hub_rows(rows)
                new_spec = grp.floating._replace(
                    width=HUB_COLUMNS,
                    width_is_percent=False,
                    height=clamped,
                    height_is_percent=False,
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
                f"--float-spec={_float_spec_str(rows)}",
                f"--var={USER_VAR_HC_HUB}=1",
                f"--cwd={HOME}",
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

    def hide_in_os_window(self, os_wid: int, *, notify: bool = True) -> bool:
        tm = self.boss.os_window_map.get(os_wid)
        hub_win = self.find_float_in_tm(tm)
        if hub_win is None:
            return False
        tab, grp = self._float_group(hub_win)
        if tab is None or grp is None or grp.floating is None or grp.floating.hidden:
            return False
        hid = bool(tab.set_float_hidden(hub_win, True))
        if (
            hid
            and notify
            and self._on_hidden is not None
            and not self.is_any_hub_visible()
        ):
            self._on_hidden()
        return hid

    def hide_all_floats(
        self, *, except_os_wid: int | None = None, notify: bool = True
    ) -> bool:
        hid = False
        for tm in list(self.boss.all_tab_managers):
            os_wid = int(tm.os_window_id)
            if except_os_wid is not None and os_wid == except_os_wid:
                continue
            if self.hide_in_os_window(os_wid, notify=False):
                hid = True
        if (
            hid
            and notify
            and self._on_hidden is not None
            and not self.is_any_hub_visible()
        ):
            self._on_hidden()
        return hid

    def focus_session_and_hide_hub(self, target_os_wid: int) -> None:
        self.hide_all_floats()
        self.boss.focus_os_window(target_os_wid)
