from __future__ import annotations

import importlib
import os
import shutil
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from ..common import (
    HOME,
    HUB_HEIGHT_PCT,
    HUB_VIEW_INBOX,
    HUB_WIDTH_PCT,
    PEEK_HEIGHT_PCT,
    PEEK_WIDTH_PCT,
    RECOVERABLE_ERRORS,
    USER_VAR_HC_BAR,
    USER_VAR_HC_HUB,
    USER_VAR_HC_PEEK,
    addr_machine,
    kitty_fdt,
    log_kitty_error,
    make_pane_cmd,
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
_BAR_DOCK_SPEC = "edge=top size=1 focusable=no"
_PEEK_BORDER_COLORS: dict[str, str] = {
    "blocked": "#f9e2af",
    "error": "#f38ba8",
    "failed": "#f38ba8",
    "working": "#94e2d5",
    "running": "#94e2d5",
    "done": "#a6e3a1",
    "finished": "#a6e3a1",
}


def find_ui_binary() -> str:
    if override := (os.environ.get("KITTY_HERDR_BIN") or "").strip():
        expanded = os.path.expanduser(override)
        if os.path.isfile(expanded) and os.access(expanded, os.X_OK):
            return expanded
    with suppress(ImportError):
        if found := importlib.import_module("kitty.utils").which("kitty-herdr"):
            return str(found)
    if found := shutil.which("kitty-herdr"):
        return str(found)
    for cand in (
        os.path.expanduser("~/.local/bin/kitty-herdr"),
        os.path.expanduser("~/.cargo/bin/kitty-herdr"),
    ):
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    raise FileNotFoundError(
        "Could not find `kitty-herdr` in PATH, ~/.local/bin, or ~/.cargo/bin"
    )


def _peek_float_spec(state: str = "") -> str:
    accent = _PEEK_BORDER_COLORS.get(state, "#89b4fa")
    return (
        f"size={PEEK_WIDTH_PCT}%x{PEEK_HEIGHT_PCT}% anchor=center opacity=0.97 "
        f"border-style=solid border-width=2px border-radius=8px "
        f"border-color=#45475a border-active-color={accent} "
        "shadow=24px shadow-color=#000000@0.6 shadow-offset=0,8 modal=no"
    )


class HubWindowManager:
    """Manages native Kitty float-os-window Hub, live Peek popups, and top dock bars."""

    def __init__(
        self, boss: Any, *, on_hidden: Callable[[Any], None] | None = None
    ) -> None:
        self.boss = boss
        self._on_hidden = on_hidden
        self._os_window_views: dict[int, str] = {}
        self._launching_bar_os_wids: set[int] = set()

    def _iter_tm_floats(self, tm: Any) -> Iterator[Any]:
        if tm is None:
            return
        for grp in list(tm.os_window_floats):
            yield from grp

    def _iter_tm_docks(self, tm: Any) -> Iterator[Any]:
        if tm is None:
            return
        for grp in list(getattr(tm, "os_window_docks", ())):
            yield from grp

    def is_hub_window(self, window: Any) -> bool:
        return window is not None and bool(window.user_vars.get(USER_VAR_HC_HUB))

    def is_peek_window(self, window: Any) -> bool:
        return window is not None and bool(window.user_vars.get(USER_VAR_HC_PEEK))

    def is_bar_window(self, window: Any) -> bool:
        return window is not None and bool(window.user_vars.get(USER_VAR_HC_BAR))

    def is_float_window(self, window: Any) -> bool:
        return (
            self.is_hub_window(window)
            or self.is_peek_window(window)
            or self.is_bar_window(window)
        )

    def find_float_in_tm(self, tm: Any) -> Any:
        return next(
            (w for w in self._iter_tm_floats(tm) if self.is_hub_window(w)),
            None,
        )

    def find_bar_in_tm(self, tm: Any) -> Any:
        return next(
            (w for w in self._iter_tm_docks(tm) if self.is_bar_window(w)),
            None,
        )

    def note_bar_ready(self, os_wid: int) -> None:
        self._launching_bar_os_wids.discard(os_wid)

    def note_bar_closed(self, os_wid: int) -> None:
        self._launching_bar_os_wids.discard(os_wid)

    def ensure_bar_in_tm(self, tm: Any) -> Any:
        if tm is None:
            return None
        if (existing := self.find_bar_in_tm(tm)) is not None:
            return existing
        os_wid = int(tm.os_window_id)
        if os_wid in self._launching_bar_os_wids:
            return None
        target_tab = tm.active_tab or (tm.tabs[0] if tm.tabs else None)
        if target_tab is None:
            return None
        self._launching_bar_os_wids.add(os_wid)
        try:
            launch_mod = importlib.import_module("kitty.launch")
            ui_bin = find_ui_binary()
            opts, _ = launch_mod.parse_launch_args(
                [
                    "--type=os-window-dock",
                    f"--dock-spec={_BAR_DOCK_SPEC}",
                    "--keep-focus",
                    "--spacing=padding=0",
                    "--spacing=margin=0",
                    f"--var={USER_VAR_HC_BAR}=1",
                    f"--cwd={HOME}",
                ]
            )
            win = launch_mod.launch(
                self.boss,
                opts,
                [ui_bin, "bar"],
                target_tab=target_tab,
                force_target_tab=True,
                use_launch_wrapper=False,
            )
        except (*RECOVERABLE_ERRORS, AttributeError, ImportError, SystemExit) as exc:
            log_kitty_error(f"herdr bar launch failed: {exc}")
            self._launching_bar_os_wids.discard(os_wid)
            return None
        if win is None:
            self._launching_bar_os_wids.discard(os_wid)
        return win

    def _float_group_readonly(self, win: Any) -> Any:
        if win is None:
            return None
        tm = self.boss.os_window_map.get(win.os_window_id)
        if tm is not None:
            for grp in list(tm.os_window_floats):
                if any(w is win for w in grp):
                    return grp
        tab = win.tabref()
        return tab.windows.float_for_window_id(int(win.id)) if tab is not None else None

    def _synced_float_tab(self, win: Any) -> tuple[Any, Any]:
        if win is None:
            return None, None
        tm = self.boss.os_window_map.get(win.os_window_id)
        if tm is not None:
            tm.sync_os_window_docks()
        tab = win.tabref()
        if tab is None:
            return None, None
        return tab, tab.windows.float_for_window_id(int(win.id))

    @staticmethod
    def _group_is_visible(grp: Any) -> bool:
        return (
            grp is not None
            and grp.floating is not None
            and not bool(grp.floating.hidden)
        )

    def is_float_visible(self, win: Any) -> bool:
        return self._group_is_visible(self._float_group_readonly(win))

    def is_any_hub_visible(self) -> bool:
        for tm in list(self.boss.all_tab_managers):
            for grp in list(tm.os_window_floats):
                if self._group_is_visible(grp) and any(
                    self.is_hub_window(w) for w in grp
                ):
                    return True
        return False

    def view_for_os_window(self, os_wid: int) -> str:
        return self._os_window_views.get(os_wid, HUB_VIEW_INBOX)

    def set_view_for_os_window(self, os_wid: int, view: str) -> None:
        self._os_window_views[os_wid] = normalize_hub_view(view)

    def is_hub_focused_in_tm(self, tm: Any) -> bool:
        if tm is None:
            return False
        os_wid = int(tm.os_window_id)
        with suppress(ImportError, RuntimeError):
            fdt = kitty_fdt()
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

    def show_in_tm(self, tm: Any, *, view: str = HUB_VIEW_INBOX) -> tuple[Any, bool]:
        os_wid = int(tm.os_window_id)
        target_view = normalize_hub_view(view)
        prev_view = self._os_window_views.get(os_wid)
        self._os_window_views[os_wid] = target_view
        self.close_all_peeks()
        self.hide_all_floats(except_os_wid=os_wid)
        hub_win = self.find_float_in_tm(tm)
        if hub_win is not None:
            was_focused = self.is_hub_focused_in_tm(tm)
            tab, grp = self._synced_float_tab(hub_win)
            was_visible = self._group_is_visible(grp)
            if tab is not None and grp is not None and grp.floating is not None:
                tab.set_float_hidden(hub_win, False)
            self.boss.set_active_window(hub_win.id, switch_os_window_if_needed=False)
            self.boss.focus_os_window(os_wid)
            return hub_win, (
                not was_visible or not was_focused or prev_view != target_view
            )

        target_tab = tm.active_tab or (tm.tabs[0] if tm.tabs else None)
        if target_tab is None:
            return None, False
        launch_mod = importlib.import_module("kitty.launch")
        ui_bin = find_ui_binary()
        opts, _ = launch_mod.parse_launch_args(
            [
                "--type=float-os-window",
                f"--float-spec={_FLOAT_SPEC}",
                f"--var={USER_VAR_HC_HUB}=1",
                f"--cwd={HOME}",
            ]
        )
        win = launch_mod.launch(
            self.boss,
            opts,
            [ui_bin, "hub", "--view", target_view],
            target_tab=target_tab,
            force_target_tab=True,
            use_launch_wrapper=False,
        )
        if win is not None:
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
        cmd = make_pane_cmd(
            find_hc_binary(), hc_id, is_task=is_task, remove_on_close=False
        )
        win = launch_mod.launch(
            self.boss,
            opts,
            cmd,
            target_tab=target_tab,
            force_target_tab=True,
            use_launch_wrapper=False,
        )
        if win is not None:
            self.boss.set_active_window(win.id, switch_os_window_if_needed=False)
            self.boss.focus_os_window(os_wid)
        return win

    def close_peek_in_os_window(self, os_wid: int) -> None:
        tm = self.boss.os_window_map.get(os_wid)
        for w in list(self._iter_tm_floats(tm)):
            if self.is_peek_window(w):
                self.boss.mark_window_for_close(w)

    def close_all_peeks(self) -> None:
        for tm in list(self.boss.all_tab_managers):
            self.close_peek_in_os_window(int(tm.os_window_id))

    def hide_in_os_window(self, os_wid: int) -> bool:
        tm = self.boss.os_window_map.get(os_wid)
        hub_win = self.find_float_in_tm(tm)
        if hub_win is None:
            return False
        tab, grp = self._synced_float_tab(hub_win)
        if tab is None or not self._group_is_visible(grp):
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
