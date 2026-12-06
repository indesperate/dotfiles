from __future__ import annotations

import importlib
import os
import subprocess
import threading
import time
import weakref
from contextlib import ExitStack, suppress
from typing import TYPE_CHECKING, Any, TypeVar

if TYPE_CHECKING:
    from collections.abc import Callable

from .common import (
    LABEL_KITTY_SEEN_MS,
    OSC_UNSEEN_STATES,
    USER_VAR_HC_ID,
    USER_VAR_HC_SESSION,
    SessionKey,
    SessionSnapshot,
    TabSnap,
    WindowSnap,
    addr_machine,
    hc_term_jump_priority,
    history_lines,
    is_task_cmdline,
    make_task_viewer_cmd,
    parse_session_spec,
    term_seen_ms,
)
from .layout import build_or_create_session
from .rpc import HerdrClient, find_hc_binary
from .store import WorkspaceStore

_AUTOSAVE_DEBOUNCE_SECONDS = 0.4
_REOPEN_SEEN_TTL_SECONDS = 10.0

RECOVERABLE_ERRORS = (
    OSError,
    RuntimeError,
    ValueError,
    KeyError,
    subprocess.SubprocessError,
)

_autosave_timers: dict[int, int] = {}
_detaching_tms: weakref.WeakSet[Any] = weakref.WeakSet()
_patched_bosses: weakref.WeakSet[Any] = weakref.WeakSet()
_pending_window_tags: dict[int, tuple[SessionKey, str]] = {}
_window_had_unseen: dict[int, bool] = {}
_reopen_seen_deadline: dict[str, float] = {}
_marked_finished_seen: set[str] = set()
_mark_seen_lock = threading.Lock()
_mark_seen_in_flight: set[tuple[str, bool]] = set()


def register_pending_window_tag(window_id: int, key: SessionKey, hc_id: str) -> None:
    if window_id:
        _pending_window_tags[window_id] = (key, hc_id)


def ensure_herdr_hooks(boss: Any) -> None:
    if boss in _patched_bosses:
        return
    if hasattr(boss, "confirm_os_window_close"):
        orig_close = boss.confirm_os_window_close

        def _confirm_os_window_close(os_window_id: int) -> None:
            tm = boss.os_window_map.get(os_window_id)
            if tm is not None and tm_session_key(tm) is not None:
                boss.mark_os_window_for_close(os_window_id)
                return
            orig_close(os_window_id)

        boss.confirm_os_window_close = _confirm_os_window_close

    if hasattr(boss, "add_child"):
        orig_add_child = boss.add_child

        def _add_child(window: Any) -> None:
            orig_add_child(window)
            tag = _pending_window_tags.pop(int(window.id), None)
            if tag is not None:
                key, hc_id = tag
                window.set_user_var(USER_VAR_HC_SESSION, key.display)
                window.set_user_var(USER_VAR_HC_ID, hc_id)

        boss.add_child = _add_child

    _patched_bosses.add(boss)


def log_kitty_error(msg: str) -> None:
    importlib.import_module("kitty.utils").log_error(msg)


def mark_os_window_detaching(tm: Any) -> None:
    if tm is not None:
        _detaching_tms.add(tm)


def unmark_os_window_detaching(tm: Any) -> None:
    if tm is not None:
        _detaching_tms.discard(tm)


def is_os_window_detaching(tm: Any) -> bool:
    return tm is not None and tm in _detaching_tms


def is_task_window(window: Any) -> bool:
    child = getattr(window, "child", None)
    return is_task_cmdline(getattr(child, "argv", None)) if child is not None else False


def update_window_unseen_state(wid: int, has_unseen: bool) -> bool:
    prev = _window_had_unseen.get(wid, False)
    _window_had_unseen[wid] = has_unseen
    return prev


def forget_window_state(wid: int, hc_id: str | None = None) -> None:
    _window_had_unseen.pop(wid, None)
    if hc_id:
        with _mark_seen_lock:
            _marked_finished_seen.discard(hc_id)
        _reopen_seen_deadline.pop(hc_id, None)


def note_reopened_seen_terminals(hc_ids: set[str]) -> None:
    if not hc_ids:
        return
    deadline = time.monotonic() + _REOPEN_SEEN_TTL_SECONDS
    for hc_id in hc_ids:
        _reopen_seen_deadline[hc_id] = deadline


def consume_reopen_seen(hc_id: str) -> bool:
    deadline = _reopen_seen_deadline.pop(hc_id, None)
    return deadline is not None and time.monotonic() <= deadline


def clear_reopen_seen(hc_id: str) -> None:
    _reopen_seen_deadline.pop(hc_id, None)


def mark_hc_terminal_seen(hc_id: str, *, for_finished: bool = False) -> None:
    op_key = (hc_id, for_finished)
    with _mark_seen_lock:
        if (for_finished and hc_id in _marked_finished_seen) or (
            op_key in _mark_seen_in_flight
        ):
            return
        _mark_seen_in_flight.add(op_key)

    def _run() -> None:
        client = HerdrClient()
        try:
            term = client.terminal_get(hc_id)
            if for_finished:
                if term.get("state") != "finished":
                    return
                raw_ts = term.get("finished_ms")
            else:
                root = term.get("status")
                if (
                    not isinstance(root, dict)
                    or str(root.get("state") or "") not in OSC_UNSEEN_STATES
                ):
                    return
                raw_ts = term.get("status_ms")
            if not isinstance(raw_ts, (int, float)):
                return
            ts = int(raw_ts)
            if ts > term_seen_ms(term):
                client.terminal_label(hc_id, {LABEL_KITTY_SEEN_MS: str(ts)})
            if for_finished:
                with _mark_seen_lock:
                    _marked_finished_seen.add(hc_id)
        except RECOVERABLE_ERRORS as exc:
            log_kitty_error(f"herdr mark-seen failed for {hc_id}: {exc}")
        finally:
            with _mark_seen_lock:
                _mark_seen_in_flight.discard(op_key)

    threading.Thread(target=_run, daemon=True).start()


def window_hc_id(window: Any) -> str | None:
    hc_id = (getattr(window, "user_vars", None) or {}).get(USER_VAR_HC_ID)
    return str(hc_id) if hc_id else None


def window_session_key(window: Any) -> SessionKey | None:
    raw = (getattr(window, "user_vars", None) or {}).get(USER_VAR_HC_SESSION)
    if raw:
        with suppress(ValueError):
            return parse_session_spec(str(raw))
    return None


def tm_session_key(tm: Any) -> SessionKey | None:
    if tm is None:
        return None
    for tab in getattr(tm, "tabs", ()):
        for w in tab:
            key = window_session_key(w)
            if key is not None:
                return key
    return None


def find_open_session_tm(boss: Any, key: SessionKey) -> Any:
    for tm in boss.all_tab_managers:
        if tm_session_key(tm) == key:
            return tm
    return None


def resolve_window_cwd(
    window: Any,
    client: HerdrClient,
    *,
    target_machine: str | None = None,
    fallback_cwd: str | None = None,
) -> str | None:
    hc_id = window_hc_id(window)
    if hc_id and addr_machine(hc_id) == target_machine:
        with suppress(*RECOVERABLE_ERRORS):
            info = client.terminal_get(hc_id)
            fg = info.get("foreground") or {}
            cwd = fg.get("cwd") or info.get("cwd")
            if cwd and (target_machine is not None or os.path.isdir(cwd)):
                return str(cwd)
    if target_machine is not None:
        return None
    if fallback_cwd and os.path.isdir(fallback_cwd):
        return fallback_cwd
    return os.path.expanduser("~")


def _snapshot_tab_manager(tm: Any) -> SessionSnapshot:
    tabs_data: list[TabSnap] = []
    active_tab = tm.active_tab
    active_tab_index = 0

    for tab in tm.tabs:
        windows_data: list[WindowSnap] = []
        active_window = tab.active_window
        active_hc_id: str | None = None

        for w in tab:
            hc_id = window_hc_id(w)
            if not hc_id:
                continue
            if active_window is not None and w.id == active_window.id:
                active_hc_id = hc_id
            windows_data.append({"hc_id": hc_id, "kitty_window_id": int(w.id)})

        if not windows_data:
            continue

        if tab is active_tab:
            active_tab_index = len(tabs_data)

        current_layout_name = (
            getattr(tab, "_current_layout_name", None) or tab.current_layout.name
        )
        tabs_data.append(
            {
                "title": str(getattr(tab, "name", "") or ""),
                "layout": str(current_layout_name),
                "enabled_layouts": [
                    str(x) for x in (getattr(tab, "enabled_layouts", ()) or ())
                ],
                "layout_state": tab.serialize_layout_state_for_session(),
                "active_hc_id": active_hc_id,
                "windows": windows_data,
            }
        )

    return {"active_tab_index": active_tab_index, "tabs": tabs_data}


_T = TypeVar("_T")


def _persist_snapshot(
    key: SessionKey,
    snapshot: SessionSnapshot | None,
    store: WorkspaceStore,
) -> None:
    if snapshot is None or not snapshot["tabs"]:
        store.reconcile_empty(key)
    else:
        store.save_snapshot(key, snapshot)


class _SessionWriter:
    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._locks: dict[SessionKey, threading.Lock] = {}
        self._seq: dict[SessionKey, int] = {}
        self._pending: dict[SessionKey, tuple[int, SessionSnapshot | None]] = {}
        self._worker_started = False

    def _run_loop(self) -> None:
        while True:
            with self._cond:
                while not self._pending:
                    self._cond.wait()
                key = next(iter(self._pending))
                seq, snapshot = self._pending.pop(key)
                lock = self._locks.setdefault(key, threading.Lock())
            with lock:
                with self._cond:
                    if self._seq.get(key) != seq:
                        continue
                try:
                    _persist_snapshot(key, snapshot, WorkspaceStore())
                except RECOVERABLE_ERRORS as exc:
                    log_kitty_error(f"herdr autosave failed for {key.display}: {exc}")

    def enqueue_autosave(
        self, key: SessionKey, snapshot: SessionSnapshot | None
    ) -> None:
        with self._cond:
            seq = self._seq.get(key, 0) + 1
            self._seq[key] = seq
            self._pending[key] = (seq, snapshot)
            if not self._worker_started:
                self._worker_started = True
                threading.Thread(target=self._run_loop, daemon=True).start()
            self._cond.notify()

    def run_sync(
        self, keys: SessionKey | tuple[SessionKey, ...], fn: Callable[[], _T]
    ) -> _T:
        ordered = sorted(
            {keys} if isinstance(keys, SessionKey) else set(keys),
            key=lambda k: (k.machine or "", k.name),
        )
        with self._cond:
            locks: list[threading.Lock] = []
            for key in ordered:
                self._seq[key] = self._seq.get(key, 0) + 1
                self._pending.pop(key, None)
                locks.append(self._locks.setdefault(key, threading.Lock()))
        with ExitStack() as stack:
            for lock in locks:
                stack.enter_context(lock)
            return fn()


_session_writer = _SessionWriter()


def save_tm_session(
    tm: Any,
    store: WorkspaceStore,
    *,
    key_override: SessionKey | None = None,
) -> None:
    if tm is None:
        return
    key = key_override or tm_session_key(tm)
    if key is None:
        return
    _cancel_autosave_timer(tm)
    snapshot = _snapshot_tab_manager(tm)
    _session_writer.run_sync(key, lambda: _persist_snapshot(key, snapshot, store))


def reconcile_empty_session(
    key: SessionKey, store: WorkspaceStore | None = None, *, tm: Any = None
) -> None:
    _cancel_autosave_timer(tm)
    target_store = store or WorkspaceStore()
    _session_writer.run_sync(key, lambda: target_store.reconcile_empty(key))


def _cancel_autosave_timer(tm: Any) -> None:
    if tm is None:
        return
    tid = _autosave_timers.pop(int(tm.os_window_id), None)
    if tid is not None:
        with suppress(RuntimeError):
            importlib.import_module("kitty.fast_data_types").remove_timer(tid)


def schedule_autosave(
    boss: Any,
    tm: Any,
    *,
    key_hint: SessionKey | None = None,
) -> None:
    if tm is None or is_os_window_detaching(tm) or getattr(boss, "is_quitting", False):
        return
    os_wid = int(tm.os_window_id)
    key = key_hint or tm_session_key(tm)
    if key is None:
        return

    _cancel_autosave_timer(tm)
    add_timer = importlib.import_module("kitty.fast_data_types").add_timer

    def _fire(_timer_id: int | None) -> None:
        _autosave_timers.pop(os_wid, None)
        live_tm = boss.os_window_map.get(os_wid)
        if getattr(boss, "is_quitting", False) or is_os_window_detaching(live_tm):
            return
        snapshot = _snapshot_tab_manager(live_tm) if live_tm is not None else None
        _session_writer.enqueue_autosave(key, snapshot)

    _autosave_timers[os_wid] = add_timer(_fire, _AUTOSAVE_DEBOUNCE_SECONDS, False)


def launch_hc_window(
    boss: Any,
    key: SessionKey,
    hc_id: str,
    *,
    is_task: bool = True,
    cwd: str | None = None,
    location: str = "tab",
    src_win: Any = None,
    title: str | None = None,
) -> Any:
    launch_mod = importlib.import_module("kitty.launch")
    is_tab = location == "tab"
    target_tab = src_win.tabref() if src_win is not None else boss.active_tab

    launch_args = [
        f"--type={'tab' if is_tab else 'window'}",
        f"--var={USER_VAR_HC_SESSION}={key.display}",
        f"--var={USER_VAR_HC_ID}={hc_id}",
    ]
    if is_tab and title:
        launch_args.append(f"--tab-title={title}")
    if not is_tab and location != "default":
        launch_args.append(f"--location={location}")
    if not key.machine and cwd and os.path.isdir(cwd):
        launch_args.append(f"--cwd={cwd}")

    opts, _ = launch_mod.parse_launch_args(launch_args)
    hc_bin = find_hc_binary()
    cmd = (
        make_task_viewer_cmd(hc_bin, hc_id)
        if is_task
        else [hc_bin, "attach", "--history", str(history_lines()), hc_id]
    )
    return launch_mod.launch(
        boss,
        opts,
        cmd,
        target_tab=target_tab,
        force_target_tab=(not is_tab) and (target_tab is not None),
    )


def _best_jump_window_id(tm: Any, client: HerdrClient) -> int | None:
    terms_by_addr: dict[str, dict[str, Any]] = {}
    with suppress(*RECOVERABLE_ERRORS):
        terms_by_addr = client.terminals_by_addr(include_finished=True)
    active_win = getattr(tm, "active_window", None)
    best: tuple[int, int] | None = None
    for tab in getattr(tm, "tabs", ()):
        for w in tab:
            hc_id = window_hc_id(w)
            prio = max(
                hc_term_jump_priority(terms_by_addr.get(hc_id) if hc_id else None),
                1 if w is active_win else 0,
            )
            if prio > 0:
                cand = (prio, -int(w.id))
                if best is None or cand > best:
                    best = cand
    return -best[1] if best is not None else None


def open_session_in_new_kitty(boss: Any, key: SessionKey) -> None:
    existing_tm = find_open_session_tm(boss, key)
    if existing_tm is not None:
        if existing_tm is not getattr(boss, "active_tab_manager", None):
            jump_wid = _best_jump_window_id(existing_tm, HerdrClient())
            if jump_wid is not None:
                boss.set_active_window(jump_wid, switch_os_window_if_needed=True)
                return
        boss.focus_os_window(existing_tm.os_window_id)
        return

    store = WorkspaceStore()
    seen_hc_ids: set[str] = set()
    session, _ = build_or_create_session(store, key, seen_hc_ids=seen_hc_ids)
    note_reopened_seen_terminals(seen_hc_ids)
    os_window_id = int(boss.add_os_window(session))
    boss.focus_os_window(os_window_id)


def rename_session_in_kitty(
    boss: Any, old_key: SessionKey, new_name: str
) -> SessionKey:
    open_tm = find_open_session_tm(boss, old_key)
    if open_tm is not None:
        _cancel_autosave_timer(open_tm)
    cleaned = new_name.strip()
    keys: tuple[SessionKey, ...] = (
        (old_key, SessionKey(old_key.machine, cleaned))
        if cleaned and cleaned != old_key.name
        else (old_key,)
    )
    store = WorkspaceStore()
    new_key = _session_writer.run_sync(keys, lambda: store.rename(old_key, new_name))
    if open_tm is not None and new_key != old_key:
        for tab in getattr(open_tm, "tabs", ()):
            for w in tab:
                if window_session_key(w) == old_key:
                    w.set_user_var(USER_VAR_HC_SESSION, new_key.display)
        with suppress(RuntimeError):
            importlib.import_module("kitty.fast_data_types").set_os_window_title(
                int(open_tm.os_window_id), new_key.window_title
            )
        save_tm_session(open_tm, store, key_override=new_key)
    return new_key


def delete_session_in_kitty(boss: Any, key: SessionKey) -> None:
    open_tm = find_open_session_tm(boss, key)
    if open_tm is not None:
        mark_os_window_detaching(open_tm)
        _cancel_autosave_timer(open_tm)
    try:
        _session_writer.run_sync(key, lambda: WorkspaceStore().delete(key))
    except BaseException:
        if open_tm is not None:
            unmark_os_window_detaching(open_tm)
        raise
    if open_tm is not None:
        boss.mark_os_window_for_close(open_tm.os_window_id)
