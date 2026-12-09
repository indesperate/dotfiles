from __future__ import annotations

import importlib
import os
import secrets
import threading
import time
import weakref
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from typing import TYPE_CHECKING, Any, TypeVar

from .common import (
    HOME,
    HUB_MIN_ROWS,
    HUB_VIEW_INBOX,
    HUB_VIEW_TREE,
    INBOX_SECTIONS,
    LABEL_KITTY_SESSION,
    OSC_UNSEEN_STATES,
    RECOVERABLE_ERRORS,
    SHELL_BIN_NAMES,
    USER_VAR_HC_ACTION,
    USER_VAR_HC_ID,
    USER_VAR_HC_SESSION,
    WRAPPER_TITLES,
    SessionKey,
    SessionSnapshot,
    StatusEntry,
    StatusSnapshot,
    TabInfo,
    TabSnap,
    WindowSnap,
    addr_machine,
    clamp_hub_rows,
    decode_hub_osc_value,
    encode_hub_hidden_dcs,
    encode_hub_peek_dcs,
    encode_hub_reply_dcs,
    encode_hub_snapshot_dcs,
    encode_kitty_cmd,
    hc_term_osc_records,
    listing_machine_states,
    listing_terms_by_addr,
    log_kitty_error,
    make_attach_exec_prefix,
    make_pane_cmd,
    normalize_hub_view,
    parse_session_spec,
    random_session_name,
    short_cwd,
    snapshot_layout_payload,
    split_session_display,
    tab_info_from_snap,
    term_cwd,
    term_is_live_with_pid,
    term_is_restorable,
    term_is_task,
    term_label_session,
    term_root_state,
    term_session_name,
    term_status_token,
    term_window_titles,
    validate_session_name,
)
from .hub import HubWindowManager
from .layout import build_or_create_session
from .rpc import HcEventSubscriber, HerdrClient, HerdrRPCError, find_hc_binary
from .store import WorkspaceStore

if TYPE_CHECKING:
    import socket
    from collections.abc import Callable, Iterable, Iterator, Sequence

_T = TypeVar("_T")

_AUTOSAVE_DEBOUNCE_SECONDS = 1.0
_HUB_DEBOUNCE_SECONDS = 0.05
_HUB_FOCUS_REFRESH_MIN_INTERVAL_SECONDS = 0.25
_DROPPED_SESSION_TTL_SECONDS = 60.0
_DETACHED_SNAPS_TTL_SECONDS = 10.0
_GIL_PUMP_KICK_SECONDS = 0.005
_GIL_PUMP_FAST_INTERVAL_SECONDS = 0.02
_GIL_PUMP_IDLE_INTERVAL_SECONDS = 0.25
_GIL_PUMP_FAST_YIELD_SECONDS = 0.002
_GIL_PUMP_IDLE_YIELD_SECONDS = 0.001
_GIL_PUMP_BURST_SECONDS = 0.3

_OSC_URGENCY = {"blocked": 4, "error": 3, "done": 2, "working": 1, "idle": 0}
_OSC_STATE_ORDER = ("blocked", "error", "done", "working", "seen", "idle")
_OSC_KNOWN_STATES = frozenset(_OSC_STATE_ORDER)
_TASK_ORDER = {"running": 0, "failed": 1, "finished": 2}
_MACHINE_ORDER = {"needs_login": 0, "unreachable": 1, "connecting": 2, "connected": 3}

_engines: weakref.WeakKeyDictionary[Any, HerdrEngine] = weakref.WeakKeyDictionary()


def _fdt() -> Any:
    return importlib.import_module("kitty.fast_data_types")


def _term_is_lost(term: dict[str, Any]) -> bool:
    return term.get("state") == "live" and (
        term.get("pid") is None or term.get("reason") is not None
    )


def _session_cwd(panes: Sequence[StatusEntry]) -> str:
    counts: dict[str, int] = {}
    best: dict[str, tuple[tuple[int, int, int, int], str]] = {}
    for idx, pane in enumerate(panes):
        short = short_cwd(pane.cwd)
        if not short:
            continue
        counts[short] = counts.get(short, 0) + 1
        rank = (
            0 if pane.is_open else 1,
            0 if pane.kind != "task" else 1,
            len(pane.cwd.rstrip("/")),
            idx,
        )
        if short not in best or rank < best[short][0]:
            best[short] = (rank, pane.cwd)
    if not counts:
        return ""
    winner = min(counts, key=lambda s: (-counts[s], best[s][0]))
    return best[winner][1]


def _format_cmd(term: dict[str, Any]) -> str:
    fg = term.get("foreground") or {}
    if fg_argv := fg.get("argv"):
        parts = [str(x) for x in fg_argv]
        return " ".join([os.path.basename(parts[0]), *parts[1:]])
    if fg_name := fg.get("name"):
        return str(fg_name)
    if argv := term.get("argv"):
        parts = [str(x) for x in argv]
        if (
            len(parts) >= 3
            and os.path.basename(parts[0]) in SHELL_BIN_NAMES
            and parts[1] in ("-c", "-lc")
        ):
            return parts[2]
        return " ".join([os.path.basename(parts[0]), *parts[1:]])
    return str(term.get("title") or "")


def _osc_record_state(rec: dict[str, Any], *, default: str = "idle") -> str:
    return "seen" if rec.get("seen") else str(rec.get("state") or default)


def _osc_bucket(urg: int) -> int:
    if urg >= _OSC_URGENCY["error"]:
        return 0
    if urg == _OSC_URGENCY["working"]:
        return 1
    return 2


def _task_bucket(task_state: str) -> tuple[int, int]:
    if task_state == "running":
        return 1, 1
    if task_state == "failed":
        return 2, 2
    return 2, 1


def _session_sort_key(session: str) -> tuple[int, str, str]:
    if not session:
        return (2, "", "")
    machine, name = split_session_display(session)
    return (1, machine, name) if machine else (0, "", name)


def _build_osc_group(
    records: list[dict[str, Any]],
    *,
    key_prefix: str,
    session: str,
    tab_title: str,
    cwd: str,
    window_id: int | None,
    hc_id: str,
) -> tuple[int, int, list[StatusEntry]]:
    urg = max(
        (
            0 if r.get("seen") else _OSC_URGENCY.get(str(r.get("state") or "idle"), 0)
            for r in records
        ),
        default=0,
    )
    bucket_ord = _osc_bucket(urg)
    entries = [
        StatusEntry(
            key=f"osc:{key_prefix}:{rid}",
            section="osc",
            state=str(rec.get("state") or "idle"),
            kind=str(rec["kind"]) if rec.get("kind") else None,
            progress=int(p) if (p := rec.get("progress")) is not None else None,
            app=str(rec.get("app") or ""),
            record_id=rid,
            title=str(rec.get("title") or ""),
            msg=str(rec.get("msg") or ""),
            session=session,
            tab_title=tab_title,
            cwd=cwd,
            window_id=window_id,
            hc_id=hc_id,
            seen=bool(rec.get("seen")),
        )
        for rec in records
        for rid in (str(rec.get("id") or ""),)
    ]
    entries.sort(
        key=lambda e: (
            bool(e.record_id),
            e.record_id,
            0 if e.seen else -_OSC_URGENCY.get(e.state, 0),
        )
    )
    return bucket_ord, urg, entries


def _resolve_term_session(
    addr: str,
    terms_by_addr: dict[str, dict[str, Any]],
    win_by_hc_id: dict[str, dict[str, Any]],
) -> str:
    open_info = win_by_hc_id.get(addr)
    if open_info and open_info.get("session"):
        return str(open_info["session"])
    if sess_name := term_session_name(addr, terms_by_addr):
        return SessionKey(addr_machine(addr), sess_name).display
    return ""


def build_status_snapshot(
    open_sessions: set[str],
    win_by_hc_id: dict[str, dict[str, Any]],
    hc_listing: dict[str, Any] | None,
    *,
    is_seen: Callable[[dict[str, Any]], bool] | None = None,
    session_tabs: dict[str, list[TabInfo]] | None = None,
    error: str = "",
) -> StatusSnapshot:
    terms_by_addr = listing_terms_by_addr(hc_listing)

    session_osc: dict[str, Counter[str]] = {}
    inbox_groups: list[
        tuple[int, int, tuple[int, str, str], int, str, list[StatusEntry]]
    ] = []
    session_panes: dict[str, list[StatusEntry]] = {}
    sess_counts: dict[str, dict[str, int]] = {}

    for addr, term in terms_by_addr.items():
        t_state = str(term.get("state") or "")
        is_task = term_is_task(term)
        cwd = term_cwd(term)
        exit_code = int(ec) if (ec := term.get("exit_code")) is not None else None
        task_state = (
            (
                "running"
                if t_state == "live"
                else ("failed" if exit_code not in (None, 0) else "finished")
            )
            if is_task
            else ""
        )
        open_info = win_by_hc_id.get(addr)
        session = _resolve_term_session(addr, terms_by_addr, win_by_hc_id)

        if session:
            sc = sess_counts.setdefault(
                session, {"live": 0, "running": 0, "failed": 0, "finished": 0}
            )
            if is_task:
                sc[task_state] += 1
            elif t_state == "live":
                sc["live"] += 1

        tab_title = str(open_info["tab_title"]) if open_info else ""
        open_wid = int(open_info["window_id"]) if open_info else None
        root_seen = is_seen(term) if is_seen is not None else False
        hc_recs = (
            hc_term_osc_records(term, root_seen=root_seen) if t_state == "live" else []
        )
        if hc_recs:
            if session:
                session_osc.setdefault(session, Counter()).update(
                    st
                    for r in hc_recs
                    if (st := _osc_record_state(r)) in _OSC_KNOWN_STATES
                )
            b_ord, urg, grp = _build_osc_group(
                hc_recs,
                key_prefix=str(open_wid) if open_wid is not None else addr,
                session=session,
                tab_title=tab_title,
                cwd=cwd,
                window_id=open_wid,
                hc_id=addr,
            )
            inbox_groups.append(
                (
                    b_ord,
                    -urg,
                    _session_sort_key(session),
                    0 if open_wid is not None else 1,
                    f"{open_wid:08d}" if open_wid is not None else addr,
                    grp,
                )
            )

        cmd = _format_cmd(term)
        if is_task:
            title = cmd or tab_title or addr
            b_ord, sub_ord = _task_bucket(task_state)
            inbox_groups.append(
                (
                    b_ord,
                    -sub_ord,
                    _session_sort_key(session),
                    0 if open_wid is not None else 1,
                    f"task:{addr}",
                    [
                        StatusEntry(
                            key=f"task:{addr}",
                            section="task",
                            state=task_state,
                            title=title,
                            session=session,
                            tab_title=tab_title,
                            cwd=cwd,
                            window_id=open_wid,
                            hc_id=addr,
                            exit_code=exit_code,
                        )
                    ],
                )
            )
            if session:
                session_panes.setdefault(session, []).append(
                    StatusEntry(
                        key=f"pane:{addr}",
                        section="pane",
                        state=task_state,
                        kind="task",
                        title=title,
                        session=session,
                        tab_title=tab_title,
                        cwd=cwd,
                        window_id=open_wid,
                        hc_id=addr,
                        exit_code=exit_code,
                    )
                )
        elif t_state == "live" and session:
            root_rec = next((r for r in hc_recs if not r.get("id")), None)
            pane_osc_state = _osc_record_state(root_rec, default="") if root_rec else ""
            session_panes.setdefault(session, []).append(
                StatusEntry(
                    key=f"pane:{addr}",
                    section="pane",
                    state=pane_osc_state or "live",
                    kind="terminal",
                    app=str(root_rec.get("app") or "") if root_rec else "",
                    title=cmd
                    or (str(open_info["window_title"]) if open_info else "")
                    or addr,
                    session=session,
                    tab_title=tab_title,
                    cwd=cwd,
                    window_id=open_wid,
                    hc_id=addr,
                    seen=bool(root_rec.get("seen")) if root_rec else False,
                )
            )

    for panes in session_panes.values():
        panes.sort(
            key=lambda e: (
                0 if e.kind != "task" else 1,
                not e.is_open,
                _TASK_ORDER.get(e.state, 9),
                e.tab_title,
                e.hc_id,
            )
        )

    inbox_entries = [
        e
        for _, _, _, _, _, grp in sorted(inbox_groups, key=lambda g: g[:5])
        for e in grp
    ]

    sessions_by_machine: dict[
        str | None, list[tuple[tuple[int, int, int, str], StatusEntry]]
    ] = {}
    for sname in open_sessions | set(sess_counts):
        sc = sess_counts.get(
            sname, {"live": 0, "running": 0, "failed": 0, "finished": 0}
        )
        osc_counts = session_osc.get(sname) or Counter()
        is_open = sname in open_sessions
        total_live = sc["live"] + sc["running"]
        has_tasks = (sc["failed"] + sc["running"] + sc["finished"]) > 0
        merged_counts = {
            "blocked": osc_counts["blocked"],
            "error": osc_counts["error"] + sc["failed"],
            "done": osc_counts["done"] + sc["finished"],
            "working": osc_counts["working"] + sc["running"],
            "seen": osc_counts["seen"],
            "idle": osc_counts["idle"],
        }
        status_counts = tuple(
            (st, cnt) for st in _OSC_STATE_ORDER if (cnt := merged_counts[st])
        )
        has_urgent = merged_counts["blocked"] > 0 or merged_counts["error"] > 0
        machine_key, short_name = split_session_display(sname)
        scwd = _session_cwd(session_panes.get(sname) or ())
        sessions_by_machine.setdefault(machine_key, []).append(
            (
                (
                    0 if has_urgent else 1,
                    0 if is_open else 1,
                    -(total_live + sc["failed"] + sc["finished"]),
                    short_name,
                ),
                StatusEntry(
                    key=f"session:{sname}",
                    section="session",
                    state="open" if is_open else "detached",
                    title="empty" if (not has_tasks and total_live == 0) else "",
                    session=sname,
                    cwd=scwd,
                    status_counts=status_counts,
                    live_count=total_live,
                ),
            )
        )

    remote_machines_by_name: dict[str, StatusEntry] = {}
    for m in (hc_listing or {}).get("machines") or []:
        name = str(m.get("name") or "")
        if not name:
            continue
        state = str(m.get("state") or "unreachable")
        why = str(m.get("why") or "")
        detail = "" if state == "connected" else (why or state)
        remote_machines_by_name[name] = StatusEntry(
            key=f"machine:{name}",
            section="machine",
            state=state,
            title=name,
            msg=detail,
        )
    for mname in sessions_by_machine:
        if mname is not None and mname not in remote_machines_by_name:
            remote_machines_by_name[mname] = StatusEntry(
                key=f"machine:{mname}",
                section="machine",
                state="unreachable",
                title=mname,
            )

    def _remote_sort_key(machine: StatusEntry) -> tuple[int, int, int, int, str]:
        rows = sessions_by_machine.get(machine.title) or []
        return (
            0 if any(r[0][0] == 0 for r in rows) else 1,
            0 if any(r[0][1] == 0 for r in rows) else 1,
            0 if rows else 1,
            _MACHINE_ORDER.get(machine.state, 9),
            machine.title,
        )

    local_machine = StatusEntry(
        key="machine:local",
        section="machine",
        state="connected",
        title="local",
    )
    ordered_machines = [
        local_machine,
        *sorted(remote_machines_by_name.values(), key=_remote_sort_key),
    ]
    tree_entries: list[StatusEntry] = []
    for m_entry in ordered_machines:
        tree_entries.append(m_entry)
        machine_key = None if m_entry.title == "local" else m_entry.title
        tree_entries.extend(
            e
            for _, e in sorted(
                sessions_by_machine.get(machine_key) or (), key=lambda x: x[0]
            )
        )

    return StatusSnapshot(
        entries=[*inbox_entries, *tree_entries],
        session_panes=session_panes,
        session_tabs=dict(session_tabs) if session_tabs else {},
        error=error,
    )


class HerdrEngine:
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
        self.hub = hub or HubWindowManager(boss, on_hidden=self._notify_hub_hidden)

        self._seen_turn_ms: dict[str, tuple[int, int]] = {}
        self._window_had_unseen: dict[int, bool] = {}
        self._reopen_seen: set[str] = set()
        self._sync_seen_addrs: set[str] = set()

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

        self._wake_lock = threading.Lock()
        self._wake_sock: socket.socket | None = None
        self._wake_frame = encode_kitty_cmd(
            "action",
            {"action": "kitten launch_wrapper.py engine-tick"},
            no_response=True,
        )

        self._hub_debounce_timer: int | None = None
        self._gil_pump_timer: int | None = None
        self._gil_pump_delay = float("inf")
        self._gil_burst_until = 0.0
        self._last_hub_push_at = 0.0
        self._hub_state_lock = threading.Lock()
        self._ready_hub_wids: set[int] = set()
        self._hub_last_snapshot: StatusSnapshot | None = None
        self._hub_immediate_push = False
        self._detached_snaps_cache: dict[
            str | None, tuple[float, dict[str, SessionSnapshot]]
        ] = {}
        self._hub_push_lock = threading.Lock()
        self._hub_push_in_flight = False
        self._hub_push_pending = False
        self._hub_push_shown = False
        self._hub_push_view: str | None = None
        self._hub_push_target_wid: int | None = None
        self._hub_push_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="herdr-hub"
        )
        self._action_lock = threading.Lock()
        self._action_in_flight = 0
        self._action_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="herdr-act"
        )

    def _start_wake_peer(self) -> None:
        if self._wake_sock is not None:
            return
        add_fd_rc = getattr(self.boss, "add_fd_based_remote_control", None)
        if not callable(add_fd_rc):
            return
        try:
            sock = add_fd_rc()
            with suppress(OSError, AttributeError):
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
        if self.client.in_flight > 0:
            return True
        with self._action_lock:
            if self._action_in_flight > 0:
                return True
        with self._hub_push_lock:
            if self._hub_push_in_flight or self._hub_push_pending:
                return True
        with self._save_lock:
            if self._save_in_flight or self._pending_saves:
                return True
        if self.is_hub_visible() or self.has_pending_recovery():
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
            fdt = _fdt()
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
        with self._hub_state_lock:
            has_cached = self._hub_last_snapshot is not None
        with self._hub_push_lock:
            in_flight = self._hub_push_in_flight
        if not has_cached and not in_flight:
            self.push_hub_snapshot()

    def _schedule_timer(
        self, interval: float, callback: Callable[[int | None], None]
    ) -> int | None:
        try:
            return int(_fdt().add_timer(callback, interval, False))
        except (ImportError, RuntimeError):
            callback(None)
            return None

    def _cancel_timer(self, timer_id: int | None) -> None:
        if timer_id is not None:
            with suppress(ImportError, RuntimeError):
                _fdt().remove_timer(timer_id)

    def _cancel_timer_attr(self, *attrs: str) -> None:
        for attr in attrs:
            self._cancel_timer(getattr(self, attr))
            setattr(self, attr, None)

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
        if clean_default and getattr(window, "default_title", None) in (
            None,
            "",
            *WRAPPER_TITLES,
        ):
            with suppress(AttributeError):
                window.default_title = clean_default
        if getattr(window, "override_title", None):
            return
        cur_child = getattr(window, "child_title", None)
        if (
            (cur_child is None or cur_child in ("", *WRAPPER_TITLES))
            and hasattr(window, "child_title")
            and hasattr(window, "title_updated")
        ):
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

    @staticmethod
    def _iter_tm_windows(tm: Any) -> Iterator[Any]:
        for tab in tm.tabs:
            yield from tab

    def _iter_all_windows(self) -> Iterator[Any]:
        for tm in self.boss.all_tab_managers:
            yield from self._iter_tm_windows(tm)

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

    def tm_session_key(self, tm: Any) -> SessionKey | None:
        if tm is None or tm in self._detaching_tms:
            return None
        for w in self._iter_tm_windows(tm):
            if self.is_hub_window(w):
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
                if not self.is_hub_window(w) and self.window_hc_id(w) == hc_id
            ),
            None,
        )

    def _is_window_focused(self, window: Any) -> bool:
        if window is None or self.boss.active_window is not window:
            return False
        with suppress(ImportError, RuntimeError):
            return int(_fdt().current_focused_os_window_id()) == int(
                window.os_window_id
            )
        return bool(window.is_focused)

    def note_last_session_os_window(self, os_window_id: int) -> None:
        self._last_session_os_wid = os_window_id

    def forget_os_window(self, os_window_id: int) -> None:
        if self._last_session_os_wid == os_window_id:
            self._last_session_os_wid = None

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

    def on_cwd_change(self, window: Any, data: dict[str, Any]) -> None:
        if cwd := str(data.get("cwd") or ""):
            self._window_cwds[int(window.id)] = cwd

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

    def _advance_seen(self, hc_id: str, token: tuple[int, int]) -> None:
        prev = self._seen_turn_ms.get(hc_id)
        if prev is None or token > prev:
            self._seen_turn_ms[hc_id] = token

    def mark_terminal_seen(
        self, hc_id: str, token: tuple[int, int] | None = None
    ) -> None:
        if not hc_id:
            return
        resolved = token if token is not None else self.subscriber.term_token(hc_id)
        if resolved is not None:
            self._advance_seen(hc_id, resolved)
        # Sync once against the next terminal.list in case OSC 7501 arrived ahead of hc events.
        self._sync_seen_addrs.add(hc_id)

    def is_terminal_seen(self, term: dict[str, Any]) -> bool:
        if term_root_state(term) not in OSC_UNSEEN_STATES:
            return False
        seen = self._seen_turn_ms.get(str(term.get("address") or ""))
        return seen is not None and term_status_token(term) <= seen

    def on_focus_change(self, window: Any, data: dict[str, Any]) -> None:
        focused = bool(data.get("focused"))
        if self.is_hub_window(window):
            if focused:
                with self._hub_push_lock:
                    in_flight = self._hub_push_in_flight
                if (
                    not in_flight
                    and time.monotonic() - self._last_hub_push_at
                    > _HUB_FOCUS_REFRESH_MIN_INTERVAL_SECONDS
                ):
                    self.push_hub_snapshot(shown=False)
            return
        if not focused:
            return
        # Clicking or focusing a pane behind a floating Hub dismisses the Hub cleanly.
        self.hub.hide_in_os_window(int(window.os_window_id))
        key, hc_id = self._ensure_window_bound(window)
        if key is not None or self.tm_session_key(self._window_tm(window)) is not None:
            self.note_last_session_os_window(int(window.os_window_id))
        if hc_id:
            self.mark_terminal_seen(hc_id)

    def on_program_status_change(self, window: Any, data: dict[str, Any]) -> None:
        hc_id = self.window_hc_id(window)
        if not hc_id:
            return
        wid = int(window.id)
        recs = data.get("program_status") or []
        has_unseen = any(str(r.get("state") or "") in OSC_UNSEEN_STATES for r in recs)
        prev_unseen = self._window_had_unseen.get(wid, False)
        self._window_had_unseen[wid] = has_unseen

        if has_unseen:
            if hc_id in self._reopen_seen:
                self._reopen_seen.discard(hc_id)
                self._window_had_unseen[wid] = False
                window.program_status_seen_by_user()
                return
            if self._is_window_focused(window):
                self.mark_terminal_seen(hc_id)
            else:
                self._sync_seen_addrs.discard(hc_id)
        else:
            self._reopen_seen.discard(hc_id)
            if prev_unseen:
                self.mark_terminal_seen(hc_id)

        if self.is_hub_visible():
            self.schedule_hub_push()

    def on_resize(self, window: Any, _data: dict[str, Any]) -> None:
        if self.is_hub_window(window):
            return
        if self.window_hc_id(window):
            self.schedule_autosave(
                self.boss.os_window_map.get(window.os_window_id), reset=True
            )

    def on_tab_bar_dirty(self, window: Any, data: dict[str, Any]) -> None:
        tm = data.get("tab_manager") or self._window_tm(window)
        if self.tm_session_key(tm) is not None:
            self.schedule_autosave(tm, reset=False)

    def _snapshot_tab_manager(self, tm: Any) -> SessionSnapshot:
        tabs_data: list[TabSnap] = []
        active_tab = tm.active_tab
        active_tab_index = 0

        for tab in tm.tabs:
            windows_data: list[WindowSnap] = []
            tab_windows = getattr(tab, "windows", None)
            active_window = (
                getattr(tab_windows, "active_main_window", None) or tab.active_window
            )
            active_hc_id: str | None = None

            for w in tab:
                if self.is_hub_window(w):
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

    def _cancel_autosave_timer(self, tm: Any) -> None:
        if tm is None:
            return
        tid = self._autosave_timers.pop(int(tm.os_window_id), None)
        self._cancel_timer(tid)

    def schedule_autosave(
        self,
        tm: Any,
        *,
        key_hint: SessionKey | None = None,
        reset: bool = True,
    ) -> None:
        if (
            tm is None
            or tm in self._detaching_tms
            or self.boss.is_quitting
            or self._shutting_down
        ):
            return
        os_wid = int(tm.os_window_id)
        if not reset and os_wid in self._autosave_timers:
            return
        key = key_hint or self.tm_session_key(tm)
        if key is None or key in self._dropped_panes:
            return

        self._cancel_autosave_timer(tm)

        def _fire(_timer_id: int | None) -> None:
            self._autosave_timers.pop(os_wid, None)
            live_tm = self.boss.os_window_map.get(os_wid)
            if (
                self._shutting_down
                or self.boss.is_quitting
                or live_tm is None
                or live_tm in self._detaching_tms
                or key in self._dropped_panes
            ):
                return
            snap = self._snapshot_tab_manager(live_tm)
            if not snap["tabs"]:
                return
            layout_payload = snapshot_layout_payload(snap)
            if self._last_saved_layout.get(key) == layout_payload:
                return
            self._last_saved_layout[key] = layout_payload
            full_snap: SessionSnapshot = {
                **snap,
                "updated_ms": int(time.time() * 1000),
            }
            with self._save_lock:
                self._pending_saves[key] = full_snap
            self._save_executor.submit(self._flush_saves)
            self._kick_gil_pump()

        tid = self._schedule_timer(_AUTOSAVE_DEBOUNCE_SECONDS, _fire)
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
                    self.store.save_snapshot(key, snap)
                except RECOVERABLE_ERRORS as exc:
                    self._last_saved_layout.pop(key, None)
                    log_kitty_error(f"herdr autosave failed for {key.display}: {exc}")
        finally:
            with self._save_lock:
                self._save_in_flight = False

    def _run_store_sync(self, keys: Iterable[SessionKey], fn: Callable[[], _T]) -> _T:
        with self._save_lock:
            for key in keys:
                self._pending_saves.pop(key, None)
        return self._save_executor.submit(fn).result()

    def save_on_detach(
        self, tm: Any, key: SessionKey, *, updated_ms: int | None = None
    ) -> None:
        self._cancel_autosave_timer(tm)
        snap = self._snapshot_tab_manager(tm)
        if not snap["tabs"]:
            return
        self._last_saved_layout[key] = snapshot_layout_payload(snap)
        full_snap: SessionSnapshot = {
            **snap,
            "updated_ms": int(time.time() * 1000) if updated_ms is None else updated_ms,
        }
        self._run_store_sync(
            (key,), lambda: self.store.save_snapshot(key, full_snap, touch=True)
        )

    def drop_snapshot_sync(self, key: SessionKey) -> None:
        self._last_saved_layout.pop(key, None)
        self._run_store_sync((key,), lambda: self.store.drop_snapshot(key))

    def has_pending_recovery(self) -> bool:
        self._prune_dropped_sessions()
        return bool(self._dropped_panes or self._recently_dropped_sessions)

    def _clear_session_recovery(self, key: SessionKey) -> None:
        self._recently_dropped_sessions.pop(key, None)
        self._dropped_panes.pop(key, None)

    def _discard_dropped_pane(self, key: SessionKey, hc_id: str) -> None:
        if dropped := self._dropped_panes.get(key):
            dropped.discard(hc_id)
            if not dropped:
                self._dropped_panes.pop(key, None)

    def _prune_dropped_sessions(self) -> None:
        ts = time.monotonic()
        for key, dropped_at in list(self._recently_dropped_sessions.items()):
            if ts - dropped_at > _DROPPED_SESSION_TTL_SECONDS:
                self._recently_dropped_sessions.pop(key, None)
                if self._find_open_session_tm(key) is None:
                    self._dropped_panes.pop(key, None)

    def _is_stream_loss(self, key: SessionKey, hc_id: str) -> bool:
        if self.subscriber.is_lost_or_restarted(hc_id):
            return True
        if key.machine is not None:
            try:
                listing = self.client.terminal_list(include_finished=True)
            except RECOVERABLE_ERRORS:
                return True
            if listing_machine_states(listing).get(key.machine) != "connected":
                return True
            term = listing_terms_by_addr(listing).get(hc_id)
            return _term_is_lost(term) if term is not None else False
        try:
            term = self.client.terminal_get(
                hc_id, timeout=HerdrClient.REMOTE_CWD_TIMEOUT
            )
        except HerdrRPCError:
            return False
        except RECOVERABLE_ERRORS:
            return True
        return _term_is_lost(term)

    def on_close(self, window: Any, data: dict[str, Any]) -> None:
        wid = int(window.id)
        win_key, hc_id = self._ensure_window_bound(window)
        self._window_had_unseen.pop(wid, None)
        self._window_cwds.pop(wid, None)
        if hc_id:
            self._reopen_seen.discard(hc_id)
            self._sync_seen_addrs.discard(hc_id)

        if self.is_hub_window(window):
            with self._hub_state_lock:
                self._ready_hub_wids.discard(wid)
            return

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
            self._clear_session_recovery(key)
            try:
                self.save_on_detach(tm, key)
            except RECOVERABLE_ERRORS as exc:
                log_kitty_error(f"herdr on_close save failed: {exc}")
            if self.is_hub_visible():
                self.schedule_hub_push()
            return

        if reason == "window" and hc_id:
            other_hc_windows = any(
                w is not window and not self.is_hub_window(w) and self.window_hc_id(w)
                for w in self._iter_tm_windows(tm)
            )
            if cause == "program_exit" and self._is_stream_loss(key, hc_id):
                # Preserve pre-drop layout untouched so recovery can reattach or reopen cleanly.
                self._cancel_autosave_timer(tm)
                self._dropped_panes.setdefault(key, set()).add(hc_id)
                if not other_hc_windows:
                    self._detaching_tms.add(tm)
                    self.forget_os_window(int(window.os_window_id))
                    self._recently_dropped_sessions[key] = time.monotonic()
                if self.is_hub_visible():
                    self.schedule_hub_push()
                return

            if cause == "closed":
                try:
                    self.client.terminal_kill(hc_id, remove=True)
                except RECOVERABLE_ERRORS as exc:
                    log_kitty_error(f"herdr on_close kill failed for {hc_id}: {exc}")
                self._discard_dropped_pane(key, hc_id)

            if other_hc_windows:
                self.schedule_autosave(tm, key_hint=key, reset=True)
            else:
                self._cancel_autosave_timer(tm)
                self.forget_os_window(int(window.os_window_id))
                self._clear_session_recovery(key)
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

    def shutdown(self) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
        for tid in list(self._autosave_timers.values()):
            self._cancel_timer(tid)
        self._autosave_timers.clear()
        self._cancel_timer_attr(
            "_hub_debounce_timer",
            "_pending_flush_timer",
            "_gil_pump_timer",
        )
        self._gil_pump_delay = float("inf")

        self._stop_wake_peer()
        self.subscriber.stop()
        self._save_executor.shutdown(wait=True)
        self._hub_push_executor.shutdown(wait=False)
        self._action_executor.shutdown(wait=False)
        self.client.close()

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
                _fdt().request_attention(target_os_wid)

    def _find_last_session_tm(self) -> Any:
        for tm, _ in self._iter_session_tms():
            return tm
        return None

    def _find_last_session_os_window_id(self) -> int | None:
        tm = self._find_last_session_tm()
        return int(tm.os_window_id) if tm is not None else None

    def _attention_os_window_id(self) -> int:
        if (os_wid := self._find_last_session_os_window_id()) is not None:
            return os_wid
        tm = self.boss.active_tab_manager
        return int(tm.os_window_id) if tm is not None else 0

    def _recovery_key_for_addr(self, addr: str) -> SessionKey | None:
        for key, addrs in self._dropped_panes.items():
            if addr in addrs:
                return key
        if sess_name := self.subscriber.session_for_addr(addr):
            return SessionKey(addr_machine(addr), sess_name)
        return None

    def _anchor_window_in_tm(self, tm: Any, window_id: int | None = None) -> Any:
        if window_id is not None:
            win = self.boss.window_id_map.get(window_id)
            if (
                win is not None
                and not self.is_hub_window(win)
                and int(win.os_window_id) == int(tm.os_window_id)
            ):
                return win
        active_tab = getattr(tm, "active_tab", None)
        if active_tab is not None:
            main_win = getattr(
                getattr(active_tab, "windows", None), "active_main_window", None
            )
            if main_win is not None and not self.is_hub_window(main_win):
                return main_win
        if (anchor := tm.active_window) is not None and not self.is_hub_window(anchor):
            return anchor
        for tab in tm.tabs:
            tab_active = tab.active_window
            if tab_active is not None and not self.is_hub_window(tab_active):
                return tab_active
            for w in tab:
                if not self.is_hub_window(w):
                    return w
        return None

    def _reattach_pane_in_tm(
        self,
        tm: Any,
        key: SessionKey,
        hc_id: str,
        *,
        is_task: bool = False,
        cwd: str | None = None,
        title: str | None = None,
        term: dict[str, Any] | None = None,
    ) -> Any:
        if term is None and not title:
            with suppress(*RECOVERABLE_ERRORS):
                term = self.client.terminal_get(hc_id)
        return self.launch_hc_window(
            key,
            hc_id,
            is_task=is_task,
            cwd=cwd,
            location="tab",
            src_win=self._anchor_window_in_tm(tm),
            title=title,
            term=term,
        )

    def _process_recovery(self) -> None:
        self._prune_dropped_sessions()
        restarted = self.subscriber.drain_restarted()
        missed_resync = self.subscriber.consume_missed_resync()

        for addr in restarted:
            key = self._recovery_key_for_addr(addr)
            if key is None:
                continue
            tm = self._find_open_session_tm(key)
            if tm is not None:
                self._discard_dropped_pane(key, addr)
                if self._find_window_by_hc_id(addr) is None:
                    self._reattach_pane_in_tm(tm, key, addr)
            elif key in self._recently_dropped_sessions:
                self._clear_session_recovery(key)
                self.open_session(key, hide_hub=False)

        if missed_resync and (self._dropped_panes or self._recently_dropped_sessions):
            try:
                listing = self.client.terminal_list(include_finished=True)
            except RECOVERABLE_ERRORS:
                return
            all_terms = listing_terms_by_addr(listing)
            machines = listing_machine_states(listing)
            for key, dropped_addrs in list(self._dropped_panes.items()):
                if key.machine is not None and machines.get(key.machine) != "connected":
                    continue
                tm = self._find_open_session_tm(key)
                if tm is None:
                    continue
                for addr in list(dropped_addrs):
                    info = all_terms.get(addr)
                    if info is not None and term_is_live_with_pid(info):
                        dropped_addrs.discard(addr)
                        if self._find_window_by_hc_id(addr) is None:
                            self._reattach_pane_in_tm(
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
                    and term_label_session(info) == key.name
                    and term_is_live_with_pid(info)
                    for addr, info in all_terms.items()
                )
                if has_live:
                    self._clear_session_recovery(key)
                    self.open_session(key, hide_hub=False)

    def engine_tick(self) -> None:
        self.flush_pending_tags()
        for addr in self.subscriber.drain_bells():
            self._trigger_urgent_bell(addr)
        self._process_recovery()
        hub_dirty = self.subscriber.consume_hub_dirty()
        if self._consume_hub_immediate_push():
            self.push_hub_snapshot()
        elif hub_dirty and self.is_hub_visible():
            self.schedule_hub_push()
        self._kick_gil_pump()

    def is_hub_visible(self) -> bool:
        return self.hub.is_any_hub_visible()

    @staticmethod
    def _estimate_snapshot_rows(
        snap: StatusSnapshot | None, *, view: str = HUB_VIEW_INBOX
    ) -> int:
        if snap is None:
            return HUB_MIN_ROWS
        if normalize_hub_view(view) == HUB_VIEW_TREE:
            items = sum(1 for e in snap.entries if e.section in ("machine", "session"))
            first_sess = next((e for e in snap.entries if e.section == "session"), None)
            if first_sess is not None:
                tabs = snap.session_tabs.get(first_sess.session) or ()
                peek_h = min(18, 3 + len(tabs) * 5) if tabs else 7
            else:
                peek_h = 6
            return clamp_hub_rows(2 + max(1, items, peek_h))

        needs = 0
        ambient = 0
        quiet = 0
        for e in snap.entries:
            if e.section not in INBOX_SECTIONS:
                continue
            if e.seen:
                if not e.record_id:
                    quiet += 1
            elif (
                e.section == "osc"
                and not e.record_id
                and e.state in ("blocked", "error")
            ):
                needs += 1
            else:
                ambient += 1
        body = (
            needs * 2 + (1 if needs and ambient else 0) + ambient + (1 if quiet else 0)
        )
        min_peek = 10 if (needs or ambient) else 4
        return clamp_hub_rows(2 + max(1, body, min_peek))

    def _estimated_hub_rows(self, view: str = HUB_VIEW_INBOX) -> int:
        with self._hub_state_lock:
            return self._estimate_snapshot_rows(self._hub_last_snapshot, view=view)

    def _notify_hub_shown(self, hub_win: Any, *, needs_shown: bool, view: str) -> None:
        hub_wid = int(hub_win.id)
        with self._hub_state_lock:
            is_ready = hub_wid in self._ready_hub_wids
            cached = self._hub_last_snapshot
        if not is_ready:
            # Hub process is still booting; _on_hub_ready sends shown=True once raw mode is active.
            self.push_hub_snapshot()
            return
        sent_cached = False
        if needs_shown and cached is not None:
            sent_cached = self._write_to_hub_window(
                hub_wid, encode_hub_snapshot_dcs(cached, shown=True, view=view)
            )
        push_shown = needs_shown and not sent_cached
        self.push_hub_snapshot(
            shown=push_shown,
            view=view if push_shown else None,
            target_wid=hub_wid if push_shown else None,
        )

    def _focus_and_hide_hub(self, target_os_wid: int) -> None:
        self.hub.focus_session_and_hide_hub(target_os_wid)

    def focus_last_session_or_hide_hub(
        self, *, hub_window_id: int | None = None
    ) -> bool:
        if hub_window_id is not None:
            win = self.boss.window_id_map.get(hub_window_id)
            if win is not None and self.hub.hide_in_os_window(int(win.os_window_id)):
                return True
        if self.hub.hide_all_floats():
            return True
        if (os_wid := self._find_last_session_os_window_id()) is not None:
            self._focus_and_hide_hub(os_wid)
            return True
        return False

    def toggle_hub(
        self,
        *,
        toggle: bool = False,
        view: str | None = None,
        source_window_id: int | None = None,
    ) -> None:
        target_view = normalize_hub_view(view)
        _src_win, src_tm = self.resolve_source(source_window_id)
        target_tm = (
            src_tm
            if src_tm is not None and self.tm_session_key(src_tm) is not None
            else (
                self._find_last_session_tm() or src_tm or self.boss.active_tab_manager
            )
        )
        if target_tm is None:
            return
        if toggle and self.hub.is_hub_focused_in_tm(target_tm, view=target_view):
            self.hub.hide_in_os_window(int(target_tm.os_window_id))
            return
        if self.tm_session_key(target_tm) is not None:
            self.note_last_session_os_window(int(target_tm.os_window_id))
        win, needs_shown = self.hub.show_in_tm(
            target_tm,
            self._estimated_hub_rows(target_view),
            view=target_view,
            focus_os_window=True,
        )
        if win is not None:
            self._notify_hub_shown(win, needs_shown=needs_shown, view=target_view)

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
            if self.is_terminal_seen(term):
                self._reopen_seen.add(addr)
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
        for win in self._iter_tm_windows(tm):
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
        seen_hc_ids: set[str] = set()
        pane_titles: dict[str, tuple[str, str]] = {}
        session = build_or_create_session(
            self.store,
            key,
            seen_hc_ids=seen_hc_ids,
            is_seen=self.is_terminal_seen,
            pane_titles=pane_titles,
        )
        self._reopen_seen.update(seen_hc_ids)
        tm.add_tabs_from_session(session)
        self._apply_session_window_titles(tm, key, pane_titles)
        self.note_last_session_os_window(int(tm.os_window_id))
        self.boss.mark_window_for_close(placeholder_win)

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
    ) -> Any:
        launch_mod = importlib.import_module("kitty.launch")
        is_tab = location == "tab"
        target_tab = src_win.tabref() if src_win is not None else self.boss.active_tab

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

    def open_session(self, key: SessionKey, *, hide_hub: bool = True) -> int:
        existing_tm = self._find_open_session_tm(key)
        if existing_tm is not None:
            os_wid = int(existing_tm.os_window_id)
            self.note_last_session_os_window(os_wid)
            if hide_hub:
                self._focus_and_hide_hub(os_wid)
            return os_wid

        seen_hc_ids: set[str] = set()
        pane_titles: dict[str, tuple[str, str]] = {}
        session = build_or_create_session(
            self.store,
            key,
            seen_hc_ids=seen_hc_ids,
            is_seen=self.is_terminal_seen,
            pane_titles=pane_titles,
        )
        self._reopen_seen.update(seen_hc_ids)
        os_window_id = int(self.boss.add_os_window(session))
        if (tm := self.boss.os_window_map.get(os_window_id)) is not None:
            self._apply_session_window_titles(tm, key, pane_titles)
        self.note_last_session_os_window(os_window_id)
        if hide_hub:
            self._focus_and_hide_hub(os_window_id)
        return os_window_id

    def focus_window(self, window_id: int) -> None:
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
        for w in self._iter_tm_windows(tm):
            if self.window_hc_id(w) == hc_id:
                self.focus_window(int(w.id))
                return
        new_win = self._reattach_pane_in_tm(
            tm, key, hc_id, is_task=is_task, cwd=cwd, title=title
        )
        if new_win is not None:
            self.focus_window(int(new_win.id))
        else:
            os_wid = int(tm.os_window_id)
            self.note_last_session_os_window(os_wid)
            self._focus_and_hide_hub(os_wid)

    def _spawn_in_session(
        self,
        key: SessionKey,
        *,
        line: str | None = None,
        location: str = "tab",
        window_id: int | None = None,
        cwd: str | None = None,
        hide_hub: bool = True,
    ) -> Any:
        if location not in ("tab", "split", "vsplit", "hsplit"):
            raise ValueError(f"Unsupported pane location: {location!r}")
        tm = self._ensure_open_session_tm(key)
        if tm is None:
            return None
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
        if hide_hub:
            self.hub.hide_all_floats()
        if not is_task and location != "tab" and src_win is not None:
            self.boss.set_active_window(src_win.id, switch_os_window_if_needed=False)
        new_win = self.launch_hc_window(
            key,
            str(created["address"]),
            is_task=is_task,
            cwd=eff_cwd,
            location=location,
            src_win=src_win,
            title=line[:40] if line else None,
            term=created,
        )
        if new_win is not None:
            self.boss.set_active_window(new_win.id, switch_os_window_if_needed=False)
            self.schedule_autosave(tm, key_hint=key, reset=True)
        os_wid = int(tm.os_window_id)
        self.note_last_session_os_window(os_wid)
        if hide_hub:
            self._focus_and_hide_hub(os_wid)
        return new_win

    def run_task_in_session(
        self,
        line: str,
        *,
        key: SessionKey | None = None,
        machine: str | None = None,
        window_id: int | None = None,
        cwd: str | None = None,
        location: str = "tab",
        hide_hub: bool = True,
    ) -> Any:
        cmd_line = line.strip()
        if not cmd_line:
            raise ValueError("Command cannot be empty.")
        return self._spawn_in_session(
            key or self._pick_session_for_machine(machine),
            line=cmd_line,
            location=location,
            window_id=window_id,
            cwd=cwd,
            hide_hub=hide_hub,
        )

    def remove_terminal(self, hc_id: str) -> None:
        for w in list(self._iter_all_windows()):
            if self.window_hc_id(w) == hc_id:
                self.boss.mark_window_for_close(w)
        self.client.terminal_kill(hc_id, remove=True)

    def detach_session(self, key: SessionKey) -> bool:
        open_tm = self._find_open_session_tm(key)
        if open_tm is None:
            return False
        self._detaching_tms.add(open_tm)
        self._cancel_autosave_timer(open_tm)
        try:
            self.save_on_detach(open_tm, key)
        except BaseException:
            self._detaching_tms.discard(open_tm)
            raise
        self.forget_os_window(int(open_tm.os_window_id))
        self._clear_session_recovery(key)
        self.boss.mark_os_window_for_close(open_tm.os_window_id)
        return True

    def mark_seen_from_hub(self, hc_id: str, *, window_id: int | None = None) -> None:
        self.mark_terminal_seen(hc_id)
        win = (
            self.boss.window_id_map.get(window_id)
            if window_id is not None
            else self._find_window_by_hc_id(hc_id)
        )
        if win is not None:
            self._window_had_unseen[int(win.id)] = False
            win.program_status_seen_by_user()

    def rename_session(self, old_key: SessionKey, new_name: str) -> SessionKey:
        new_key = SessionKey(old_key.machine, validate_session_name(new_name))
        if new_key == old_key:
            return old_key
        open_tm = self._find_open_session_tm(old_key)
        if open_tm is not None:
            self._cancel_autosave_timer(open_tm)
        open_keys = self._open_session_keys()
        self._run_store_sync(
            (old_key, new_key),
            lambda: self.store.rename(old_key, new_key.name, open_sessions=open_keys),
        )
        self._last_saved_layout.pop(old_key, None)
        if open_tm is not None:
            for w in self._iter_tm_windows(open_tm):
                if self.window_session_key(w) == old_key:
                    w.set_user_var(USER_VAR_HC_SESSION, new_key.display)
            self.save_on_detach(open_tm, new_key)
        return new_key

    def delete_session(self, key: SessionKey) -> None:
        open_tm = self._find_open_session_tm(key)
        if open_tm is not None:
            self._detaching_tms.add(open_tm)
            self._cancel_autosave_timer(open_tm)
        self._clear_session_recovery(key)
        self._last_saved_layout.pop(key, None)
        try:
            self._run_store_sync((key,), lambda: self.store.delete(key))
        except BaseException:
            if open_tm is not None:
                self._detaching_tms.discard(open_tm)
            raise
        if open_tm is not None:
            self.forget_os_window(int(open_tm.os_window_id))
            self.boss.mark_os_window_for_close(open_tm.os_window_id)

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

    def send_text_to_window(self, window_id: int, text: str) -> None:
        win = self.boss.window_id_map.get(window_id)
        if win is None or not hasattr(win, "write_to_child"):
            raise ValueError("Target pane is not open in Kitty.")
        win.write_to_child(text)

    def push_hub_peek(
        self,
        hub_wid: int,
        hc_id: str,
        *,
        window_id: int | None = None,
        lines: int = 24,
    ) -> None:
        if self._shutting_down or not hc_id:
            return
        win = (
            self.boss.window_id_map.get(window_id)
            if window_id is not None
            else self._find_window_by_hc_id(hc_id)
        )
        if win is not None and hasattr(win, "as_text"):
            try:
                raw = str(win.as_text(as_ansi=False, add_history=False) or "")
                tail = raw.splitlines()[-max(1, lines) :]
                self._write_to_hub_window(hub_wid, encode_hub_peek_dcs(hc_id, tail))
                return
            except RECOVERABLE_ERRORS:
                pass

        def _worker() -> None:
            out_lines: list[str] = []
            err = ""
            try:
                res = self.client.terminal_read(hc_id, lines=lines)
                raw_text = str((res or {}).get("text") or "")
                out_lines = raw_text.splitlines()[-max(1, lines) :]
            except RECOVERABLE_ERRORS as exc:
                err = str(exc)
            self._write_to_hub_window(
                hub_wid, encode_hub_peek_dcs(hc_id, out_lines, error=err)
            )

        self._hub_push_executor.submit(_worker)
        self._kick_gil_pump()

    def handle_hub_action(self, payload: dict[str, Any]) -> None:
        action = payload.get("action")
        raw_hub_wid = payload.get("hub_window_id")
        hub_wid = int(raw_hub_wid) if raw_hub_wid is not None else None
        if action == "back":
            self.focus_last_session_or_hide_hub(hub_window_id=hub_wid)
            return
        if action == "focus" and payload.get("window_id") is not None:
            self.focus_window(int(payload["window_id"]))
            return
        if action == "open" and payload.get("session"):
            self.open_session(parse_session_spec(str(payload["session"])))
            return
        if action == "new_pane" and payload.get("session"):
            raw_wid = payload.get("window_id")
            self._spawn_in_session(
                parse_session_spec(str(payload["session"])),
                location=str(payload.get("location") or "tab"),
                window_id=int(raw_wid) if raw_wid is not None else None,
                cwd=str(payload.get("cwd") or "") or None,
            )
            return
        if action == "rerun_task" and payload.get("line"):
            if old_hc := str(payload.get("hc_id") or ""):
                with suppress(*RECOVERABLE_ERRORS):
                    self.remove_terminal(old_hc)
            raw_sess = str(payload.get("session") or "")
            self.run_task_in_session(
                str(payload["line"]),
                key=parse_session_spec(raw_sess) if raw_sess else None,
                cwd=str(payload.get("cwd") or "") or None,
                location="tab",
                hide_hub=False,
            )
            self.push_hub_snapshot()
            return
        if (
            action == "send_text"
            and payload.get("window_id") is not None
            and payload.get("text") is not None
        ):
            self.send_text_to_window(int(payload["window_id"]), str(payload["text"]))
            self.schedule_hub_push()
            return
        if action == "attach" and payload.get("hc_id"):
            self.attach_hc(
                str(payload["hc_id"]),
                session=str(payload.get("session") or ""),
                is_task=bool(payload.get("is_task")),
                cwd=str(payload.get("cwd") or "") or None,
                title=str(payload.get("title") or "") or None,
            )
            return

        if action == "detach" and payload.get("session"):
            key = parse_session_spec(str(payload["session"]))
            self._detached_snaps_cache.pop(key.machine, None)
            self.detach_session(key)
        elif action == "mark_seen" and payload.get("hc_id"):
            raw_wid = payload.get("window_id")
            self.mark_seen_from_hub(
                str(payload["hc_id"]),
                window_id=int(raw_wid) if raw_wid is not None else None,
            )
        elif action == "interrupt" and payload.get("hc_id"):
            self.client.terminal_interrupt(str(payload["hc_id"]))
        elif action == "rm_terminal" and payload.get("hc_id"):
            self.remove_terminal(str(payload["hc_id"]))
        elif action == "rename" and payload.get("session") and payload.get("new_name"):
            key = parse_session_spec(str(payload["session"]))
            self._detached_snaps_cache.pop(key.machine, None)
            self.rename_session(key, str(payload["new_name"]))
        elif action == "rm" and payload.get("session"):
            key = parse_session_spec(str(payload["session"]))
            self._detached_snaps_cache.pop(key.machine, None)
            self.delete_session(key)
        elif action == "machine_connect" and payload.get("machine"):
            self.client.machine_connect(str(payload["machine"]))
        else:
            raise ValueError(f"Unsupported hub-action: {action!r}")
        self.push_hub_snapshot()

    def _collect_kitty_windows(
        self,
    ) -> tuple[set[str], dict[str, dict[str, Any]], dict[str, SessionSnapshot]]:
        open_sessions: set[str] = set()
        win_by_hc_id: dict[str, dict[str, Any]] = {}
        open_snaps: dict[str, SessionSnapshot] = {}
        for tm in self.boss.all_tab_managers:
            if tm in self._detaching_tms:
                continue
            os_sess = ""
            for tab in tm.tabs:
                tab_title = str(tab.name or "")
                for win in tab:
                    if self.is_hub_window(win):
                        continue
                    key, hc_id = self._ensure_window_bound(win)
                    hc_sess = key.display if key is not None else ""
                    os_sess = os_sess or hc_sess
                    if hc_id:
                        win_by_hc_id[hc_id] = {
                            "window_id": int(win.id),
                            "tab_title": tab_title,
                            "window_title": str(win.title or ""),
                            "session": hc_sess,
                            "focused": self._is_window_focused(win),
                        }
            if os_sess:
                open_sessions.add(os_sess)
                with suppress(AttributeError, RuntimeError):
                    open_snaps[os_sess] = self._snapshot_tab_manager(tm)
        return open_sessions, win_by_hc_id, open_snaps

    def _get_detached_snaps(self, machine: str | None) -> dict[str, SessionSnapshot]:
        now = time.monotonic()
        cached = self._detached_snaps_cache.get(machine)
        if cached is not None and now - cached[0] < _DETACHED_SNAPS_TTL_SECONDS:
            return cached[1]
        try:
            snaps = self.store.get_all_snapshots(on=machine)
        except RECOVERABLE_ERRORS:
            snaps = cached[1] if cached is not None else {}
        self._detached_snaps_cache[machine] = (now, snaps)
        return snaps

    def _collect_session_tabs(
        self,
        open_snaps: dict[str, SessionSnapshot],
        hc_listing: dict[str, Any] | None,
    ) -> dict[str, list[TabInfo]]:
        terms_by_addr = listing_terms_by_addr(hc_listing)
        restorable_ids = {
            addr for addr, info in terms_by_addr.items() if term_is_restorable(info)
        }
        all_snaps: dict[str, SessionSnapshot] = dict(open_snaps)

        detached_machines: set[str | None] = set()
        for addr, info in terms_by_addr.items():
            if not term_is_restorable(info):
                continue
            if sname := term_session_name(addr, terms_by_addr):
                m = addr_machine(addr)
                disp = SessionKey(m, sname).display
                if disp not in all_snaps:
                    detached_machines.add(m)

        machine_states = listing_machine_states(hc_listing)
        for m in detached_machines:
            if m is not None and machine_states.get(m, "connected") != "connected":
                continue
            for name, snap in self._get_detached_snaps(m).items():
                disp = SessionKey(m, name).display
                if disp not in all_snaps:
                    all_snaps[disp] = snap

        result: dict[str, list[TabInfo]] = {}
        for sname, snap in all_snaps.items():
            active_idx = int(snap.get("active_tab_index") or 0)
            tabs: list[TabInfo] = []
            for idx, tab_snap in enumerate(snap.get("tabs") or ()):
                tab_info = tab_info_from_snap(
                    tab_snap,
                    active=(idx == active_idx),
                    live_hc_ids=restorable_ids if restorable_ids else None,
                )
                if tab_info is not None:
                    tabs.append(tab_info)
            if tabs:
                result[sname] = tabs
        return result

    def _build_snapshot_from_listing(
        self,
        open_sessions: set[str],
        win_by_hc_id: dict[str, dict[str, Any]],
        hc_listing: dict[str, Any] | None,
        *,
        open_snaps: dict[str, SessionSnapshot] | None = None,
        error: str = "",
    ) -> StatusSnapshot:
        for addr, term in listing_terms_by_addr(hc_listing).items():
            token = term_status_token(term)
            self.subscriber.observe_token(addr, token)
            open_info = win_by_hc_id.get(addr)
            if addr in self._sync_seen_addrs or (
                open_info is not None and open_info.get("focused")
            ):
                wid = int(open_info["window_id"]) if open_info is not None else -1
                if not self._window_had_unseen.get(wid, False):
                    self._advance_seen(addr, token)
                self._sync_seen_addrs.discard(addr)
        session_tabs = self._collect_session_tabs(open_snaps or {}, hc_listing)
        return build_status_snapshot(
            open_sessions,
            win_by_hc_id,
            hc_listing,
            is_seen=self.is_terminal_seen,
            session_tabs=session_tabs,
            error=error,
        )

    def _consume_hub_immediate_push(self) -> bool:
        with self._hub_push_lock:
            val = self._hub_immediate_push
            self._hub_immediate_push = False
        return val

    def _write_to_hub_window(self, wid: int, data: bytes) -> bool:
        cm = getattr(self.boss, "child_monitor", None)
        if cm is not None and hasattr(cm, "needs_write"):
            ok = bool(cm.needs_write(wid, data))
        else:
            win = self.boss.window_id_map.get(wid)
            if win is not None and hasattr(win, "write_to_child"):
                win.write_to_child(data)
                ok = True
            else:
                ok = False
        if not ok:
            with self._hub_state_lock:
                self._ready_hub_wids.discard(wid)
        return ok

    def _broadcast_snapshot(
        self,
        snapshot: StatusSnapshot,
        *,
        shown: bool = False,
        view: str | None = None,
        target_wid: int | None = None,
    ) -> None:
        with self._hub_state_lock:
            self._hub_last_snapshot = snapshot
            targets = list(self._ready_hub_wids)
        if not targets:
            return
        shown_frame = (
            encode_hub_snapshot_dcs(snapshot, shown=True, view=view) if shown else None
        )
        plain_frame: bytes | None = None
        for wid in targets:
            if shown_frame is not None and (target_wid is None or wid == target_wid):
                self._write_to_hub_window(wid, shown_frame)
            else:
                if plain_frame is None:
                    plain_frame = encode_hub_snapshot_dcs(snapshot, shown=False)
                self._write_to_hub_window(wid, plain_frame)

    def _notify_hub_hidden(self, hub_win: Any) -> None:
        if self._shutting_down or hub_win is None:
            return
        hub_wid = int(hub_win.id)
        with self._hub_state_lock:
            is_ready = hub_wid in self._ready_hub_wids
        if is_ready:
            self._write_to_hub_window(hub_wid, encode_hub_hidden_dcs())

    def _on_hub_ready(self, hub_win: Any) -> None:
        hub_wid = int(hub_win.id)
        view = self.hub.view_for_os_window(int(hub_win.os_window_id))
        with self._hub_state_lock:
            self._ready_hub_wids.add(hub_wid)
            cached = self._hub_last_snapshot
        sent_cached = False
        if cached is not None:
            sent_cached = self._write_to_hub_window(
                hub_wid, encode_hub_snapshot_dcs(cached, shown=True, view=view)
            )
        push_shown = not sent_cached
        self.push_hub_snapshot(
            shown=push_shown,
            view=view if push_shown else None,
            target_wid=hub_wid if push_shown else None,
        )

    def _reply_hub_action(
        self, hub_wid: int, req_id: int | None, error: str | None
    ) -> None:
        if req_id is None or self._shutting_down:
            return
        self._write_to_hub_window(hub_wid, encode_hub_reply_dcs(req_id, error=error))

    def _submit_async_hub_action(
        self,
        hub_wid: int,
        req_id: int | None,
        fn: Callable[[], Any],
    ) -> None:
        with self._action_lock:
            self._action_in_flight += 1

        def _worker() -> None:
            err: str | None = None
            try:
                fn()
            except RECOVERABLE_ERRORS as exc:
                err = str(exc)
            finally:
                with self._action_lock:
                    self._action_in_flight -= 1
            self._reply_hub_action(hub_wid, req_id, err)
            if not self._shutting_down:
                with self._hub_push_lock:
                    self._hub_immediate_push = True
                self.subscriber.wake()

        try:
            self._action_executor.submit(_worker)
            self._kick_gil_pump()
        except RuntimeError as exc:
            with self._action_lock:
                self._action_in_flight -= 1
            self._reply_hub_action(hub_wid, req_id, str(exc))

    def _build_async_hc_action(
        self, payload: dict[str, Any]
    ) -> Callable[[], Any] | None:
        action = payload.get("action")
        if action == "interrupt" and payload.get("hc_id"):
            hc_id = str(payload["hc_id"])
            return lambda: self.client.terminal_interrupt(hc_id)
        if action == "machine_connect" and payload.get("machine"):
            machine = str(payload["machine"])
            return lambda: self.client.machine_connect(machine)
        return None

    def _handle_hub_osc(self, hub_win: Any, payload: dict[str, Any]) -> None:
        action = payload.get("action")
        if action == "ready":
            self._on_hub_ready(hub_win)
            return
        hub_wid = int(hub_win.id)
        if action == "peek" and payload.get("hc_id"):
            raw_wid = payload.get("window_id")
            self.push_hub_peek(
                hub_wid,
                str(payload["hc_id"]),
                window_id=int(raw_wid) if raw_wid is not None else None,
                lines=int(payload.get("lines") or 24),
            )
            return
        if action == "set_view" and payload.get("view"):
            self.hub.set_view_for_os_window(
                int(hub_win.os_window_id), str(payload["view"])
            )
            return
        raw_id = payload.get("id")
        req_id = int(raw_id) if raw_id is not None else None
        try:
            async_fn = self._build_async_hc_action(payload)
        except RECOVERABLE_ERRORS as exc:
            self._reply_hub_action(hub_wid, req_id, str(exc))
            return
        if async_fn is not None:
            self._submit_async_hub_action(hub_wid, req_id, async_fn)
            return
        err: str | None = None
        try:
            self.handle_hub_action({**payload, "hub_window_id": hub_wid})
        except RECOVERABLE_ERRORS as exc:
            err = str(exc)
        self._reply_hub_action(hub_wid, req_id, err)

    def on_set_user_var(self, window: Any, data: dict[str, Any]) -> None:
        if str(data.get("key") or "") != USER_VAR_HC_ACTION or not self.is_hub_window(
            window
        ):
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
        self._handle_hub_osc(window, payload)

    def schedule_hub_push(self) -> None:
        if self._shutting_down or self._hub_debounce_timer is not None:
            return

        def _fire(_timer_id: int | None) -> None:
            self._hub_debounce_timer = None
            if not self._shutting_down:
                self.push_hub_snapshot()

        self._hub_debounce_timer = self._schedule_timer(_HUB_DEBOUNCE_SECONDS, _fire)

    def push_hub_snapshot(
        self,
        *,
        shown: bool = False,
        view: str | None = None,
        target_wid: int | None = None,
        sync: bool = False,
    ) -> None:
        if self._shutting_down:
            return
        self._last_hub_push_at = time.monotonic()
        open_sessions, win_by_hc_id, open_snaps = self._collect_kitty_windows()
        if sync:
            self._fetch_and_broadcast(
                open_sessions,
                win_by_hc_id,
                open_snaps,
                shown=shown,
                view=view,
                target_wid=target_wid,
            )
            return

        with self._hub_push_lock:
            if shown:
                self._hub_push_shown = True
                if target_wid is not None:
                    self._hub_push_target_wid = target_wid
            if view is not None:
                self._hub_push_view = normalize_hub_view(view)
            if self._hub_push_in_flight:
                self._hub_push_pending = True
                self._kick_gil_pump()
                return
            self._hub_push_in_flight = True
            use_shown = self._hub_push_shown
            use_view = self._hub_push_view
            use_target_wid = self._hub_push_target_wid
            self._hub_push_shown = False
            self._hub_push_view = None
            self._hub_push_target_wid = None

        self._hub_push_executor.submit(
            self._hub_push_worker,
            open_sessions,
            win_by_hc_id,
            open_snaps,
            use_shown,
            use_view,
            use_target_wid,
        )
        self._kick_gil_pump()

    def _fetch_and_broadcast(
        self,
        open_sessions: set[str],
        win_by_hc_id: dict[str, dict[str, Any]],
        open_snaps: dict[str, SessionSnapshot],
        *,
        shown: bool,
        view: str | None = None,
        target_wid: int | None = None,
    ) -> None:
        hc_listing: dict[str, Any] | None = None
        err = ""
        try:
            hc_listing = self.client.terminal_list(include_finished=True)
        except RECOVERABLE_ERRORS as exc:
            err = f"hc: {exc}"
        snap = self._build_snapshot_from_listing(
            open_sessions,
            win_by_hc_id,
            hc_listing,
            open_snaps=open_snaps,
            error=err,
        )
        self._broadcast_snapshot(snap, shown=shown, view=view, target_wid=target_wid)

    def _hub_push_worker(
        self,
        open_sessions: set[str],
        win_by_hc_id: dict[str, dict[str, Any]],
        open_snaps: dict[str, SessionSnapshot],
        shown: bool,
        view: str | None,
        target_wid: int | None,
    ) -> None:
        try:
            self._fetch_and_broadcast(
                open_sessions,
                win_by_hc_id,
                open_snaps,
                shown=shown,
                view=view,
                target_wid=target_wid,
            )
        finally:
            retrigger = False
            with self._hub_push_lock:
                self._hub_push_in_flight = False
                if self._hub_push_pending and not self._shutting_down:
                    self._hub_push_pending = False
                    self._hub_immediate_push = True
                    retrigger = True
            if retrigger:
                self.subscriber.wake()


def get_engine(boss: Any) -> HerdrEngine:
    engine = _engines.get(boss)
    if engine is None:
        engine = HerdrEngine(boss)
        _engines[boss] = engine
    return engine
