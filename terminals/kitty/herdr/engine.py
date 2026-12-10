from __future__ import annotations

import importlib
import os
import secrets
import threading
import time
import weakref
from contextlib import contextmanager, suppress
from typing import TYPE_CHECKING, Any

from .common import (
    HOME,
    LABEL_KITTY_SESSION,
    RECOVERABLE_ERRORS,
    USER_VAR_HC_ACTION,
    USER_VAR_HC_ID,
    USER_VAR_HC_SESSION,
    WRAPPER_TITLES,
    SessionKey,
    SessionSnapshot,
    TabSnap,
    WindowSnap,
    addr_machine,
    decode_hub_osc_value,
    encode_kitty_cmd,
    iter_tm_windows,
    kitty_fdt,
    listing_machine_states,
    listing_terms_by_addr,
    log_kitty_error,
    make_attach_exec_prefix,
    make_initial_snapshot,
    make_pane_cmd,
    make_single_tab_snap,
    pane_launch_args,
    parse_session_spec,
    random_session_name,
    term_cwd,
    term_is_restorable,
    term_is_task,
    term_label_session,
    term_session_name,
    term_window_titles,
    validate_machine_name,
    validate_session_name,
)
from .hub import HubWindowManager
from .hub_bridge import HubBridge
from .layout import build_or_create_session
from .recovery import RecoveryManager
from .rpc import HcEventSubscriber, HerdrClient, find_hc_binary
from .snapshot import build_status_snapshot
from .store import WorkspaceStore

if TYPE_CHECKING:
    import socket
    from collections.abc import Callable, Iterator, Sequence

__all__ = ["HerdrEngine", "build_status_snapshot", "get_engine"]

_HUB_FOCUS_REFRESH_MIN_INTERVAL_SECONDS = 0.25
_HUB_CLOSE_PIN_TTL_SECONDS = 0.35
_HUB_POST_CLOSE_GRACE_SECONDS = 0.15
_GIL_PUMP_KICK_SECONDS = 0.005
_GIL_PUMP_FAST_INTERVAL_SECONDS = 0.02
_GIL_PUMP_IDLE_INTERVAL_SECONDS = 0.25
_GIL_PUMP_FAST_YIELD_SECONDS = 0.002
_GIL_PUMP_IDLE_YIELD_SECONDS = 0.001
_GIL_PUMP_BURST_SECONDS = 0.3

_engines: weakref.WeakKeyDictionary[Any, HerdrEngine] = weakref.WeakKeyDictionary()


class HerdrEngine:
    """Core coordinator for Kitty watcher hooks, window binding, and session lifecycle."""

    def __init__(
        self,
        boss: Any,
        *,
        client: HerdrClient | None = None,
        store: WorkspaceStore | None = None,
        subscriber: HcEventSubscriber | None = None,
        hub: HubWindowManager | None = None,
    ) -> None:
        self.boss = boss
        self.client = client or HerdrClient()
        self.store = store or WorkspaceStore(self.client)
        self.subscriber = subscriber or HcEventSubscriber(
            self.client,
            on_wake=self._wake_main_loop,
            is_hub_visible=self.is_hub_visible,
            has_pending_recovery=self.has_pending_recovery,
        )

        self._started = False
        self._shutting_down = False
        self._startup_session_claimed = False
        self._pending_startup_restore: tuple[int, SessionKey] | None = None

        self._pending_tags: dict[int, tuple[SessionKey, str, bool, str, str]] = {}
        self._pending_flush_timer: int | None = None
        self._detaching_tms: weakref.WeakSet[Any] = weakref.WeakSet()
        self._window_cwds: dict[int, str] = {}
        self._last_session_os_wid: int | None = None
        self._hub_keep_open_depth = 0
        self._hub_close_pins: dict[int, tuple[int, set[int], float]] = {}
        self.hub = hub or HubWindowManager(boss, on_hidden=self._notify_hub_hidden)

        self._recovery = RecoveryManager(self)
        self._hub_bridge = HubBridge(self)

        self._wake_lock = threading.Lock()
        self._wake_sock: socket.socket | None = None
        self._wake_frame = encode_kitty_cmd(
            "action", {"action": "kitten launch_wrapper.py engine-tick"}
        )

        self._gil_pump_timer: int | None = None
        self._gil_pump_delay = float("inf")
        self._gil_burst_until = 0.0

    # --- Wake peer & GIL pump ---

    def _start_wake_peer(self) -> None:
        if self._wake_sock is not None:
            return
        try:
            sock = self.boss.add_fd_based_remote_control()
            os.set_inheritable(sock.fileno(), False)
        except RECOVERABLE_ERRORS as exc:
            log_kitty_error(f"herdr wake peer init failed: {exc}")
            return
        self._wake_sock = sock

    def _stop_wake_peer(self) -> None:
        with self._wake_lock:
            sock = self._wake_sock
            self._wake_sock = None
        if sock is not None:
            with suppress(OSError):
                sock.close()

    def _wake_main_loop(self) -> None:
        if self._shutting_down:
            return
        with self._wake_lock:
            sock = self._wake_sock
            if sock is None:
                return
            try:
                sock.sendall(self._wake_frame)
            except OSError as exc:
                log_kitty_error(f"herdr wake failed: {exc}")

    def _needs_fast_gil_pump(self) -> bool:
        if self._shutting_down:
            return False
        if (
            self.client.in_flight > 0
            or self._hub_bridge.is_busy()
            or self._recovery.is_busy()
            or self.is_hub_visible()
            or self.has_pending_recovery()
        ):
            return True
        return time.monotonic() < self._gil_burst_until

    def _kick_gil_pump(self, delay: float = _GIL_PUMP_KICK_SECONDS) -> None:
        if self._shutting_down:
            return
        self._gil_burst_until = max(
            self._gil_burst_until, time.monotonic() + _GIL_PUMP_BURST_SECONDS
        )
        if self._gil_pump_timer is not None and self._gil_pump_delay <= delay:
            return
        self._schedule_gil_pump(delay)

    def _schedule_gil_pump(self, delay: float) -> None:
        if self._shutting_down:
            return
        with suppress(ImportError, RuntimeError):
            fdt = kitty_fdt()
            self._cancel_timer(self._gil_pump_timer)
            self._gil_pump_delay = delay
            self._gil_pump_timer = int(
                fdt.add_timer(self._on_gil_pump_tick, delay, False)
            )

    def _on_gil_pump_tick(self, _timer_id: int | None = None) -> None:
        self._gil_pump_timer = None
        self._gil_pump_delay = float("inf")
        if self._shutting_down:
            return
        fast_before = self._needs_fast_gil_pump()
        # Kitty's C main loop holds the Python GIL while blocked in poll(), so
        # briefly releasing it lets hc event, autosave, and worker threads run.
        time.sleep(
            _GIL_PUMP_FAST_YIELD_SECONDS
            if fast_before
            else _GIL_PUMP_IDLE_YIELD_SECONDS
        )
        if self._shutting_down:
            return
        next_delay = (
            _GIL_PUMP_FAST_INTERVAL_SECONDS
            if self._needs_fast_gil_pump()
            else _GIL_PUMP_IDLE_INTERVAL_SECONDS
        )
        self._schedule_gil_pump(next_delay)

    def _schedule_timer(
        self, interval: float, callback: Callable[[int | None], None]
    ) -> int | None:
        try:
            return int(kitty_fdt().add_timer(callback, interval, False))
        except (ImportError, RuntimeError):
            callback(None)
            return None

    def _cancel_timer(self, timer_id: int | None) -> None:
        if timer_id is not None:
            with suppress(ImportError, RuntimeError):
                kitty_fdt().remove_timer(timer_id)

    def _cancel_timer_attr(self, *attrs: str) -> None:
        for attr in attrs:
            self._cancel_timer(getattr(self, attr))
            setattr(self, attr, None)

    # --- Boot & watcher hooks ---

    def on_load(self, _data: dict[str, Any]) -> None:
        if not self._started:
            self._started = True
            self._start_wake_peer()
            self.subscriber.start()
            self._kick_gil_pump()
            self._schedule_timer(0.0, self._on_initial_boot)

    def _on_initial_boot(self, _timer_id: int | None = None) -> None:
        if self._shutting_down:
            return
        self.flush_pending_tags()
        if self._pending_startup_restore is not None:
            placeholder_wid, key = self._pending_startup_restore
            self._pending_startup_restore = None
            try:
                self._restore_startup_session(placeholder_wid, key)
            except RECOVERABLE_ERRORS as exc:
                self.boss.show_error(f"herdr-core (restore {key.display})", str(exc))
        if (
            not self._hub_bridge.has_cached_snapshot()
            and not self._hub_bridge.is_push_in_flight()
        ):
            self.push_hub_snapshot()

    def on_cwd_change(self, window: Any, data: dict[str, Any]) -> None:
        if cwd := str(data.get("cwd") or ""):
            self._window_cwds[int(window.id)] = cwd

    def on_focus_change(self, window: Any, data: dict[str, Any]) -> None:
        focused = bool(data.get("focused"))
        if self.is_peek_window(window):
            return
        if self.is_hub_window(window):
            if (
                focused
                and not self._hub_bridge.is_push_in_flight()
                and time.monotonic() - self._hub_bridge.last_push_at
                > _HUB_FOCUS_REFRESH_MIN_INTERVAL_SECONDS
            ):
                self.push_hub_snapshot()
            return
        if not focused or not window.is_focused:
            return
        tm = self._window_tm(window)
        if tm is not None and tm.active_window is not window:
            return
        # Clicking or focusing a pane behind a floating Hub or Peek dismisses it cleanly.
        os_wid = int(window.os_window_id)
        if self._hub_keep_open_depth > 0 or self._restore_pinned_hub(os_wid):
            return
        self.hub.hide_in_os_window(os_wid)
        self.hub.close_peek_in_os_window(os_wid)
        key, _ = self._ensure_window_bound(window)
        if key is not None or self.tm_session_key(tm) is not None:
            self.note_last_session_os_window(os_wid)

    def on_resize(self, window: Any, _data: dict[str, Any]) -> None:
        if self.is_float_window(window):
            return
        if self.window_hc_id(window):
            self.schedule_autosave(
                self.boss.os_window_map.get(window.os_window_id), reset=True
            )

    def on_tab_bar_dirty(self, window: Any, data: dict[str, Any]) -> None:
        tm = data.get("tab_manager") or self._window_tm(window)
        if self.tm_session_key(tm) is not None:
            self.schedule_autosave(tm, reset=False)

    def on_set_user_var(self, window: Any, data: dict[str, Any]) -> None:
        key = str(data.get("key") or "")
        if key == USER_VAR_HC_SESSION and not self.is_hub_window(window):
            if (tm := self._window_tm(window)) is not None:
                tm.mark_tab_bar_dirty()
            return
        if key != USER_VAR_HC_ACTION or not self.is_hub_window(window):
            return
        with suppress(AttributeError):
            window.user_vars.pop(USER_VAR_HC_ACTION, None)
        raw = data.get("value")
        if not isinstance(raw, str) or not raw:
            return
        try:
            payload = decode_hub_osc_value(raw)
        except (TypeError, ValueError) as exc:
            log_kitty_error(f"herdr invalid hub OSC payload: {exc}")
            return
        self._hub_bridge.handle_hub_osc(window, payload)

    def on_close(self, window: Any, data: dict[str, Any]) -> None:
        if self.is_peek_window(window):
            return
        wid = int(window.id)
        win_key, hc_id = self._ensure_window_bound(window)
        self._window_cwds.pop(wid, None)

        if self.is_hub_window(window):
            self._hub_close_pins.pop(int(window.os_window_id), None)
            self._hub_bridge.discard_ready_wid(wid)
            return

        self._on_pinned_window_closed(int(window.os_window_id), wid)

        tm = self._window_tm(window)
        if tm is None or tm in self._detaching_tms:
            return

        key = win_key or self.tm_session_key(tm)
        if key is None:
            return

        reason = data.get("reason")
        cause = data.get("cause")
        if reason in ("os_window", "quit"):
            self._detaching_tms.add(tm)
            self.forget_os_window(int(window.os_window_id))
            self._recovery.clear_session_recovery(key)
            try:
                self.save_on_detach(tm, key)
            except RECOVERABLE_ERRORS as exc:
                log_kitty_error(f"herdr on_close save failed: {exc}")
            if self.is_hub_visible():
                self.schedule_hub_push()
            return

        if reason == "window" and hc_id:
            other_hc_windows = any(
                w is not window and not self.is_float_window(w) and self.window_hc_id(w)
                for w in iter_tm_windows(tm)
            )
            if cause == "program_exit" and self._recovery.is_stream_loss(key, hc_id):
                # Preserve pre-drop layout untouched so recovery can reattach or reopen cleanly.
                self._recovery.record_stream_drop(
                    tm, key, hc_id, has_other_windows=other_hc_windows
                )
                if self.is_hub_visible():
                    self.schedule_hub_push()
                return

            if cause == "closed":
                try:
                    self.client.terminal_kill(hc_id, remove=True)
                except RECOVERABLE_ERRORS as exc:
                    log_kitty_error(f"herdr on_close kill failed for {hc_id}: {exc}")
                self._recovery.discard_dropped_pane(key, hc_id)

            if other_hc_windows:
                self.schedule_autosave(tm, key_hint=key, reset=True)
            else:
                self._recovery.cancel_autosave_timer(tm)
                self.forget_os_window(int(window.os_window_id))
                self._recovery.clear_session_recovery(key)
                try:
                    self.drop_snapshot_sync(key)
                except RECOVERABLE_ERRORS as exc:
                    log_kitty_error(
                        f"herdr on_close drop failed for {key.display}: {exc}"
                    )
            if self.is_hub_visible():
                self.schedule_hub_push()

    def on_quit(self, _window: Any, data: dict[str, Any]) -> None:
        if not data.get("confirmed"):
            return
        to_save: list[tuple[Any, SessionKey]] = []
        for tm in list(self.boss.all_tab_managers):
            if tm in self._detaching_tms:
                continue
            key = self.tm_session_key(tm)
            if key is None:
                continue
            self._detaching_tms.add(tm)
            to_save.append((tm, key))
        last_wid = self._last_session_os_wid
        to_save.sort(key=lambda pair: 1 if int(pair[0].os_window_id) == last_wid else 0)
        base_ms = int(time.time() * 1000)
        for idx, (tm, key) in enumerate(to_save):
            with suppress(*RECOVERABLE_ERRORS):
                self.save_on_detach(tm, key, updated_ms=base_ms + idx)
        self.shutdown()

    def engine_tick(self) -> None:
        self.flush_pending_tags()
        for addr in self.subscriber.drain_bells():
            self._trigger_urgent_bell(addr)
        self._recovery.process_recovery()
        hub_dirty = self.subscriber.consume_hub_dirty()
        if self._hub_bridge.consume_immediate_push():
            self.push_hub_snapshot()
        elif hub_dirty and self.is_hub_visible():
            self.schedule_hub_push()
        self._kick_gil_pump()

    def shutdown(self) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
        self._cancel_timer_attr("_pending_flush_timer", "_gil_pump_timer")
        self._gil_pump_delay = float("inf")
        self._stop_wake_peer()
        self.subscriber.stop()
        self._recovery.shutdown()
        self._hub_bridge.shutdown()
        self.client.close()

    # --- Window binding & Kitty helpers ---

    @staticmethod
    def _apply_window_default_title(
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

    def _bind_window(self, window: Any, key: SessionKey, address: str) -> None:
        uv = window.user_vars
        if uv.get(USER_VAR_HC_SESSION) != key.display:
            window.set_user_var(USER_VAR_HC_SESSION, key.display)
        if uv.get(USER_VAR_HC_ID) != address:
            window.set_user_var(USER_VAR_HC_ID, address)

    def _apply_pending_tag(self, window: Any) -> tuple[SessionKey, str]:
        key, addr, is_os_window, default_title, initial_title = self._pending_tags.pop(
            int(window.id)
        )
        self._bind_window(window, key, addr)
        self._apply_window_default_title(
            window, default_title, initial_title=initial_title
        )
        if is_os_window:
            os_wid = int(window.os_window_id)
            self.note_last_session_os_window(os_wid)
            self._focus_and_hide_hub(os_wid)
        tm = self.boss.os_window_map.get(window.os_window_id)
        if tm is not None:
            self.schedule_autosave(tm, key_hint=key)
        return key, addr

    def _ensure_window_bound(self, window: Any) -> tuple[SessionKey | None, str | None]:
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
            self._pending_flush_timer = self._schedule_timer(
                0.0, self._on_flush_pending_timer
            )

    def _on_flush_pending_timer(self, _timer_id: int | None = None) -> None:
        self._pending_flush_timer = None
        self.flush_pending_tags()

    def flush_pending_tags(self) -> None:
        for wid in list(self._pending_tags):
            if (win := self.boss.window_id_map.get(wid)) is not None:
                self._apply_pending_tag(win)

    def window_hc_id(self, window: Any) -> str | None:
        _, addr = self._ensure_window_bound(window)
        return addr

    def window_session_key(self, window: Any) -> SessionKey | None:
        key, _ = self._ensure_window_bound(window)
        return key

    def window_screen_size(self, window: Any) -> tuple[int, int] | None:
        if window is None or window.screen is None:
            return None
        return (
            max(20, int(window.screen.columns)),
            max(5, int(window.screen.lines)),
        )

    def _iter_all_windows(self) -> Iterator[Any]:
        for tm in self.boss.all_tab_managers:
            yield from iter_tm_windows(tm)

    def _iter_session_tms(self) -> Iterator[tuple[Any, SessionKey]]:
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

    def is_hub_window(self, window: Any) -> bool:
        return self.hub.is_hub_window(window)

    def is_peek_window(self, window: Any) -> bool:
        return self.hub.is_peek_window(window)

    def is_float_window(self, window: Any) -> bool:
        return self.hub.is_float_window(window)

    def is_hub_visible(self) -> bool:
        return self.hub.is_any_hub_visible()

    def tm_session_key(self, tm: Any) -> SessionKey | None:
        if tm is None or tm in self._detaching_tms:
            return None
        for w in iter_tm_windows(tm):
            if self.is_float_window(w):
                continue
            if (key := self.window_session_key(w)) is not None:
                return key
        return None

    def _window_tm(self, window: Any) -> Any:
        if (tm := self.boss.os_window_map.get(window.os_window_id)) is not None:
            return tm
        # boss.on_os_window_closed pops os_window_map before calling tm.destroy().
        tab = window.tabref()
        return tab.tab_manager_ref() if tab is not None else None

    def _find_open_session_tm(self, key: SessionKey) -> Any:
        return next(
            (tm for tm in self.boss.all_tab_managers if self.tm_session_key(tm) == key),
            None,
        )

    def _open_session_keys(self) -> set[SessionKey]:
        return {
            key
            for tm in self.boss.all_tab_managers
            if (key := self.tm_session_key(tm)) is not None
        }

    def _find_window_by_hc_id(self, hc_id: str) -> Any:
        return next(
            (
                w
                for w in self._iter_all_windows()
                if not self.is_float_window(w) and self.window_hc_id(w) == hc_id
            ),
            None,
        )

    def _is_window_focused(self, window: Any) -> bool:
        if window is None or self.boss.active_window is not window:
            return False
        with suppress(ImportError, RuntimeError):
            return int(kitty_fdt().current_focused_os_window_id()) == int(
                window.os_window_id
            )
        return bool(window.is_focused)

    def note_last_session_os_window(self, os_window_id: int) -> None:
        self._last_session_os_wid = os_window_id

    def forget_os_window(self, os_window_id: int) -> None:
        if self._last_session_os_wid == os_window_id:
            self._last_session_os_wid = None

    def _find_last_session_tm(self) -> Any:
        return next((tm for tm, _ in self._iter_session_tms()), None)

    def _find_last_session_os_window_id(self) -> int | None:
        tm = self._find_last_session_tm()
        return int(tm.os_window_id) if tm is not None else None

    def _attention_os_window_id(self) -> int:
        if (os_wid := self._find_last_session_os_window_id()) is not None:
            return os_wid
        tm = self.boss.active_tab_manager
        return int(tm.os_window_id) if tm is not None else 0

    def _trigger_urgent_bell(self, addr: str) -> None:
        win = self._find_window_by_hc_id(addr)
        if win is not None:
            if self._is_window_focused(win):
                return
            win.on_bell()
            target_os_wid = int(win.os_window_id)
        else:
            target_os_wid = self._attention_os_window_id()
        self.boss.ring_bell_if_allowed(target_os_wid)
        if target_os_wid:
            with suppress(ImportError, RuntimeError):
                kitty_fdt().request_attention(target_os_wid)

    def _anchor_window_in_tm(self, tm: Any, window_id: int | None = None) -> Any:
        if window_id is not None:
            win = self.boss.window_id_map.get(window_id)
            if (
                win is not None
                and not self.is_float_window(win)
                and int(win.os_window_id) == int(tm.os_window_id)
            ):
                return win
        if (
            (active_tab := tm.active_tab) is not None
            and (main_win := active_tab.windows.active_main_window) is not None
            and not self.is_float_window(main_win)
        ):
            return main_win
        if (anchor := tm.active_window) is not None and not self.is_float_window(
            anchor
        ):
            return anchor
        for tab in tm.tabs:
            tab_active = tab.active_window
            if tab_active is not None and not self.is_float_window(tab_active):
                return tab_active
            for w in tab:
                if not self.is_float_window(w):
                    return w
        return None

    def _snapshot_tab_manager(self, tm: Any) -> SessionSnapshot:
        tabs_data: list[TabSnap] = []
        active_tab = tm.active_tab
        active_tab_index = 0

        for tab in tm.tabs:
            windows_data: list[WindowSnap] = []
            active_window = tab.windows.active_main_window or tab.active_window
            active_hc_id: str | None = None

            for w in tab:
                if self.is_float_window(w):
                    continue
                hc_id = self.window_hc_id(w)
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

    def pick_new_session_key(self, machine: str | None) -> SessionKey:
        used: set[str] = {
            k.name for k in self._open_session_keys() if k.machine == machine
        }
        with suppress(*RECOVERABLE_ERRORS):
            for addr, term in self.client.terminals_by_addr(
                include_finished=True
            ).items():
                if addr_machine(addr) == machine and (
                    sname := term_label_session(term)
                ):
                    used.add(sname)
        for _ in range(32):
            cand = random_session_name()
            if cand not in used:
                return SessionKey(machine, cand)
        return SessionKey(machine, f"{random_session_name()}-{secrets.token_hex(2)}")

    def _hc_terminal_cwd(self, hc_id: str) -> str | None:
        with suppress(*RECOVERABLE_ERRORS):
            info = self.client.terminal_get(
                hc_id, timeout=HerdrClient.REMOTE_CWD_TIMEOUT
            )
            return term_cwd(info) or None
        return None

    def resolve_window_cwd(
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
                    (hc_id := self.window_hc_id(window))
                    and addr_machine(hc_id) is None
                    and (hc_cwd := self._hc_terminal_cwd(hc_id))
                    and os.path.isdir(hc_cwd)
                ):
                    return hc_cwd
                if (child_cwd := window.cwd_of_child) and os.path.isdir(child_cwd):
                    return child_cwd
            if fallback_cwd and os.path.isdir(fallback_cwd):
                return fallback_cwd
            return HOME

        hc_id = self.window_hc_id(window) if window is not None else None
        if hc_id and addr_machine(hc_id) == target_machine:
            return self._hc_terminal_cwd(hc_id)
        return None

    # --- Startup restore ---

    def _pick_recent_detached_session_info(
        self,
    ) -> tuple[SessionKey, SessionSnapshot | None, dict[str, dict[str, Any]]] | None:
        try:
            listing = self.client.terminal_list(include_finished=True)
        except RECOVERABLE_ERRORS:
            return None

        machine_states = listing_machine_states(listing)
        terms_by_addr = listing_terms_by_addr(listing)

        candidates: dict[SessionKey, int] = {}
        for addr, term in terms_by_addr.items():
            machine = addr_machine(addr)
            if (
                machine is not None
                and machine_states.get(machine, "connected") != "connected"
            ):
                continue
            if not term_is_restorable(term):
                continue
            if not (sess_name := term_session_name(addr, terms_by_addr)):
                continue
            key = SessionKey(machine, sess_name)
            fallback_ms = candidates.get(key, 0)
            for ts_key in ("status_ms", "finished_ms", "created_ms"):
                raw_ts = term.get(ts_key)
                if isinstance(raw_ts, (int, float)):
                    fallback_ms = max(fallback_ms, int(raw_ts))
            candidates[key] = fallback_ms

        if not candidates:
            return None

        snaps_by_machine: dict[str | None, dict[str, SessionSnapshot]] = {}
        for machine in {k.machine for k in candidates}:
            try:
                snaps_by_machine[machine] = self.store.get_all_snapshots(on=machine)
            except RECOVERABLE_ERRORS:
                snaps_by_machine[machine] = {}

        def _rank(key: SessionKey) -> tuple[int, int, str]:
            snap = snaps_by_machine.get(key.machine, {}).get(key.name)
            updated_ms = int(snap.get("updated_ms") or 0) if snap is not None else 0
            return (updated_ms, candidates[key], key.display)

        best = max(candidates, key=_rank)
        return (
            best,
            snaps_by_machine.get(best.machine, {}).get(best.name),
            terms_by_addr,
        )

    @staticmethod
    def _single_shell_pane_for_session(
        key: SessionKey,
        snapshot: SessionSnapshot | None,
        terms_by_addr: dict[str, dict[str, Any]],
    ) -> tuple[str, dict[str, Any]] | None:
        session_terms = [
            (addr, info)
            for addr, info in terms_by_addr.items()
            if addr_machine(addr) == key.machine
            and term_is_restorable(info)
            and term_session_name(addr, terms_by_addr) == key.name
        ]
        if len(session_terms) != 1:
            return None
        addr, term = session_terms[0]
        if term_is_task(term):
            return None
        if snapshot is not None:
            for tab in snapshot["tabs"]:
                if any(w["hc_id"] == addr for w in tab["windows"]) and tab["title"]:
                    return None
        return addr, term

    def claim_startup_attach(self, window_id: int) -> list[str] | None:
        if self._startup_session_claimed or self.boss.os_window_map:
            return None
        self._startup_session_claimed = True
        picked = self._pick_recent_detached_session_info()
        if picked is None:
            return None
        key, snapshot, terms_by_addr = picked
        if (
            single := self._single_shell_pane_for_session(key, snapshot, terms_by_addr)
        ) is not None:
            addr, term = single
            default_title, initial_title = term_window_titles(
                term, fallback=key.display
            )
            self.register_pending_tag(
                window_id,
                key,
                addr,
                is_os_window=True,
                default_title=default_title,
                initial_title=initial_title,
            )
            return make_attach_exec_prefix(find_hc_binary(), addr)
        self._pending_startup_restore = (window_id, key)
        return ["/bin/sh", "-c", 'sleep 5; exec "$@"', "herdr-boot"]

    def _apply_session_window_titles(
        self,
        tm: Any,
        key: SessionKey,
        pane_titles: dict[str, tuple[str, str]],
    ) -> None:
        for win in iter_tm_windows(tm):
            if hc_id := self.window_hc_id(win):
                default_title, initial_title = pane_titles.get(
                    hc_id, (key.display, key.display)
                )
                self._apply_window_default_title(
                    win, default_title, initial_title=initial_title
                )

    def _restore_startup_session(self, placeholder_wid: int, key: SessionKey) -> None:
        placeholder_win = self.boss.window_id_map.get(placeholder_wid)
        tm = self._window_tm(placeholder_win) if placeholder_win is not None else None
        if placeholder_win is None or tm is None:
            self.open_session(key, hide_hub=False)
            return
        pane_titles: dict[str, tuple[str, str]] = {}
        session = build_or_create_session(
            self.store,
            key,
            pane_titles=pane_titles,
        )
        tm.add_tabs_from_session(session)
        self._apply_session_window_titles(tm, key, pane_titles)
        self.note_last_session_os_window(int(tm.os_window_id))
        self.boss.mark_window_for_close(placeholder_win)

    # --- Hub focus pin & host migration ---

    @contextmanager
    def _keep_hub_open(self) -> Iterator[None]:
        self._hub_keep_open_depth += 1
        try:
            yield
        finally:
            self._hub_keep_open_depth -= 1

    def _resolve_visible_hub(self, hub_window_id: int | None = None) -> tuple[Any, Any]:
        if (
            hub_window_id is not None
            and (win := self.boss.window_id_map.get(hub_window_id)) is not None
            and self.is_hub_window(win)
            and self.hub.is_float_visible(win)
        ):
            return win, self._window_tm(win)
        for tm in self.boss.all_tab_managers:
            if (win := self.hub.find_float_in_tm(tm)) is not None and (
                self.hub.is_float_visible(win)
            ):
                return win, tm
        return None, None

    def _pin_hub_os_window(
        self,
        os_wid: int,
        hub_wid: int,
        pending_wids: set[int] | None = None,
        *,
        ttl: float = _HUB_CLOSE_PIN_TTL_SECONDS,
    ) -> None:
        deadline = time.monotonic() + ttl
        existing = self._hub_close_pins.get(os_wid)
        merged = set(pending_wids or ())
        if existing is not None and existing[0] == hub_wid:
            merged |= existing[1]
            deadline = max(deadline, existing[2])
        self._hub_close_pins[os_wid] = (hub_wid, merged, deadline)

    def _restore_pinned_hub(self, os_wid: int) -> bool:
        pin = self._hub_close_pins.get(os_wid)
        if pin is None:
            return False
        hub_wid, _, deadline = pin
        if time.monotonic() > deadline:
            self._hub_close_pins.pop(os_wid, None)
            return False
        hub_win = self.boss.window_id_map.get(hub_wid)
        if hub_win is None or not self.hub.is_float_visible(hub_win):
            self._hub_close_pins.pop(os_wid, None)
            return False
        with self._keep_hub_open():
            self.boss.set_active_window(hub_wid, switch_os_window_if_needed=False)
        return True

    def _on_pinned_window_closed(self, os_wid: int, wid: int) -> None:
        pin = self._hub_close_pins.get(os_wid)
        if pin is None:
            return
        hub_wid, pending_wids, deadline = pin
        pending_wids.discard(wid)
        if pending_wids:
            return
        self._hub_close_pins[os_wid] = (
            hub_wid,
            pending_wids,
            min(deadline, time.monotonic() + _HUB_POST_CLOSE_GRACE_SECONDS),
        )
        hub_win = self.boss.window_id_map.get(hub_wid)
        hub_tm = self._window_tm(hub_win) if hub_win is not None else None
        if (
            hub_win is not None
            and hub_tm is not None
            and hub_tm.active_window is not hub_win
            and self.hub.is_float_visible(hub_win)
        ):
            with self._keep_hub_open():
                self.boss.set_active_window(hub_wid, switch_os_window_if_needed=False)

    def _find_or_open_replacement_hub_tm(
        self, closing_tm: Any, closing_key: SessionKey | None
    ) -> Any:
        for tm, _ in self._iter_session_tms():
            if tm is not closing_tm:
                return tm
        listing = self.client.terminal_list(include_finished=True)
        terms_by_addr = listing_terms_by_addr(listing)
        machines = listing_machine_states(listing)
        candidates: list[SessionKey] = []
        seen: set[SessionKey] = set()
        for addr, info in terms_by_addr.items():
            if not term_is_restorable(info):
                continue
            sname = term_session_name(addr, terms_by_addr)
            if not sname:
                continue
            m = addr_machine(addr)
            if m is not None and machines.get(m, "connected") != "connected":
                continue
            cand = SessionKey(m, sname)
            if cand == closing_key or cand in seen:
                continue
            seen.add(cand)
            candidates.append(cand)
        if not candidates:
            return None
        candidates.sort(key=lambda k: (0 if k.machine is None else 1, k.display))
        with self._keep_hub_open():
            new_os_wid = self.open_session(candidates[0], hide_hub=False)
        return self.boss.os_window_map.get(new_os_wid)

    def _prepare_hub_host_replacement(
        self,
        closing_tm: Any,
        closing_key: SessionKey | None,
        *,
        hub_window_id: int | None,
        block_msg: str,
    ) -> tuple[Any, str] | None:
        _, hub_tm = self._resolve_visible_hub(hub_window_id)
        if hub_tm is None or hub_tm is not closing_tm:
            return None
        view = self.hub.view_for_os_window(int(closing_tm.os_window_id))
        replacement_tm = self._find_or_open_replacement_hub_tm(closing_tm, closing_key)
        if replacement_tm is None:
            raise ValueError(block_msg)
        return replacement_tm, view

    def _migrate_hub_to_tm(self, target_tm: Any, *, view: str) -> tuple[Any, str]:
        target_os_wid = int(target_tm.os_window_id)
        self.note_last_session_os_window(target_os_wid)
        with self._keep_hub_open():
            new_hub_win, _ = self.hub.show_in_tm(target_tm, view=view)
        if new_hub_win is not None:
            self._pin_hub_os_window(target_os_wid, int(new_hub_win.id))
        return new_hub_win, view

    # --- Session & pane operations ---

    def _focus_and_hide_hub(self, target_os_wid: int) -> None:
        self.hub.focus_session_and_hide_hub(target_os_wid)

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
        )
        if win is not None:
            self._bind_window(win, key, hc_id)
            default_title, initial_title = term_window_titles(
                term, fallback=title or key.display
            )
            self._apply_window_default_title(
                win, default_title, initial_title=initial_title
            )
        return win

    def create_session(self, key: SessionKey) -> str:
        if key in self._open_session_keys():
            raise ValueError(f"Session {key.display!r} already exists.")
        all_terms = self.client.terminals_by_addr(include_finished=True)
        if any(
            addr_machine(a) == key.machine
            and term_is_restorable(info)
            and term_session_name(a, all_terms) == key.name
            for a, info in all_terms.items()
        ):
            raise ValueError(f"Session {key.display!r} already exists.")
        created = self.client.terminal_run(
            on=key.machine,
            labels={LABEL_KITTY_SESSION: key.name},
            keep=True,
            rm=True,
        )
        addr = str(created["address"])
        snap = make_initial_snapshot(addr, updated_ms=int(time.time() * 1000))
        self._recovery.run_store_sync(
            (key,), lambda: self.store.save_snapshot(key, snap, touch=True)
        )
        return addr

    def open_session(self, key: SessionKey, *, hide_hub: bool = True) -> int:
        existing_tm = self._find_open_session_tm(key)
        if existing_tm is not None:
            os_wid = int(existing_tm.os_window_id)
            self.note_last_session_os_window(os_wid)
            if hide_hub:
                self._focus_and_hide_hub(os_wid)
            return os_wid

        pane_titles: dict[str, tuple[str, str]] = {}
        session = build_or_create_session(
            self.store,
            key,
            pane_titles=pane_titles,
        )
        os_window_id = int(self.boss.add_os_window(session))
        if (tm := self.boss.os_window_map.get(os_window_id)) is not None:
            self._apply_session_window_titles(tm, key, pane_titles)
        self.note_last_session_os_window(os_window_id)
        if hide_hub:
            self._focus_and_hide_hub(os_window_id)
        return os_window_id

    def focus_window(self, window_id: int) -> None:
        self.hub.close_all_peeks()
        self.hub.hide_all_floats()
        os_wid = self.boss.set_active_window(
            window_id, switch_os_window_if_needed=False
        )
        if os_wid is not None:
            self.note_last_session_os_window(int(os_wid))
            self.boss.focus_os_window(int(os_wid))

    def _pick_session_for_machine(self, machine: str | None) -> SessionKey:
        for _, key in self._iter_session_tms():
            if key.machine == machine:
                return key
        return self.pick_new_session_key(machine)

    def _ensure_open_session_tm(self, key: SessionKey) -> Any:
        tm = self._find_open_session_tm(key)
        if tm is None:
            self.open_session(key, hide_hub=False)
            tm = self._find_open_session_tm(key)
        return tm

    def attach_hc(
        self,
        hc_id: str,
        *,
        session: str = "",
        is_task: bool = False,
        cwd: str | None = None,
        title: str | None = None,
    ) -> None:
        if session:
            key = parse_session_spec(session)
        else:
            key = self._pick_session_for_machine(addr_machine(hc_id))
            with suppress(*RECOVERABLE_ERRORS):
                self.client.terminal_label(hc_id, {LABEL_KITTY_SESSION: key.name})

        tm = self._ensure_open_session_tm(key)
        if tm is None:
            return
        for w in iter_tm_windows(tm):
            if self.window_hc_id(w) == hc_id:
                self.focus_window(int(w.id))
                return
        new_win = self._recovery.reattach_pane_in_tm(
            tm, key, hc_id, is_task=is_task, cwd=cwd, title=title
        )
        if new_win is not None:
            self.focus_window(int(new_win.id))
        else:
            os_wid = int(tm.os_window_id)
            self.note_last_session_os_window(os_wid)
            self._focus_and_hide_hub(os_wid)

    def _spawn_detached_tab(
        self,
        key: SessionKey,
        *,
        line: str | None = None,
        cwd: str | None = None,
    ) -> str:
        is_task = line is not None
        created = self.client.terminal_run(
            on=key.machine,
            line=line,
            cwd=cwd,
            labels={LABEL_KITTY_SESSION: key.name},
            keep=not is_task,
            rm=not is_task,
        )
        addr = str(created["address"])
        new_tab = make_single_tab_snap(addr, title=line[:40] if line else "")
        existing = self.store.get_snapshot(key)
        tabs: list[TabSnap] = list(existing["tabs"]) if existing is not None else []
        if not tabs:
            all_terms = self.client.terminals_by_addr(include_finished=True)
            prior = sorted(
                a
                for a, info in all_terms.items()
                if a != addr
                and addr_machine(a) == key.machine
                and term_is_restorable(info)
                and term_session_name(a, all_terms) == key.name
            )
            if prior:
                tabs.append(
                    {
                        "title": "",
                        "layout": "splits",
                        "enabled_layouts": ["splits", "stack"],
                        "layout_state": None,
                        "active_hc_id": prior[0],
                        "windows": [{"hc_id": a, "kitty_window_id": 0} for a in prior],
                    }
                )
        tabs.append(new_tab)
        updated: SessionSnapshot = {
            "active_tab_index": len(tabs) - 1,
            "tabs": tabs,
            "updated_ms": int(time.time() * 1000),
        }
        self._recovery.run_store_sync(
            (key,), lambda: self.store.save_snapshot(key, updated, touch=True)
        )
        self._hub_bridge.invalidate_detached_cache(key.machine)
        return addr

    def _spawn_in_session(
        self,
        key: SessionKey,
        *,
        line: str | None = None,
        location: str = "tab",
        window_id: int | None = None,
        cwd: str | None = None,
        hide_hub: bool = True,
        hub_window_id: int | None = None,
    ) -> Any:
        if location not in ("tab", "split", "vsplit", "hsplit"):
            raise ValueError(f"Unsupported pane location: {location!r}")
        tm = self._find_open_session_tm(key)
        if tm is None:
            if not hide_hub and location == "tab":
                return self._spawn_detached_tab(key, line=line, cwd=cwd)
            tm = self._ensure_open_session_tm(key)
            if tm is None:
                return None
        hub_win, hub_tm = (
            (None, None) if hide_hub else self._resolve_visible_hub(hub_window_id)
        )
        prev_tab = hub_tm.active_tab if (hub_tm is not None and hub_tm is tm) else None
        src_win = self._anchor_window_in_tm(tm, window_id)
        eff_cwd = (
            self.resolve_window_cwd(
                src_win, target_machine=key.machine, fallback_cwd=cwd
            )
            or cwd
        )
        is_task = line is not None
        created = self.client.terminal_run(
            on=key.machine,
            line=line,
            cwd=eff_cwd,
            labels={LABEL_KITTY_SESSION: key.name},
            size=self.window_screen_size(src_win),
            keep=not is_task,
            rm=not is_task,
        )
        created_addr = str(created["address"])
        if hide_hub:
            self.hub.hide_all_floats()
        with self._keep_hub_open():
            try:
                new_win = self.launch_hc_window(
                    key,
                    created_addr,
                    is_task=is_task,
                    cwd=eff_cwd,
                    location=location,
                    src_win=src_win,
                    title=line[:40] if line else None,
                    term=created,
                    keep_focus=not hide_hub,
                )
            except Exception:
                with suppress(*RECOVERABLE_ERRORS):
                    self.client.terminal_kill(created_addr)
                with suppress(*RECOVERABLE_ERRORS):
                    self.client.terminal_rm(created_addr)
                raise
            if new_win is not None:
                if hide_hub or tm is not hub_tm:
                    self.boss.set_active_window(
                        new_win.id, switch_os_window_if_needed=False
                    )
                self.schedule_autosave(tm, key_hint=key, reset=True)
            if not hide_hub and hub_win is not None and hub_tm is not None:
                if (
                    prev_tab is not None
                    and prev_tab in hub_tm.tabs
                    and hub_tm.active_tab is not prev_tab
                ):
                    hub_tm.set_active_tab(prev_tab)
                    hub_tm.sync_os_window_docks()
                self.boss.set_active_window(
                    hub_win.id, switch_os_window_if_needed=False
                )
                self._pin_hub_os_window(int(hub_tm.os_window_id), int(hub_win.id))
        os_wid = int(tm.os_window_id)
        if hide_hub:
            self.note_last_session_os_window(os_wid)
            self._focus_and_hide_hub(os_wid)
        return new_win

    def run_task_in_session(
        self,
        line: str,
        *,
        key: SessionKey | None = None,
        machine: str | None = None,
        cwd: str | None = None,
        hide_hub: bool = True,
        hub_window_id: int | None = None,
    ) -> Any:
        cmd_line = line.strip()
        if not cmd_line:
            raise ValueError("Command cannot be empty.")
        return self._spawn_in_session(
            key or self._pick_session_for_machine(machine),
            line=cmd_line,
            cwd=cwd,
            hide_hub=hide_hub,
            hub_window_id=hub_window_id,
        )

    def _switch_away_from_dying_hub_tab(
        self, hub_tm: Any, hub_win: Any, closed_wids: set[int]
    ) -> None:
        active_tab = hub_tm.active_tab
        if active_tab is None:
            return
        if any(
            not self.is_float_window(w)
            and int(w.id) not in closed_wids
            and self.window_hc_id(w) is not None
            for w in active_tab
        ):
            return
        surviving_tab = next(
            (
                t
                for t in hub_tm.tabs
                if t is not active_tab
                and any(
                    not self.is_float_window(w)
                    and int(w.id) not in closed_wids
                    and self.window_hc_id(w) is not None
                    for w in t
                )
            ),
            None,
        )
        if surviving_tab is not None:
            with self._keep_hub_open():
                hub_tm.set_active_tab(surviving_tab)
                hub_tm.sync_os_window_docks()
                self.boss.set_active_window(
                    hub_win.id, switch_os_window_if_needed=False
                )

    def remove_terminals(
        self, hc_ids: Sequence[str], *, hub_window_id: int | None = None
    ) -> tuple[Any, str] | None:
        unique_ids = list(dict.fromkeys(h for h in hc_ids if h))
        if not unique_ids:
            return None
        target_set = set(unique_ids)
        to_close: list[tuple[int, Any]] = []
        closed_wids: set[int] = set()
        closed_by_tm: dict[int, set[int]] = {}
        affected_tms: dict[int, tuple[Any, SessionKey]] = {}
        for tm in self.boss.all_tab_managers:
            if tm in self._detaching_tms:
                continue
            tm_key = self.tm_session_key(tm)
            os_wid = int(tm.os_window_id)
            for w in list(iter_tm_windows(tm)):
                if self.is_float_window(w):
                    continue
                if self.window_hc_id(w) in target_set:
                    wid = int(w.id)
                    to_close.append((os_wid, w))
                    closed_wids.add(wid)
                    closed_by_tm.setdefault(os_wid, set()).add(wid)
                    if tm_key is not None:
                        affected_tms[os_wid] = (tm, tm_key)

        remaining_by_tm = {
            os_wid: any(
                not self.is_float_window(w)
                and int(w.id) not in closed_wids
                and self.window_hc_id(w) is not None
                for w in iter_tm_windows(tm)
            )
            for os_wid, (tm, _) in affected_tms.items()
        }

        hub_win, hub_tm = self._resolve_visible_hub(hub_window_id)
        replacement: tuple[Any, str] | None = None
        if (
            hub_tm is not None
            and (hub_os_wid := int(hub_tm.os_window_id)) in affected_tms
        ):
            if not remaining_by_tm[hub_os_wid]:
                replacement = self._prepare_hub_host_replacement(
                    hub_tm,
                    affected_tms[hub_os_wid][1],
                    hub_window_id=hub_window_id,
                    block_msg="Cannot close the last pane of the only remaining session",
                )
            elif hub_win is not None:
                self._switch_away_from_dying_hub_tab(hub_tm, hub_win, closed_wids)
                self._pin_hub_os_window(
                    hub_os_wid, int(hub_win.id), closed_by_tm.get(hub_os_wid)
                )

        migrated = (
            self._migrate_hub_to_tm(replacement[0], view=replacement[1])
            if replacement is not None
            else None
        )

        closing_os_wids: set[int] = set()
        for os_wid, (tm, key) in affected_tms.items():
            if not remaining_by_tm[os_wid]:
                closing_os_wids.add(os_wid)
                self._detaching_tms.add(tm)
                self._recovery.cancel_autosave_timer(tm)
                self._recovery.clear_session_recovery(key)
                self._recovery.invalidate_saved_layout(key)
                self.forget_os_window(os_wid)
                with suppress(*RECOVERABLE_ERRORS):
                    self.drop_snapshot_sync(key)
                self.boss.mark_os_window_for_close(tm.os_window_id)
        for os_wid, w in to_close:
            if os_wid not in closing_os_wids:
                self.boss.mark_window_for_close(w)

        first_err: Exception | None = None
        for hc_id in unique_ids:
            self._hub_bridge.invalidate_detached_cache(addr_machine(hc_id))
            try:
                self.client.terminal_kill(hc_id, remove=True)
            except RECOVERABLE_ERRORS as exc:
                if first_err is None:
                    first_err = exc
        for os_wid, (tm, key) in affected_tms.items():
            if remaining_by_tm[os_wid]:
                self.schedule_autosave(tm, key_hint=key, reset=True)
        if first_err is not None:
            raise first_err
        return migrated

    def rename_session(self, old_key: SessionKey, new_name: str) -> SessionKey:
        new_key = SessionKey(old_key.machine, validate_session_name(new_name))
        if new_key == old_key:
            return old_key
        open_tm = self._find_open_session_tm(old_key)
        if open_tm is not None:
            self._recovery.cancel_autosave_timer(open_tm)
        open_keys = self._open_session_keys()
        self._recovery.run_store_sync(
            (old_key, new_key),
            lambda: self.store.rename(old_key, new_key.name, open_sessions=open_keys),
        )
        self._recovery.invalidate_saved_layout(old_key)
        if open_tm is not None:
            for w in iter_tm_windows(open_tm):
                if self.window_session_key(w) == old_key:
                    w.set_user_var(USER_VAR_HC_SESSION, new_key.display)
            self.save_on_detach(open_tm, new_key)
        return new_key

    def delete_session(
        self, key: SessionKey, *, hub_window_id: int | None = None
    ) -> tuple[Any, str] | None:
        open_tm = self._find_open_session_tm(key)
        replacement = (
            self._prepare_hub_host_replacement(
                open_tm,
                key,
                hub_window_id=hub_window_id,
                block_msg="Cannot delete the only remaining session",
            )
            if open_tm is not None
            else None
        )
        if open_tm is not None:
            self._detaching_tms.add(open_tm)
            self._recovery.cancel_autosave_timer(open_tm)
        self._recovery.clear_session_recovery(key)
        self._recovery.invalidate_saved_layout(key)
        try:
            self._recovery.run_store_sync((key,), lambda: self.store.delete(key))
        except BaseException:
            if open_tm is not None:
                self._detaching_tms.discard(open_tm)
            raise
        migrated = (
            self._migrate_hub_to_tm(replacement[0], view=replacement[1])
            if replacement is not None
            else None
        )
        if open_tm is not None:
            self.forget_os_window(int(open_tm.os_window_id))
            self.boss.mark_os_window_for_close(open_tm.os_window_id)
        return migrated

    def add_machine(self, target: str, *, name: str | None = None) -> dict[str, Any]:
        clean_target = target.strip()
        if not clean_target:
            raise ValueError("SSH target cannot be empty.")
        clean_name = validate_machine_name(name) if name else None
        res = self.client.machine_add(clean_target, name=clean_name)
        added = str((res or {}).get("name") or clean_name or "")
        if added:
            self._hub_bridge.invalidate_detached_cache(added)
        return res or {"name": added}

    def rename_machine(self, old_name: str, new_name: str) -> dict[str, Any]:
        old = old_name.strip()
        new = validate_machine_name(new_name)
        if not old or old == new:
            return {"name": old}
        res = self.client.machine_rename(old, new)
        actual = str((res or {}).get("name") or new)
        self._hub_bridge.invalidate_detached_cache(old)
        self._hub_bridge.invalidate_detached_cache(actual)
        old_sess_prefix = f"{old}:"
        old_hc_prefix = f"{old}/"
        for tm in list(self.boss.all_tab_managers):
            changed = False
            for w in iter_tm_windows(tm):
                sess = str(w.user_vars.get(USER_VAR_HC_SESSION) or "")
                if sess.startswith(old_sess_prefix):
                    w.set_user_var(
                        USER_VAR_HC_SESSION,
                        f"{actual}:{sess[len(old_sess_prefix) :]}",
                    )
                    changed = True
                hc_id = str(w.user_vars.get(USER_VAR_HC_ID) or "")
                if hc_id.startswith(old_hc_prefix):
                    w.set_user_var(
                        USER_VAR_HC_ID,
                        f"{actual}/{hc_id[len(old_hc_prefix) :]}",
                    )
                    changed = True
            if changed:
                with suppress(AttributeError, RuntimeError):
                    tm.mark_tab_bar_dirty()
        return res or {"name": actual}

    def remove_machine(self, machine: str) -> dict[str, Any]:
        name = machine.strip()
        if not name:
            raise ValueError("Machine name cannot be empty.")
        res = self.client.machine_rm(name)
        self._hub_bridge.invalidate_detached_cache(name)
        return res or {"removed": name}

    def run_task(self, target_window_id: int, argv: list[str]) -> None:
        location = "tab"
        cmd_parts: list[str] = []
        i = 0
        while i < len(argv):
            if not cmd_parts and argv[i] == "--location" and i + 1 < len(argv):
                location = argv[i + 1]
                i += 2
                continue
            cmd_parts.append(argv[i])
            i += 1

        src_win, tm = self.resolve_source(target_window_id)
        key = self.tm_session_key(tm)
        if key is None:
            self.boss.show_error(
                "herdr-core run",
                "Current Kitty OS window is not attached to a herdr-core session.",
            )
            return

        src_wid = int(src_win.id) if src_win is not None else None

        def _run_line(raw_line: str) -> None:
            if not (cmd_line := (raw_line or "").strip()):
                return
            try:
                self._spawn_in_session(
                    key,
                    line=cmd_line,
                    location=location,
                    window_id=src_wid,
                    hide_hub=False,
                )
            except RECOVERABLE_ERRORS as exc:
                self.boss.show_error("herdr-core (run)", str(exc))

        if cmd_parts:
            _run_line(" ".join(cmd_parts))
            return

        where = f" on {key.machine}" if key.machine else ""
        self.boss.get_line(
            f"Run command{where}:",
            _run_line,
            window=src_win,
            prompt=f"{key.machine}$ " if key.machine else "$ ",
            window_title=f"Run herdr-core command ({key.machine or 'local'})",
        )

    # --- Delegated Recovery & HubBridge facades ---

    def schedule_autosave(
        self,
        tm: Any,
        *,
        key_hint: SessionKey | None = None,
        reset: bool = True,
    ) -> None:
        self._recovery.schedule_autosave(tm, key_hint=key_hint, reset=reset)

    def save_on_detach(
        self, tm: Any, key: SessionKey, *, updated_ms: int | None = None
    ) -> None:
        self._recovery.save_on_detach(tm, key, updated_ms=updated_ms)

    def drop_snapshot_sync(self, key: SessionKey) -> None:
        self._recovery.drop_snapshot_sync(key)

    def has_pending_recovery(self) -> bool:
        return self._recovery.has_pending_recovery()

    def toggle_hub(
        self,
        *,
        toggle: bool = False,
        view: str | None = None,
        source_window_id: int | None = None,
    ) -> None:
        self._hub_bridge.toggle_hub(
            toggle=toggle, view=view, source_window_id=source_window_id
        )

    def schedule_hub_push(self) -> None:
        self._hub_bridge.schedule_hub_push()

    def push_hub_snapshot(
        self,
        *,
        shown: bool = False,
        view: str | None = None,
        target_wid: int | None = None,
        sync: bool = False,
    ) -> None:
        self._hub_bridge.push_hub_snapshot(
            shown=shown, view=view, target_wid=target_wid, sync=sync
        )

    def _notify_hub_hidden(self, hub_win: Any) -> None:
        if hub_win is not None:
            self._hub_close_pins.pop(int(hub_win.os_window_id), None)
        self._hub_bridge.notify_hub_hidden(hub_win)


def get_engine(boss: Any) -> HerdrEngine:
    engine = _engines.get(boss)
    if engine is None:
        engine = HerdrEngine(boss)
        _engines[boss] = engine
    return engine
