from __future__ import annotations

import importlib
import os
import secrets
import signal
import threading
import time
import weakref
from contextlib import ExitStack, suppress
from typing import TYPE_CHECKING, Any, TypeVar

if TYPE_CHECKING:
    from collections.abc import Callable

from .common import (
    LABEL_KITTY_SEEN_MS,
    LABEL_KITTY_SESSION,
    OSC_UNSEEN_STATES,
    RECOVERABLE_ERRORS,
    USER_VAR_HC_HUB,
    USER_VAR_HC_ID,
    USER_VAR_HC_SESSION,
    SessionKey,
    SessionSnapshot,
    TabSnap,
    WindowSnap,
    addr_machine,
    history_lines,
    make_task_viewer_cmd,
    parse_session_spec,
    random_session_name,
    term_seen_ms,
)
from .layout import build_or_create_session
from .rpc import HerdrClient, find_hc_binary
from .store import WorkspaceStore

_AUTOSAVE_DEBOUNCE_SECONDS = 0.4
_REOPEN_SEEN_TTL_SECONDS = 10.0

_autosave_timers: dict[int, int] = {}
_detaching_tms: weakref.WeakSet[Any] = weakref.WeakSet()
_patched_bosses: weakref.WeakSet[Any] = weakref.WeakSet()
_pending_window_tags: dict[int, tuple[SessionKey, str, bool]] = {}
_window_had_unseen: dict[int, bool] = {}
_reopen_seen_deadline: dict[str, float] = {}
_mark_seen_lock = threading.Lock()
_mark_seen_in_flight: set[str] = set()
_hub_window_pids: dict[int, int] = {}
_last_session_os_wid: int | None = None


def register_pending_window_tag(
    window_id: int, key: SessionKey, hc_id: str, *, set_os_title: bool = False
) -> None:
    if window_id:
        _pending_window_tags[window_id] = (key, hc_id, set_os_title)


def pick_new_session_key(
    boss: Any, client: HerdrClient, machine: str | None
) -> SessionKey:
    used: set[str] = set()
    for tm in boss.all_tab_managers:
        if (k := tm_session_key(tm)) is not None and k.machine == machine:
            used.add(k.name)
    with suppress(*RECOVERABLE_ERRORS):
        for addr, term in client.terminals_by_addr(include_finished=True).items():
            if addr_machine(addr) == machine and (
                sname := str((term.get("labels") or {}).get(LABEL_KITTY_SESSION) or "")
            ):
                used.add(sname)
    for _ in range(32):
        cand = random_session_name()
        if cand not in used:
            return SessionKey(machine, cand)
    return SessionKey(machine, f"{random_session_name()}-{secrets.token_hex(2)}")


def ensure_herdr_hooks(boss: Any) -> None:
    if boss in _patched_bosses:
        return
    if hasattr(boss, "add_child"):
        orig_add_child = boss.add_child

        def _add_child(window: Any) -> None:
            orig_add_child(window)
            tag = _pending_window_tags.pop(int(window.id), None)
            if tag is not None:
                key, hc_id, set_os_title = tag
                window.set_user_var(USER_VAR_HC_SESSION, key.display)
                window.set_user_var(USER_VAR_HC_ID, hc_id)
                if set_os_title:
                    os_wid = int(window.os_window_id)
                    with suppress(RuntimeError):
                        importlib.import_module(
                            "kitty.fast_data_types"
                        ).set_os_window_title(os_wid, key.window_title)
                    note_last_session_os_window(os_wid)
                    _focus_and_hide_hub(boss, os_wid, force_hide=True)

        boss.add_child = _add_child

    _patched_bosses.add(boss)


def log_kitty_error(msg: str) -> None:
    importlib.import_module("kitty.utils").log_error(msg)


def mark_os_window_detaching(tm: Any) -> None:
    if tm is not None:
        _detaching_tms.add(tm)


def _unmark_os_window_detaching(tm: Any) -> None:
    if tm is not None:
        _detaching_tms.discard(tm)


def is_os_window_detaching(tm: Any) -> bool:
    return tm is not None and tm in _detaching_tms


def is_hub_window(window: Any) -> bool:
    return bool((getattr(window, "user_vars", None) or {}).get(USER_VAR_HC_HUB))


def _is_hub_tm(tm: Any) -> bool:
    if tm is None:
        return False
    return any(is_hub_window(w) for tab in getattr(tm, "tabs", ()) for w in tab)


def find_hub_tm(boss: Any) -> Any:
    for tm in boss.all_tab_managers:
        if _is_hub_tm(tm):
            return tm
    return None


def _signal_hub_pid(wid: int, sig: int) -> None:
    pid = _hub_window_pids.get(wid)
    if pid is None:
        return
    try:
        os.kill(pid, sig)
    except ProcessLookupError:
        _hub_window_pids.pop(wid, None)
    except PermissionError:
        pass


def register_hub_window(boss: Any, window_id: int, pid: int) -> None:
    if window_id <= 0 or pid <= 0:
        return
    _hub_window_pids[window_id] = pid
    win = boss.window_id_map.get(window_id)
    if win is not None and not getattr(win, "is_focused", True):
        _signal_hub_pid(window_id, signal.SIGUSR2)


def unregister_hub_window(window_id: int) -> None:
    _hub_window_pids.pop(window_id, None)


def notify_hub_focus(window: Any, focused: bool) -> None:
    _signal_hub_pid(int(window.id), signal.SIGUSR1 if focused else signal.SIGUSR2)


def notify_hub_refresh(boss: Any) -> None:
    for wid in list(_hub_window_pids):
        win = boss.window_id_map.get(wid)
        if win is None:
            _hub_window_pids.pop(wid, None)
            continue
        if getattr(win, "is_focused", False):
            _signal_hub_pid(wid, signal.SIGUSR1)


def note_last_session_os_window(os_window_id: int) -> None:
    global _last_session_os_wid
    _last_session_os_wid = os_window_id


def forget_os_window(os_window_id: int) -> None:
    global _last_session_os_wid
    if _last_session_os_wid == os_window_id:
        _last_session_os_wid = None


def focus_last_session(boss: Any) -> bool:
    if _last_session_os_wid is not None:
        tm = boss.os_window_map.get(_last_session_os_wid)
        if tm is not None and tm_session_key(tm) is not None:
            _focus_and_hide_hub(boss, int(tm.os_window_id))
            return True
    for tm in boss.all_tab_managers:
        if tm_session_key(tm) is not None:
            _focus_and_hide_hub(boss, int(tm.os_window_id))
            return True
    return False


def update_window_unseen_state(wid: int, has_unseen: bool) -> bool:
    prev = _window_had_unseen.get(wid, False)
    _window_had_unseen[wid] = has_unseen
    return prev


def forget_window_state(wid: int, hc_id: str | None = None) -> None:
    _window_had_unseen.pop(wid, None)
    if hc_id:
        _reopen_seen_deadline.pop(hc_id, None)


def _note_reopened_seen_terminals(hc_ids: set[str]) -> None:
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


def mark_hc_terminal_seen(hc_id: str) -> None:
    with _mark_seen_lock:
        if hc_id in _mark_seen_in_flight:
            return
        _mark_seen_in_flight.add(hc_id)

    def _run() -> None:
        client = HerdrClient()
        try:
            term = client.terminal_get(hc_id)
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
        except RECOVERABLE_ERRORS as exc:
            log_kitty_error(f"herdr mark-seen failed for {hc_id}: {exc}")
        finally:
            with _mark_seen_lock:
                _mark_seen_in_flight.discard(hc_id)

    threading.Thread(target=_run, daemon=True).start()


def window_hc_id(window: Any) -> str | None:
    hc_id = (getattr(window, "user_vars", None) or {}).get(USER_VAR_HC_ID)
    return str(hc_id) if hc_id else None


def window_screen_size(window: Any) -> tuple[int, int] | None:
    screen = getattr(window, "screen", None)
    if screen is None:
        return None
    return (max(20, int(screen.columns)), max(5, int(screen.lines)))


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


def _find_open_session_tm(boss: Any, key: SessionKey) -> Any:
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


def open_session_in_new_kitty(
    boss: Any, key: SessionKey, *, hide_hub: bool = True
) -> int:
    existing_tm = _find_open_session_tm(boss, key)
    if existing_tm is not None:
        os_wid = int(existing_tm.os_window_id)
        note_last_session_os_window(os_wid)
        if hide_hub:
            _focus_and_hide_hub(boss, os_wid)
        return os_wid

    store = WorkspaceStore()
    seen_hc_ids: set[str] = set()
    session = build_or_create_session(store, key, seen_hc_ids=seen_hc_ids)
    _note_reopened_seen_terminals(seen_hc_ids)
    os_window_id = int(boss.add_os_window(session))
    note_last_session_os_window(os_window_id)
    if hide_hub:
        _focus_and_hide_hub(boss, os_window_id)
    return os_window_id


def _create_hub_os_window(boss: Any) -> Any:
    launch_mod = importlib.import_module("kitty.launch")
    kitty_exe = importlib.import_module("kitty.constants").kitty_exe()
    opts, _ = launch_mod.parse_launch_args(
        [
            "--type=os-window",
            "--os-window-title=herdr",
            "--tab-title=herdr",
            "--title=herdr",
            f"--var={USER_VAR_HC_HUB}=1",
            f"--cwd={os.path.expanduser('~')}",
        ]
    )
    win = launch_mod.launch(
        boss,
        opts,
        [kitty_exe, "+kitten", "herdr/status.py"],
    )
    if win is not None:
        boss.focus_os_window(win.os_window_id)
    return win


def _set_hub_visible(os_wid: int, visible: bool) -> None:
    with suppress(RuntimeError):
        importlib.import_module("kitty.fast_data_types").toggle_os_window_visibility(
            os_wid, visible=visible, move_to_active_screen=visible
        )


def _notify_tm_hub_focus(hub_tm: Any, focused: bool) -> None:
    for tab in getattr(hub_tm, "tabs", ()):
        for w in tab:
            if is_hub_window(w):
                notify_hub_focus(w, focused)


def _hide_hub(boss: Any, *, force: bool = False) -> None:
    hub_tm = find_hub_tm(boss)
    if hub_tm is None:
        return
    if not force and not any(
        tm_session_key(tm) is not None for tm in boss.all_tab_managers
    ):
        return
    _set_hub_visible(int(hub_tm.os_window_id), False)
    _notify_tm_hub_focus(hub_tm, False)


def _focus_and_hide_hub(
    boss: Any, os_window_id: int, *, force_hide: bool = False
) -> None:
    fdt = importlib.import_module("kitty.fast_data_types")
    if getattr(fdt, "current_focused_os_window_id", lambda: 0)() == os_window_id:
        _hide_hub(boss, force=force_hide)
        return
    is_wayland = getattr(
        importlib.import_module("kitty.constants"), "is_wayland", lambda: False
    )
    if is_wayland() and hasattr(fdt, "run_with_activation_token"):
        hub_tm = find_hub_tm(boss)
        hub_os_wid = int(hub_tm.os_window_id) if hub_tm is not None else 0

        def _doit(token: str = "") -> None:
            fdt.focus_os_window(os_window_id, True, token)
            _hide_hub(boss, force=force_hide)

        if (hub_os_wid and fdt.run_with_activation_token(_doit, hub_os_wid)) or (
            fdt.run_with_activation_token(_doit)
        ):
            return
    boss.focus_os_window(os_window_id)
    _hide_hub(boss, force=force_hide)


def focus_window_in_kitty(boss: Any, window_id: int) -> None:
    os_wid = boss.set_active_window(window_id, switch_os_window_if_needed=False)
    if os_wid is not None:
        note_last_session_os_window(int(os_wid))
        _focus_and_hide_hub(boss, int(os_wid))


def open_or_focus_hub(boss: Any, *, toggle: bool = False) -> None:
    ensure_herdr_hooks(boss)
    active_tm = getattr(boss, "active_tab_manager", None)
    if toggle and _is_hub_tm(active_tm):
        focus_last_session(boss)
        return
    if active_tm is not None and tm_session_key(active_tm) is not None:
        note_last_session_os_window(int(active_tm.os_window_id))
    hub_tm = find_hub_tm(boss)
    if hub_tm is not None:
        _set_hub_visible(int(hub_tm.os_window_id), True)
        boss.focus_os_window(hub_tm.os_window_id)
        _notify_tm_hub_focus(hub_tm, True)
        return
    _create_hub_os_window(boss)


def attach_hc_in_session(
    boss: Any,
    key: SessionKey,
    hc_id: str,
    *,
    is_task: bool = True,
    cwd: str | None = None,
    title: str | None = None,
) -> None:
    tm = _find_open_session_tm(boss, key)
    if tm is None:
        open_session_in_new_kitty(boss, key, hide_hub=False)
        tm = _find_open_session_tm(boss, key)
        if tm is None:
            return
    os_wid = int(tm.os_window_id)
    for tab in getattr(tm, "tabs", ()):
        for w in tab:
            if window_hc_id(w) == hc_id:
                boss.set_active_window(w.id, switch_os_window_if_needed=False)
                _focus_and_hide_hub(boss, os_wid)
                return
    anchor = getattr(tm, "active_window", None)
    if anchor is None:
        for tab in getattr(tm, "tabs", ()):
            anchor = getattr(tab, "active_window", None) or next(iter(tab), None)
            if anchor is not None:
                break
    new_win = launch_hc_window(
        boss,
        key,
        hc_id,
        is_task=is_task,
        cwd=cwd,
        src_win=anchor,
        title=title,
    )
    if new_win is not None:
        boss.set_active_window(new_win.id, switch_os_window_if_needed=False)
    _focus_and_hide_hub(boss, os_wid)


def rename_session_in_kitty(
    boss: Any, old_key: SessionKey, new_name: str
) -> SessionKey:
    open_tm = _find_open_session_tm(boss, old_key)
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
    open_tm = _find_open_session_tm(boss, key)
    if open_tm is not None:
        mark_os_window_detaching(open_tm)
        _cancel_autosave_timer(open_tm)
    try:
        _session_writer.run_sync(key, lambda: WorkspaceStore().delete(key))
    except BaseException:
        if open_tm is not None:
            _unmark_os_window_detaching(open_tm)
        raise
    if open_tm is not None:
        forget_os_window(int(open_tm.os_window_id))
        boss.mark_os_window_for_close(open_tm.os_window_id)
