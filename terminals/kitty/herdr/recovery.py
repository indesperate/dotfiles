from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from typing import TYPE_CHECKING, Any, TypeVar

from .common import (
    RECOVERABLE_ERRORS,
    SessionKey,
    SessionSnapshot,
    addr_machine,
    listing_machine_states,
    listing_terms_by_addr,
    log_kitty_error,
    snapshot_layout_payload,
    term_is_live_with_pid,
    term_is_lost,
    term_is_task,
    term_session_name,
)
from .rpc import HerdrClient, HerdrRPCError

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from .engine import HerdrEngine

_T = TypeVar("_T")

_AUTOSAVE_DEBOUNCE_SECONDS = 1.0
_DROPPED_SESSION_TTL_SECONDS = 60.0


class RecoveryManager:
    """Handles debounced layout autosaves, stream-loss detection, and pane recovery."""

    def __init__(self, engine: HerdrEngine) -> None:
        self._engine = engine
        self._save_lock = threading.Lock()
        self._save_in_flight = False
        self._pending_saves: dict[SessionKey, SessionSnapshot] = {}
        self._last_saved_layout: dict[SessionKey, dict[str, Any]] = {}
        self._autosave_timers: dict[int, int] = {}
        self._save_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="herdr-save"
        )
        self._dropped_panes: dict[SessionKey, set[str]] = {}
        self._recently_dropped_sessions: dict[SessionKey, float] = {}

    def is_busy(self) -> bool:
        with self._save_lock:
            return self._save_in_flight or bool(self._pending_saves)

    def invalidate_saved_layout(self, key: SessionKey) -> None:
        with self._save_lock:
            self._last_saved_layout.pop(key, None)

    def clear_machine_state(self, machine: str) -> None:
        with self._save_lock:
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
        self._engine._cancel_timer(tid)

    def schedule_autosave(
        self,
        tm: Any,
        *,
        key_hint: SessionKey | None = None,
        reset: bool = True,
    ) -> None:
        eng = self._engine
        if (
            tm is None
            or tm in eng._detaching_tms
            or eng.boss.is_quitting
            or eng._shutting_down
        ):
            return
        os_wid = int(tm.os_window_id)
        if not reset and os_wid in self._autosave_timers:
            return
        key = key_hint or eng.tm_session_key(tm)
        if key is None or key in self._dropped_panes:
            return

        self.cancel_autosave_timer(tm)

        def _fire(_timer_id: int | None) -> None:
            self._autosave_timers.pop(os_wid, None)
            live_tm = eng.boss.os_window_map.get(os_wid)
            if (
                eng._shutting_down
                or eng.boss.is_quitting
                or live_tm is None
                or live_tm in eng._detaching_tms
                or key in self._dropped_panes
            ):
                return
            snap = eng._snapshot_tab_manager(live_tm)
            if not snap["tabs"]:
                return
            layout_payload = snapshot_layout_payload(snap)
            full_snap: SessionSnapshot = {
                **snap,
                "updated_ms": int(time.time() * 1000),
            }
            with self._save_lock:
                if self._last_saved_layout.get(key) == layout_payload:
                    return
                self._last_saved_layout[key] = layout_payload
                self._pending_saves[key] = full_snap
            self._save_executor.submit(self._flush_saves)
            eng._kick_gil_pump()

        tid = eng._schedule_timer(_AUTOSAVE_DEBOUNCE_SECONDS, _fire)
        if tid is not None:
            self._autosave_timers[os_wid] = tid

    def _flush_saves(self) -> None:
        with self._save_lock:
            self._save_in_flight = True
        try:
            while True:
                with self._save_lock:
                    if not self._pending_saves:
                        return
                    key, snap = self._pending_saves.popitem()
                try:
                    self._engine.store.save_snapshot(key, snap)
                except RECOVERABLE_ERRORS as exc:
                    with self._save_lock:
                        self._last_saved_layout.pop(key, None)
                    log_kitty_error(f"herdr autosave failed for {key.display}: {exc}")
        finally:
            with self._save_lock:
                self._save_in_flight = False

    def run_store_sync(self, keys: Iterable[SessionKey], fn: Callable[[], _T]) -> _T:
        with self._save_lock:
            for key in keys:
                self._pending_saves.pop(key, None)
        return self._save_executor.submit(fn).result()

    def save_snapshot_sync(
        self, tm: Any, key: SessionKey, *, updated_ms: int | None = None
    ) -> None:
        self.cancel_autosave_timer(tm)
        snap = self._engine._snapshot_tab_manager(tm)
        if not snap["tabs"]:
            return
        layout_payload = snapshot_layout_payload(snap)
        full_snap: SessionSnapshot = {
            **snap,
            "updated_ms": int(time.time() * 1000) if updated_ms is None else updated_ms,
        }
        self.run_store_sync(
            (key,), lambda: self._engine.store.save_snapshot(key, full_snap, touch=True)
        )
        with self._save_lock:
            self._last_saved_layout[key] = layout_payload

    def drop_snapshot_sync(self, key: SessionKey) -> None:
        self.invalidate_saved_layout(key)
        self.run_store_sync((key,), lambda: self._engine.store.drop_snapshot(key))

    def has_pending_recovery(self) -> bool:
        # Read-only check safe to call from the herdr-events background thread.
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
            self._engine._detaching_tms.add(tm)
            self._engine.forget_os_window(int(tm.os_window_id))
            self._recently_dropped_sessions[key] = time.monotonic()

    def _prune_dropped_sessions(self) -> None:
        ts = time.monotonic()
        for key, dropped_at in list(self._recently_dropped_sessions.items()):
            if ts - dropped_at > _DROPPED_SESSION_TTL_SECONDS:
                self._recently_dropped_sessions.pop(key, None)
                if self._engine._find_open_session_tm(key) is None:
                    self._dropped_panes.pop(key, None)

    def is_stream_loss(self, key: SessionKey, hc_id: str) -> bool:
        eng = self._engine
        if eng.subscriber.is_lost_or_restarted(hc_id):
            return True
        if key.machine is not None:
            try:
                listing = eng.client.terminal_list()
            except RECOVERABLE_ERRORS:
                return True
            if listing_machine_states(listing).get(key.machine) != "connected":
                return True
            term = listing_terms_by_addr(listing).get(hc_id)
            return term_is_lost(term) if term is not None else False
        try:
            term = eng.client.terminal_get(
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
        if sess_name := self._engine.subscriber.session_for_addr(addr):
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
        eng = self._engine
        if term is None and (is_task is None or not title):
            with suppress(*RECOVERABLE_ERRORS):
                term = eng.client.terminal_get(hc_id)
        eff_is_task = (
            term_is_task(term)
            if (is_task is None and term is not None)
            else bool(is_task)
        )
        return eng.launch_hc_window(
            key,
            hc_id,
            is_task=eff_is_task,
            cwd=cwd,
            location="tab",
            src_win=eng._anchor_window_in_tm(tm),
            title=title,
            term=term,
        )

    def process_recovery(self) -> None:
        eng = self._engine
        self._prune_dropped_sessions()
        restarted = eng.subscriber.drain_restarted()
        missed_resync = eng.subscriber.consume_missed_resync()

        for addr in restarted:
            key = self._recovery_key_for_addr(addr)
            if key is None:
                continue
            tm = eng._find_open_session_tm(key)
            if tm is not None:
                self.discard_dropped_pane(key, addr)
                if eng._find_window_by_hc_id(addr) is None:
                    self.reattach_pane_in_tm(tm, key, addr)
            elif key in self._recently_dropped_sessions:
                self.clear_session_recovery(key)
                eng.open_session(key, hide_hub=False)

        if missed_resync and (self._dropped_panes or self._recently_dropped_sessions):
            try:
                listing = eng.client.terminal_list()
            except RECOVERABLE_ERRORS:
                return
            all_terms = listing_terms_by_addr(listing)
            machines = listing_machine_states(listing)
            for key, dropped_addrs in list(self._dropped_panes.items()):
                if key.machine is not None and machines.get(key.machine) != "connected":
                    continue
                tm = eng._find_open_session_tm(key)
                if tm is None:
                    continue
                for addr in list(dropped_addrs):
                    info = all_terms.get(addr)
                    if info is not None and term_is_live_with_pid(info):
                        dropped_addrs.discard(addr)
                        if eng._find_window_by_hc_id(addr) is None:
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
                    eng.open_session(key, hide_hub=False)

    def shutdown(self) -> None:
        for tid in list(self._autosave_timers.values()):
            self._engine._cancel_timer(tid)
        self._autosave_timers.clear()
        self._save_executor.shutdown(wait=True)
