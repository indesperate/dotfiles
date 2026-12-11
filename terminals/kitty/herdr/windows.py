from __future__ import annotations

import importlib
import os
import weakref
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from .common import (
    HOME,
    RECOVERABLE_ERRORS,
    USER_VAR_HC_ID,
    USER_VAR_HC_SESSION,
    WRAPPER_TITLES,
    SessionKey,
    SessionSnapshot,
    TabSnap,
    WindowSnap,
    addr_machine,
    cancel_kitty_timer,
    iter_tm_windows,
    kitty_fdt,
    make_pane_cmd,
    pane_launch_args,
    parse_session_spec,
    schedule_kitty_timer,
    term_cwd,
    term_window_titles,
)
from .rpc import HerdrClient, find_hc_binary

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator

    from .hub import HubWindowManager


class WindowRegistry:
    """Tracks Kitty window bindings, pending tags, CWDs, snapshots, and window queries."""

    def __init__(
        self,
        boss: Any,
        hub: HubWindowManager,
        client: HerdrClient,
        *,
        on_window_bound: Callable[[Any, SessionKey], None] | None = None,
        open_url_handler: Callable[..., bool] | None = None,
    ) -> None:
        self.boss = boss
        self.hub = hub
        self.client = client
        self._on_window_bound = on_window_bound
        self._open_url_handler = open_url_handler
        self._pending_tags: dict[int, tuple[SessionKey, str, bool, str, str]] = {}
        self._pending_flush_timer: int | None = None
        self._detaching_tms: weakref.WeakSet[Any] = weakref.WeakSet()
        self._window_cwds: dict[int, str] = {}
        self._last_session_os_wid: int | None = None

    def set_open_url_handler(self, handler: Callable[..., bool] | None) -> None:
        self._open_url_handler = handler

    @property
    def last_session_os_wid(self) -> int | None:
        return self._last_session_os_wid

    def is_detaching(self, tm: Any) -> bool:
        return tm in self._detaching_tms

    def mark_detaching(self, tm: Any) -> None:
        self._detaching_tms.add(tm)

    def unmark_detaching(self, tm: Any) -> None:
        self._detaching_tms.discard(tm)

    def note_cwd(self, window_id: int, cwd: str) -> None:
        if cwd:
            self._window_cwds[window_id] = cwd

    def forget_window(self, window_id: int) -> None:
        self._window_cwds.pop(window_id, None)

    def note_last_session_os_window(self, os_window_id: int) -> None:
        self._last_session_os_wid = os_window_id

    def forget_os_window(self, os_window_id: int) -> None:
        if self._last_session_os_wid == os_window_id:
            self._last_session_os_wid = None

    def shutdown(self) -> None:
        cancel_kitty_timer(self._pending_flush_timer)
        self._pending_flush_timer = None

    # --- Binding, pending tags & window titles ---

    @staticmethod
    def apply_default_title(
        window: Any,
        default_title: str,
        *,
        initial_title: str = "",
    ) -> None:
        if window is None:
            return
        clean_default = " ".join((default_title or "").split())
        clean_initial = " ".join((initial_title or clean_default).split())
        if not clean_default and not clean_initial:
            return
        if clean_default and window.default_title in ("", *WRAPPER_TITLES):
            window.default_title = clean_default
        if window.override_title:
            return
        if window.child_title in ("", *WRAPPER_TITLES):
            window.child_title = clean_initial
            window.title_updated()

    def apply_session_titles(
        self,
        tm: Any,
        key: SessionKey,
        pane_titles: dict[str, tuple[str, str]],
    ) -> None:
        for win in iter_tm_windows(tm):
            if hc_id := self.hc_id(win):
                default_title, initial_title = pane_titles.get(
                    hc_id, (key.display, key.display)
                )
                self.apply_default_title(
                    win, default_title, initial_title=initial_title
                )

    def _attach_open_url_handler(self, window: Any) -> None:
        if (
            self._open_url_handler is None
            or window is None
            or self.hub.is_float_window(window)
        ):
            return
        if getattr(window, "open_url_handler", None) is None:
            window.open_url_handler = self._open_url_handler

    def bind(self, window: Any, key: SessionKey, address: str) -> None:
        uv = window.user_vars
        if uv.get(USER_VAR_HC_SESSION) != key.display:
            window.set_user_var(USER_VAR_HC_SESSION, key.display)
        if uv.get(USER_VAR_HC_ID) != address:
            window.set_user_var(USER_VAR_HC_ID, address)
        self._attach_open_url_handler(window)

    def _apply_pending_tag(self, window: Any) -> tuple[SessionKey, str]:
        key, addr, is_os_window, default_title, initial_title = self._pending_tags.pop(
            int(window.id)
        )
        self.bind(window, key, addr)
        self.apply_default_title(window, default_title, initial_title=initial_title)
        if is_os_window:
            os_wid = int(window.os_window_id)
            self.note_last_session_os_window(os_wid)
            self.hub.focus_session_and_hide_hub(os_wid)
        tm = self.boss.os_window_map.get(window.os_window_id)
        if tm is not None and self._on_window_bound is not None:
            self._on_window_bound(tm, key)
        return key, addr

    def ensure_bound(self, window: Any) -> tuple[SessionKey | None, str | None]:
        if window is None:
            return None, None
        if int(window.id) in self._pending_tags:
            return self._apply_pending_tag(window)
        uv = window.user_vars
        raw_sess = uv.get(USER_VAR_HC_SESSION)
        raw_id = uv.get(USER_VAR_HC_ID)
        key: SessionKey | None = None
        if raw_sess:
            with suppress(ValueError):
                key = parse_session_spec(str(raw_sess))
        if key is not None:
            self._attach_open_url_handler(window)
        return key, str(raw_id) if raw_id else None

    def register_pending_tag(
        self,
        window_id: int,
        key: SessionKey,
        address: str,
        *,
        is_os_window: bool = False,
        default_title: str = "",
        initial_title: str = "",
    ) -> None:
        if not window_id:
            return
        self._pending_tags[window_id] = (
            key,
            address,
            is_os_window,
            default_title,
            initial_title,
        )
        if self._pending_flush_timer is None:
            self._pending_flush_timer = schedule_kitty_timer(
                0.0, self._on_flush_pending_timer
            )

    def _on_flush_pending_timer(self, _timer_id: int | None = None) -> None:
        self._pending_flush_timer = None
        self.flush_pending_tags()

    def flush_pending_tags(self) -> None:
        for wid in list(self._pending_tags):
            if (win := self.boss.window_id_map.get(wid)) is not None:
                self._apply_pending_tag(win)

    def hc_id(self, window: Any) -> str | None:
        _, addr = self.ensure_bound(window)
        return addr

    def session_key(self, window: Any) -> SessionKey | None:
        key, _ = self.ensure_bound(window)
        return key

    # --- Kitty Boss / TabManager / Window queries ---

    @staticmethod
    def screen_size(window: Any) -> tuple[int, int] | None:
        if window is None or window.screen is None:
            return None
        return (
            max(20, int(window.screen.columns)),
            max(5, int(window.screen.lines)),
        )

    def has_surviving_hc_window(
        self, windows: Iterable[Any], closed_wids: set[int]
    ) -> bool:
        return any(
            not self.hub.is_float_window(w)
            and int(w.id) not in closed_wids
            and self.hc_id(w) is not None
            for w in windows
        )

    def iter_session_tms(self) -> Iterator[tuple[Any, SessionKey]]:
        seen_id: int | None = None
        if self._last_session_os_wid is not None:
            tm = self.boss.os_window_map.get(self._last_session_os_wid)
            if (key := self.tm_session_key(tm)) is not None:
                seen_id = int(tm.os_window_id)
                yield tm, key
        for tm in self.boss.all_tab_managers:
            if (
                int(tm.os_window_id) != seen_id
                and (key := self.tm_session_key(tm)) is not None
            ):
                yield tm, key

    def resolve_source(self, window_id: int | None) -> tuple[Any, Any]:
        src_win = (
            self.boss.window_id_map.get(window_id)
            if window_id is not None
            else self.boss.active_window
        ) or self.boss.active_window
        tm = (
            self.boss.os_window_map.get(src_win.os_window_id)
            if src_win is not None
            else self.boss.active_tab_manager
        )
        return src_win, tm

    def tm_session_key(self, tm: Any) -> SessionKey | None:
        if tm is None or tm in self._detaching_tms:
            return None
        for w in iter_tm_windows(tm):
            if self.hub.is_float_window(w):
                continue
            if (key := self.session_key(w)) is not None:
                return key
        return None

    def window_tm(self, window: Any) -> Any:
        if (tm := self.boss.os_window_map.get(window.os_window_id)) is not None:
            return tm
        # boss.on_os_window_closed pops os_window_map before calling tm.destroy().
        tab = window.tabref()
        return tab.tab_manager_ref() if tab is not None else None

    def find_open_session_tm(self, key: SessionKey) -> Any:
        return next(
            (tm for tm in self.boss.all_tab_managers if self.tm_session_key(tm) == key),
            None,
        )

    def open_session_keys(self) -> set[SessionKey]:
        return {
            key
            for tm in self.boss.all_tab_managers
            if (key := self.tm_session_key(tm)) is not None
        }

    def find_window_by_hc_id(self, hc_id: str) -> Any:
        return next(
            (
                w
                for tm in self.boss.all_tab_managers
                for w in iter_tm_windows(tm)
                if not self.hub.is_float_window(w) and self.hc_id(w) == hc_id
            ),
            None,
        )

    def is_window_focused(self, window: Any) -> bool:
        if window is None or self.boss.active_window is not window:
            return False
        with suppress(ImportError, RuntimeError):
            return int(kitty_fdt().current_focused_os_window_id()) == int(
                window.os_window_id
            )
        return bool(window.is_focused)

    def find_last_session_tm(self) -> Any:
        return next((tm for tm, _ in self.iter_session_tms()), None)

    def find_last_session_os_window_id(self) -> int | None:
        tm = self.find_last_session_tm()
        return int(tm.os_window_id) if tm is not None else None

    def _attention_os_window_id(self) -> int:
        if (os_wid := self.find_last_session_os_window_id()) is not None:
            return os_wid
        tm = self.boss.active_tab_manager
        return int(tm.os_window_id) if tm is not None else 0

    def trigger_urgent_bell(self, addr: str) -> None:
        win = self.find_window_by_hc_id(addr)
        if win is not None:
            if self.is_window_focused(win):
                return
            win.on_bell()
            target_os_wid = int(win.os_window_id)
        else:
            target_os_wid = self._attention_os_window_id()
        self.boss.ring_bell_if_allowed(target_os_wid)
        if target_os_wid:
            with suppress(ImportError, RuntimeError):
                kitty_fdt().request_attention(target_os_wid)

    def anchor_window_in_tm(self, tm: Any, window_id: int | None = None) -> Any:
        if window_id is not None:
            win = self.boss.window_id_map.get(window_id)
            if (
                win is not None
                and not self.hub.is_float_window(win)
                and int(win.os_window_id) == int(tm.os_window_id)
            ):
                return win
        if (
            (active_tab := tm.active_tab) is not None
            and (main_win := active_tab.windows.active_main_window) is not None
            and not self.hub.is_float_window(main_win)
        ):
            return main_win
        if (anchor := tm.active_window) is not None and not self.hub.is_float_window(
            anchor
        ):
            return anchor
        for tab in tm.tabs:
            tab_active = tab.active_window
            if tab_active is not None and not self.hub.is_float_window(tab_active):
                return tab_active
            for w in tab:
                if not self.hub.is_float_window(w):
                    return w
        return None

    # --- Layout snapshot, CWD & window launch ---

    def snapshot_tab_manager(self, tm: Any) -> SessionSnapshot:
        tabs_data: list[TabSnap] = []
        active_tab = tm.active_tab
        active_tab_index = 0

        for tab in tm.tabs:
            windows_data: list[WindowSnap] = []
            active_window = tab.windows.active_main_window or tab.active_window
            active_hc_id: str | None = None

            for w in tab:
                if self.hub.is_float_window(w):
                    continue
                hc_id = self.hc_id(w)
                if not hc_id:
                    continue
                if active_window is not None and w.id == active_window.id:
                    active_hc_id = hc_id
                windows_data.append({"hc_id": hc_id, "kitty_window_id": int(w.id)})

            if not windows_data:
                continue

            if tab is active_tab:
                active_tab_index = len(tabs_data)

            current_layout_name = tab._current_layout_name or tab.current_layout.name
            tabs_data.append(
                {
                    "title": str(tab.name or ""),
                    "layout": str(current_layout_name),
                    "enabled_layouts": [str(x) for x in (tab.enabled_layouts or ())],
                    "layout_state": tab.serialize_layout_state_for_session(),
                    "active_hc_id": active_hc_id,
                    "windows": windows_data,
                }
            )

        return {"active_tab_index": active_tab_index, "tabs": tabs_data}

    def _hc_terminal_cwd(self, hc_id: str) -> str | None:
        with suppress(*RECOVERABLE_ERRORS):
            info = self.client.terminal_get(
                hc_id, timeout=HerdrClient.REMOTE_CWD_TIMEOUT
            )
            return term_cwd(info) or None
        return None

    def resolve_cwd(
        self,
        window: Any,
        *,
        target_machine: str | None = None,
        fallback_cwd: str | None = None,
    ) -> str | None:
        if target_machine is None:
            if window is not None:
                if (cached := self._window_cwds.get(int(window.id))) and os.path.isdir(
                    cached
                ):
                    return cached
                # Shells without OSC 7 leave Kitty's child cwd stuck on `hc attach`.
                if (
                    (hc_id := self.hc_id(window))
                    and addr_machine(hc_id) is None
                    and (hc_cwd := self._hc_terminal_cwd(hc_id))
                    and os.path.isdir(hc_cwd)
                ):
                    return hc_cwd
                if (child_cwd := window.cwd_of_child) and os.path.isdir(child_cwd):
                    return str(child_cwd)
            if fallback_cwd and os.path.isdir(fallback_cwd):
                return fallback_cwd
            return HOME

        hc_id = self.hc_id(window) if window is not None else None
        if hc_id and addr_machine(hc_id) == target_machine:
            return self._hc_terminal_cwd(hc_id)
        return None

    def launch_hc_window(
        self,
        key: SessionKey,
        hc_id: str,
        *,
        is_task: bool = True,
        cwd: str | None = None,
        location: str = "tab",
        src_win: Any = None,
        title: str | None = None,
        term: dict[str, Any] | None = None,
        keep_focus: bool = False,
    ) -> Any:
        launch_mod = importlib.import_module("kitty.launch")
        is_tab = location == "tab"
        target_tab = src_win.tabref() if src_win is not None else self.boss.active_tab

        launch_args = [
            f"--type={'tab' if is_tab else 'window'}",
            *pane_launch_args(key, hc_id, cwd),
        ]
        if is_tab and title:
            launch_args.append(f"--tab-title={title}")
        if not is_tab:
            launch_args.append(f"--location={location}")
            if src_win is not None:
                launch_args.append(f"--next-to=id:{int(src_win.id)}")
        if keep_focus:
            launch_args.append("--keep-focus")

        opts, _ = launch_mod.parse_launch_args(launch_args)
        cmd = make_pane_cmd(find_hc_binary(), hc_id, is_task=is_task)
        win = launch_mod.launch(
            self.boss,
            opts,
            cmd,
            target_tab=target_tab,
            force_target_tab=(not is_tab) and (target_tab is not None),
            use_launch_wrapper=False,
        )
        if win is not None:
            self.bind(win, key, hc_id)
            default_title, initial_title = term_window_titles(
                term, fallback=title or key.display
            )
            self.apply_default_title(win, default_title, initial_title=initial_title)
        return win
