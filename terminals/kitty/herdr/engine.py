from __future__ import annotations

import time
import weakref
from contextlib import suppress
from typing import Any

from .bar import BarBridge
from .common import (
    RECOVERABLE_ERRORS,
    USER_VAR_HC_ACTION,
    USER_VAR_HC_SESSION,
    SessionKey,
    decode_hub_osc_value,
    iter_tm_windows,
    kitty_fdt,
    log_kitty_error,
    schedule_kitty_timer,
)
from .hub import HubHostController, HubWindowManager
from .hub_bridge import HubBridge
from .recovery import RecoveryManager
from .remote_file import RemoteFileController
from .rpc import HcEventSubscriber, HerdrClient
from .sessions import SessionManager
from .store import WorkspaceStore
from .transport import FramedTransport
from .windows import WindowRegistry

__all__ = ["HerdrEngine", "get_engine"]

_HUB_FOCUS_REFRESH_MIN_INTERVAL_SECONDS = 0.25

_engines: weakref.WeakKeyDictionary[Any, HerdrEngine] = weakref.WeakKeyDictionary()


class HerdrEngine:
    """Composition root and Kitty watcher hook dispatcher for herdr."""

    def __init__(
        self,
        boss: Any,
        *,
        transport: FramedTransport | None = None,
        client: HerdrClient | None = None,
        store: WorkspaceStore | None = None,
        subscriber: HcEventSubscriber | None = None,
        hub: HubWindowManager | None = None,
    ) -> None:
        self._started = False
        self._shutting_down = False

        self.boss = boss
        self.transport = transport or (
            client.transport if client is not None else FramedTransport()
        )
        self.client = client or HerdrClient(self.transport)
        self.store = store or WorkspaceStore(self.client)
        self.hub = hub or HubWindowManager(boss, on_hidden=self._notify_hub_hidden)
        self.windows = WindowRegistry(
            boss,
            self.hub,
            self.client,
            on_window_bound=self._on_window_bound,
        )
        self._remote_file = RemoteFileController(self.windows, self.client)
        self.windows.set_open_url_handler(self._remote_file.handle_open_url)
        self.hub_host = HubHostController(
            self.windows,
            self.hub,
            self.client,
            on_migrated=self._schedule_bar_push,
        )
        self._recovery = RecoveryManager(
            self.windows,
            self.client,
            self.store,
            open_session=lambda key: self.sessions.open_session(key, hide_hub=False),
            session_for_addr=lambda addr: self.subscriber.session_for_addr(addr),
            is_lost_or_restarted=lambda addr: self.subscriber.is_lost_or_restarted(
                addr
            ),
            is_shutting_down=lambda: self._shutting_down,
        )
        self.sessions = SessionManager(
            self.windows,
            self.client,
            self.store,
            self.hub,
            self.hub_host,
            self._recovery,
            on_bar_dirty=self._schedule_bar_push,
            on_detached_cache_invalidate=self._invalidate_detached_cache,
        )
        self._bar_bridge = BarBridge(
            self.windows,
            self.hub,
            self.sessions,
            toggle_hub=self.toggle_hub,
            is_shutting_down=lambda: self._shutting_down,
        )
        self._hub_bridge = HubBridge(
            self.windows,
            self.hub,
            self.transport,
            self.client,
            self.store,
            self.sessions,
            on_bar_dirty=self._bar_bridge.schedule_push,
            on_snapshot_counts=self._bar_bridge.on_snapshot_counts,
            is_shutting_down=lambda: self._shutting_down,
        )
        self.subscriber = subscriber or HcEventSubscriber(
            self.client,
            has_pending_recovery=self._recovery.has_pending_recovery,
            on_bell=self._on_urgent_bell,
            on_restarted=self._recovery.on_terminal_restarted,
            on_resync=self._recovery.on_missed_resync,
            on_ui_dirty=self._on_ui_dirty,
            on_doc_changed=self._hub_bridge.on_doc_changed,
            on_docs_missed=self._hub_bridge.invalidate_all_detached_caches,
        )

    @property
    def shutting_down(self) -> bool:
        return self._shutting_down

    # --- Internal wiring callbacks ---

    def _schedule_bar_push(self, tm: Any) -> None:
        self._bar_bridge.schedule_push(tm)

    def _invalidate_detached_cache(self, machine: str | None) -> None:
        self._hub_bridge.invalidate_detached_cache(machine)

    def _on_window_bound(self, tm: Any, key: SessionKey) -> None:
        self.hub.ensure_bar_in_tm(tm)
        self._bar_bridge.schedule_push(tm)
        self._recovery.schedule_autosave(tm, key_hint=key)

    def _on_urgent_bell(self, addr: str) -> None:
        if not self._shutting_down:
            self.windows.flush_pending_tags()
            self.windows.trigger_urgent_bell(addr)

    def _on_ui_dirty(self, bar_event: bool) -> None:
        if self._shutting_down:
            return
        if self.hub.is_any_hub_visible() or (
            bar_event and self._bar_bridge.has_live_bars()
        ):
            self._hub_bridge.schedule_hub_push()

    def _has_live_ui(self) -> bool:
        return self.hub.is_any_hub_visible() or self._bar_bridge.has_live_bars()

    def _notify_hub_hidden(self, hub_win: Any) -> None:
        if hub_win is not None:
            self.hub_host.clear_pin(int(hub_win.os_window_id))
        self._hub_bridge.notify_hub_hidden(hub_win)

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

    # --- Boot & Kitty watcher hooks ---

    def on_load(self, _data: dict[str, Any]) -> None:
        if not self._started:
            self._started = True
            self.transport.subscribe(self.subscriber.handle_message)
            with suppress(ImportError, RuntimeError):
                fdt = kitty_fdt()
                self.transport.start(
                    fdt.add_timer,
                    remove_timer=fdt.remove_timer,
                    is_busy_ui=self.hub.is_any_hub_visible,
                )
            schedule_kitty_timer(0.0, self._on_initial_boot)

    def _on_initial_boot(self, _timer_id: int | None = None) -> None:
        if self._shutting_down:
            return
        self.windows.flush_pending_tags()
        self.sessions.restore_pending_startup()
        for tm in list(self.boss.all_tab_managers):
            self.hub.ensure_bar_in_tm(tm)
            for win in iter_tm_windows(tm):
                if not self.hub.is_float_window(win):
                    self.windows.ensure_bound(win)
        if (
            not self._hub_bridge.has_cached_snapshot()
            and not self._hub_bridge.is_push_in_flight()
        ):
            self._hub_bridge.push_hub_snapshot()

    def on_cwd_change(self, window: Any, data: dict[str, Any]) -> None:
        self.windows.note_cwd(int(window.id), str(data.get("cwd") or ""))

    def on_focus_change(self, window: Any, data: dict[str, Any]) -> None:
        focused = bool(data.get("focused"))
        if self.hub.is_peek_window(window) or self.hub.is_bar_window(window):
            return
        if self.hub.is_hub_window(window):
            if (
                focused
                and not self._hub_bridge.is_push_in_flight()
                and time.monotonic() - self._hub_bridge.last_push_at
                > _HUB_FOCUS_REFRESH_MIN_INTERVAL_SECONDS
            ):
                self._hub_bridge.push_hub_snapshot()
            return
        if not focused or not window.is_focused:
            return
        tm = self.windows.window_tm(window)
        if tm is not None and tm.active_window is not window:
            return
        # Clicking or focusing a pane behind a floating Hub or Peek dismisses it cleanly.
        os_wid = int(window.os_window_id)
        if self.hub_host.is_keeping_open or self.hub_host.restore_pinned(os_wid):
            return
        self.hub.hide_in_os_window(os_wid)
        self.hub.close_peek_in_os_window(os_wid)
        key, _ = self.windows.ensure_bound(window)
        if key is not None or self.windows.tm_session_key(tm) is not None:
            self.windows.note_last_session_os_window(os_wid)
        if tm is not None:
            self.hub.ensure_bar_in_tm(tm)
            self._bar_bridge.schedule_push(tm)

    def on_resize(self, window: Any, _data: dict[str, Any]) -> None:
        if self.hub.is_float_window(window):
            return
        if self.windows.hc_id(window):
            self._recovery.schedule_autosave(
                self.boss.os_window_map.get(window.os_window_id), reset=True
            )

    def on_tab_bar_dirty(self, window: Any, data: dict[str, Any]) -> None:
        tm = data.get("tab_manager") or self.windows.window_tm(window)
        if tm is not None:
            self.hub.ensure_bar_in_tm(tm)
            self._bar_bridge.schedule_push(tm)
        if self.windows.tm_session_key(tm) is not None:
            self._recovery.schedule_autosave(tm, reset=False)

    def on_set_user_var(self, window: Any, data: dict[str, Any]) -> None:
        key = str(data.get("key") or "")
        if key == USER_VAR_HC_SESSION and not self.hub.is_float_window(window):
            self.windows.ensure_bound(window)
            if (tm := self.windows.window_tm(window)) is not None:
                tm.mark_tab_bar_dirty()
                self._bar_bridge.schedule_push(tm)
            return
        is_hub = self.hub.is_hub_window(window)
        is_bar = self.hub.is_bar_window(window)
        if key != USER_VAR_HC_ACTION or not (is_hub or is_bar):
            return
        with suppress(AttributeError):
            window.user_vars.pop(USER_VAR_HC_ACTION, None)
        raw = data.get("value")
        if not isinstance(raw, str) or not raw:
            return
        try:
            payload = decode_hub_osc_value(raw)
        except (TypeError, ValueError) as exc:
            kind = "bar" if is_bar else "hub"
            log_kitty_error(f"herdr invalid {kind} OSC payload: {exc}")
            return
        if is_bar:
            self._bar_bridge.handle_osc(window, payload)
        else:
            self._hub_bridge.handle_hub_osc(window, payload)

    def on_close(self, window: Any, data: dict[str, Any]) -> None:
        if self.hub.is_peek_window(window):
            return
        if self.hub.is_bar_window(window):
            self._bar_bridge.discard_ready_wid(int(window.id))
            self.hub.note_bar_closed(int(window.os_window_id))
            return
        wid = int(window.id)
        win_key, hc_id = self.windows.ensure_bound(window)
        self.windows.forget_window(wid)

        if self.hub.is_hub_window(window):
            self.hub_host.clear_pin(int(window.os_window_id))
            self._hub_bridge.discard_ready_wid(wid)
            return

        self.hub_host.on_window_closed(int(window.os_window_id), wid)

        tm = self.windows.window_tm(window)
        if tm is None or self.windows.is_detaching(tm):
            return

        key = win_key or self.windows.tm_session_key(tm)
        if key is None:
            return

        reason = data.get("reason")
        cause = data.get("cause")
        if reason in ("os_window", "quit"):
            self.windows.mark_detaching(tm)
            self.windows.forget_os_window(int(window.os_window_id))
            self._recovery.clear_session_recovery(key)
            try:
                self._recovery.save_snapshot_sync(tm, key)
            except RECOVERABLE_ERRORS as exc:
                log_kitty_error(f"herdr on_close save failed: {exc}")
            if self._has_live_ui():
                self._hub_bridge.schedule_hub_push()
            return

        if reason == "window" and hc_id:
            other_hc_windows = self.windows.has_surviving_hc_window(
                iter_tm_windows(tm), {wid}
            )
            if cause == "program_exit" and self._recovery.is_stream_loss(key, hc_id):
                # Preserve pre-drop layout untouched so recovery can reattach or reopen cleanly.
                self._recovery.record_stream_drop(
                    tm, key, hc_id, has_other_windows=other_hc_windows
                )
                if self._has_live_ui():
                    self._hub_bridge.schedule_hub_push()
                return

            if cause == "closed":
                with suppress(*RECOVERABLE_ERRORS):
                    self.client.terminal_kill_async(
                        hc_id,
                        on_error=lambda exc: log_kitty_error(
                            f"herdr on_close kill failed for {hc_id}: {exc}"
                        ),
                    )
                self._recovery.discard_dropped_pane(key, hc_id)

            if other_hc_windows:
                self._recovery.schedule_autosave(tm, key_hint=key, reset=True)
                self._bar_bridge.schedule_push(tm)
            else:
                self._recovery.cancel_autosave_timer(tm)
                self.windows.forget_os_window(int(window.os_window_id))
                self._recovery.clear_session_recovery(key)
                try:
                    self._recovery.drop_snapshot_sync(key)
                except RECOVERABLE_ERRORS as exc:
                    log_kitty_error(
                        f"herdr on_close drop failed for {key.display}: {exc}"
                    )
            if self._has_live_ui():
                self._hub_bridge.schedule_hub_push()

    def on_quit(self, _window: Any, data: dict[str, Any]) -> None:
        if not data.get("confirmed"):
            return
        to_save: list[tuple[Any, SessionKey]] = []
        for tm in list(self.boss.all_tab_managers):
            if self.windows.is_detaching(tm):
                continue
            key = self.windows.tm_session_key(tm)
            if key is None:
                continue
            self.windows.mark_detaching(tm)
            to_save.append((tm, key))
        last_wid = self.windows.last_session_os_wid
        to_save.sort(key=lambda pair: 1 if int(pair[0].os_window_id) == last_wid else 0)
        base_ms = int(time.time() * 1000)
        for idx, (tm, key) in enumerate(to_save):
            with suppress(*RECOVERABLE_ERRORS):
                self._recovery.save_snapshot_sync(tm, key, updated_ms=base_ms + idx)
        self.shutdown()

    def shutdown(self) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
        self.windows.shutdown()
        self._recovery.shutdown()
        self._bar_bridge.shutdown()
        self._hub_bridge.shutdown()
        self.transport.close()


def get_engine(boss: Any) -> HerdrEngine:
    engine = _engines.get(boss)
    if engine is None:
        engine = HerdrEngine(boss)
        _engines[boss] = engine
    return engine
