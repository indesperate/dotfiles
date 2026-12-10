from __future__ import annotations

import time
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from .common import (
    RECOVERABLE_ERRORS,
    SessionKey,
    SessionSnapshot,
    addr_machine,
    cancel_kitty_timer,
    listing_machine_states,
    listing_terms_by_addr,
    log_kitty_error,
    schedule_kitty_timer,
    snapshot_layout_payload,
    term_is_live_with_pid,
    term_is_lost,
    term_is_task,
    term_session_name,
)
from .rpc import HerdrClient, HerdrRPCError
from .transport import FlowHandle, Rpc, RpcFlow

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from .store import WorkspaceStore
    from .windows import WindowRegistry

_AUTOSAVE_DEBOUNCE_SECONDS = 1.0
_DROPPED_SESSION_TTL_SECONDS = 60.0
_SHUTDOWN_SAVE_TIMEOUT_SECONDS = 2.0


class RecoveryManager:
    """Handles debounced layout autosaves, stream-loss detection, and pane recovery."""

    def __init__(
        self,
        windows: WindowRegistry,
        client: HerdrClient,
        store: WorkspaceStore,
        *,
        open_session: Callable[[SessionKey], int],
        session_for_addr: Callable[[str], str | None],
        is_lost_or_restarted: Callable[[str], bool],
        is_shutting_down: Callable[[], bool],
    ) -> None:
        self._windows = windows
        self._client = client
        self._store = store
        self._open_session = open_session
        self._session_for_addr = session_for_addr
        self._is_lost_or_restarted = is_lost_or_restarted
        self._is_shutting_down = is_shutting_down
        self._active_save_handles: dict[SessionKey, FlowHandle[bool]] = {}
        self._pending_saves: dict[SessionKey, SessionSnapshot] = {}
        self._last_saved_layout: dict[SessionKey, dict[str, Any]] = {}
        self._autosave_timers: dict[int, int] = {}
        self._dropped_panes: dict[SessionKey, set[str]] = {}
        self._recently_dropped_sessions: dict[SessionKey, float] = {}
        self._resync_handle: FlowHandle[None] | None = None
        self._resync_pending = False

    def invalidate_saved_layout(self, key: SessionKey) -> None:
        self._last_saved_layout.pop(key, None)

    def clear_machine_state(self, machine: str) -> None:
        for key in [k for k in self._last_saved_layout if k.machine == machine]:
            self._last_saved_layout.pop(key, None)
        for key in [k for k in self._dropped_panes if k.machine == machine]:
            self._dropped_panes.pop(key, None)
        for key in [k for k in self._recently_dropped_sessions if k.machine == machine]:
            self._recently_dropped_sessions.pop(key, None)

    def cancel_autosave_timer(self, tm: Any) -> None:
        if tm is None:
            return
        tid = self._autosave_timers.pop(int(tm.os_window_id), None)
        cancel_kitty_timer(tid)

    def schedule_autosave(
        self,
        tm: Any,
        *,
        key_hint: SessionKey | None = None,
        reset: bool = True,
    ) -> None:
        windows = self._windows
        if (
            tm is None
            or windows.is_detaching(tm)
            or windows.boss.is_quitting
            or self._is_shutting_down()
        ):
            return
        os_wid = int(tm.os_window_id)
        if not reset and os_wid in self._autosave_timers:
            return
        key = key_hint or windows.tm_session_key(tm)
        if key is None or key in self._dropped_panes:
            return

        self.cancel_autosave_timer(tm)

        def _fire(_timer_id: int | None) -> None:
            self._autosave_timers.pop(os_wid, None)
            live_tm = windows.boss.os_window_map.get(os_wid)
            if (
                self._is_shutting_down()
                or windows.boss.is_quitting
                or live_tm is None
                or windows.is_detaching(live_tm)
                or key in self._dropped_panes
            ):
                return
            snap = windows.snapshot_tab_manager(live_tm)
            if not snap["tabs"]:
                return
            layout_payload = snapshot_layout_payload(snap)
            if self._last_saved_layout.get(key) == layout_payload:
                return
            full_snap: SessionSnapshot = {
                **snap,
                "updated_ms": int(time.time() * 1000),
            }
            self._last_saved_layout[key] = layout_payload
            self._pending_saves[key] = full_snap
            self._kick_save(key)

        tid = schedule_kitty_timer(_AUTOSAVE_DEBOUNCE_SECONDS, _fire)
        if tid is not None:
            self._autosave_timers[os_wid] = tid

    def _kick_save(self, key: SessionKey) -> None:
        if key in self._active_save_handles or self._is_shutting_down():
            return
        snap = self._pending_saves.pop(key, None)
        if snap is None:
            return

        def _on_done(_written: bool) -> None:
            self._active_save_handles.pop(key, None)
            if key in self._pending_saves and not self._is_shutting_down():
                self._kick_save(key)

        def _on_error(exc: Exception) -> None:
            self._active_save_handles.pop(key, None)
            if key not in self._pending_saves:
                self._last_saved_layout.pop(key, None)
            log_kitty_error(f"herdr autosave failed for {key.display}: {exc}")
            if key in self._pending_saves and not self._is_shutting_down():
                self._kick_save(key)

        try:
            handle = self._client.spawn(
                self._store.save_snapshot_flow(key, snap),
                on_done=_on_done,
                on_error=_on_error,
            )
        except RECOVERABLE_ERRORS as exc:
            self._last_saved_layout.pop(key, None)
            log_kitty_error(f"herdr autosave failed for {key.display}: {exc}")
            return
        if not handle.done:
            self._active_save_handles[key] = handle

    def cancel_pending_saves(self, keys: Iterable[SessionKey]) -> None:
        for key in keys:
            self._pending_saves.pop(key, None)
            if (handle := self._active_save_handles.pop(key, None)) is not None:
                handle.cancel()

    def save_snapshot_sync(
        self, tm: Any, key: SessionKey, *, updated_ms: int | None = None
    ) -> None:
        self.cancel_autosave_timer(tm)
        snap = self._windows.snapshot_tab_manager(tm)
        if not snap["tabs"]:
            return
        layout_payload = snapshot_layout_payload(snap)
        full_snap: SessionSnapshot = {
            **snap,
            "updated_ms": int(time.time() * 1000) if updated_ms is None else updated_ms,
        }
        self.cancel_pending_saves((key,))
        self._store.save_snapshot(key, full_snap, touch=True)
        self._last_saved_layout[key] = layout_payload

    def drop_snapshot_sync(self, key: SessionKey) -> None:
        self.invalidate_saved_layout(key)
        self.cancel_pending_saves((key,))
        self._store.drop_snapshot(key)

    def has_pending_recovery(self) -> bool:
        now = time.monotonic()
        recent = list(self._recently_dropped_sessions.items())
        if any(now - ts <= _DROPPED_SESSION_TTL_SECONDS for _, ts in recent):
            return True
        expired_recent = {k for k, _ in recent}
        return any(k not in expired_recent for k in list(self._dropped_panes))

    def clear_session_recovery(self, key: SessionKey) -> None:
        self._recently_dropped_sessions.pop(key, None)
        self._dropped_panes.pop(key, None)

    def discard_dropped_pane(self, key: SessionKey, hc_id: str) -> None:
        if dropped := self._dropped_panes.get(key):
            dropped.discard(hc_id)
            if not dropped:
                self._dropped_panes.pop(key, None)

    def record_stream_drop(
        self, tm: Any, key: SessionKey, hc_id: str, *, has_other_windows: bool
    ) -> None:
        self.cancel_autosave_timer(tm)
        self._dropped_panes.setdefault(key, set()).add(hc_id)
        if not has_other_windows:
            self._windows.mark_detaching(tm)
            self._windows.forget_os_window(int(tm.os_window_id))
            self._recently_dropped_sessions[key] = time.monotonic()

    def _prune_dropped_sessions(self) -> None:
        ts = time.monotonic()
        for key, dropped_at in list(self._recently_dropped_sessions.items()):
            if ts - dropped_at > _DROPPED_SESSION_TTL_SECONDS:
                self._recently_dropped_sessions.pop(key, None)
                if self._windows.find_open_session_tm(key) is None:
                    self._dropped_panes.pop(key, None)

    def is_stream_loss(self, key: SessionKey, hc_id: str) -> bool:
        if self._is_lost_or_restarted(hc_id):
            return True
        if key.machine is not None:
            try:
                listing = self._client.terminal_list()
            except RECOVERABLE_ERRORS:
                return True
            if listing_machine_states(listing).get(key.machine) != "connected":
                return True
            term = listing_terms_by_addr(listing).get(hc_id)
            return term_is_lost(term) if term is not None else False
        try:
            term = self._client.terminal_get(
                hc_id, timeout=HerdrClient.REMOTE_CWD_TIMEOUT
            )
        except HerdrRPCError:
            return False
        except RECOVERABLE_ERRORS:
            return True
        return term_is_lost(term)

    def _recovery_key_for_addr(self, addr: str) -> SessionKey | None:
        for key, addrs in self._dropped_panes.items():
            if addr in addrs:
                return key
        if sess_name := self._session_for_addr(addr):
            return SessionKey(addr_machine(addr), sess_name)
        return None

    def reattach_pane_in_tm(
        self,
        tm: Any,
        key: SessionKey,
        hc_id: str,
        *,
        is_task: bool | None = None,
        cwd: str | None = None,
        title: str | None = None,
        term: dict[str, Any] | None = None,
    ) -> Any:
        if term is None and (is_task is None or not title):
            with suppress(*RECOVERABLE_ERRORS):
                term = self._client.terminal_get(hc_id)
        eff_is_task = (
            term_is_task(term)
            if (is_task is None and term is not None)
            else bool(is_task)
        )
        return self._windows.launch_hc_window(
            key,
            hc_id,
            is_task=eff_is_task,
            cwd=cwd,
            location="tab",
            src_win=self._windows.anchor_window_in_tm(tm),
            title=title,
            term=term,
        )

    def on_terminal_restarted(self, addr: str) -> None:
        if self._is_shutting_down():
            return
        self._windows.flush_pending_tags()
        self._prune_dropped_sessions()
        key = self._recovery_key_for_addr(addr)
        if key is None:
            return
        tm = self._windows.find_open_session_tm(key)
        if tm is not None:
            self.discard_dropped_pane(key, addr)
            if self._windows.find_window_by_hc_id(addr) is None:
                self.reattach_pane_in_tm(tm, key, addr)
        elif key in self._recently_dropped_sessions:
            self.clear_session_recovery(key)
            self._open_session(key)

    def on_missed_resync(self) -> None:
        if self._is_shutting_down():
            return
        self._prune_dropped_sessions()
        if not (self._dropped_panes or self._recently_dropped_sessions):
            return
        if self._resync_handle is not None:
            self._resync_pending = True
            return

        def _finish() -> None:
            self._resync_handle = None
            if self._resync_pending and not self._is_shutting_down():
                self._resync_pending = False
                self.on_missed_resync()

        def _on_error(exc: Exception) -> None:
            log_kitty_error(f"herdr recovery resync failed: {exc}")
            _finish()

        handle = self._client.spawn(
            self._resync_flow(),
            on_done=lambda _res: _finish(),
            on_error=_on_error,
        )
        if not handle.done:
            self._resync_handle = handle

    def _resync_flow(self) -> RpcFlow[None]:
        try:
            listing = yield Rpc("terminal.list", {"all": True})
        except RECOVERABLE_ERRORS:
            return
        if self._is_shutting_down():
            return
        self._windows.flush_pending_tags()
        self._prune_dropped_sessions()
        all_terms = listing_terms_by_addr(listing)
        machines = listing_machine_states(listing)
        for key, dropped_addrs in list(self._dropped_panes.items()):
            if key.machine is not None and machines.get(key.machine) != "connected":
                continue
            tm = self._windows.find_open_session_tm(key)
            if tm is None:
                continue
            for addr in list(dropped_addrs):
                info = all_terms.get(addr)
                if info is not None and term_is_live_with_pid(info):
                    dropped_addrs.discard(addr)
                    if self._windows.find_window_by_hc_id(addr) is None:
                        self.reattach_pane_in_tm(
                            tm,
                            key,
                            addr,
                            is_task=term_is_task(info),
                            term=info,
                        )
            if not dropped_addrs:
                self._dropped_panes.pop(key, None)

        for key in list(self._recently_dropped_sessions):
            if key.machine is not None and machines.get(key.machine) != "connected":
                continue
            has_live = any(
                addr_machine(addr) == key.machine
                and term_session_name(addr, all_terms) == key.name
                and term_is_live_with_pid(info)
                for addr, info in all_terms.items()
            )
            if has_live:
                self.clear_session_recovery(key)
                self._open_session(key)

    def shutdown(self) -> None:
        for tid in list(self._autosave_timers.values()):
            cancel_kitty_timer(tid)
        self._autosave_timers.clear()
        if self._resync_handle is not None:
            self._resync_handle.cancel()
            self._resync_handle = None
        self._resync_pending = False
        for handle in list(self._active_save_handles.values()):
            handle.cancel()
        self._active_save_handles.clear()
        while self._pending_saves:
            key, snap = self._pending_saves.popitem()
            with suppress(*RECOVERABLE_ERRORS):
                self._client.run_sync(
                    self._store.save_snapshot_flow(key, snap),
                    timeout=_SHUTDOWN_SAVE_TIMEOUT_SECONDS,
                )
