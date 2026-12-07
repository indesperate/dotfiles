from __future__ import annotations

import importlib
import os
import secrets
import selectors
import socket
import threading
import time
import weakref
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from typing import TYPE_CHECKING, Any, TypeVar

from .common import (
    HUB_PANEL_COLUMNS,
    HUB_PANEL_LINES,
    HUB_WINDOW_CLASS,
    LABEL_KITTY_SESSION,
    OSC_UNSEEN_STATES,
    OSC_URGENT_STATES,
    RECOVERABLE_ERRORS,
    USER_VAR_HC_HUB,
    USER_VAR_HC_ID,
    USER_VAR_HC_SESSION,
    SessionKey,
    SessionSnapshot,
    StatusEntry,
    StatusSnapshot,
    TabSnap,
    WindowSnap,
    addr_machine,
    encode_hub_message,
    hc_term_osc_records,
    history_lines,
    hub_socket_address,
    make_task_viewer_cmd,
    parse_session_spec,
    qualify_address,
    random_session_name,
    snapshot_layout_payload,
    term_status_token,
)
from .layout import build_or_create_session
from .rpc import (
    HcEventSubscriber,
    HerdrClient,
    HerdrRPCError,
    find_hc_binary,
    wake_kitty_main_loop,
)
from .store import WorkspaceStore

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

_T = TypeVar("_T")

_HOME = os.path.expanduser("~")
_AUTOSAVE_DEBOUNCE_SECONDS = 1.0
_HUB_DEBOUNCE_SECONDS = 0.05
_HUB_FOCUS_REFRESH_MIN_INTERVAL_SECONDS = 0.25
_HUB_CLIENT_SEND_TIMEOUT_SECONDS = 0.2
_ACTIVATION_FALLBACK_SECONDS = 0.12
_DROPPED_SESSION_TTL_SECONDS = 60.0

_OSC_URGENCY = {"blocked": 4, "error": 3, "done": 2, "working": 1, "idle": 0}
_OSC_KNOWN_STATES = frozenset({"blocked", "error", "done", "working", "seen", "idle"})
_TASK_ORDER = {"running": 0, "failed": 1, "finished": 2}
_MACHINE_ORDER = {"needs_login": 0, "unreachable": 1, "connecting": 2, "connected": 3}

_engines: weakref.WeakKeyDictionary[Any, HerdrEngine] = weakref.WeakKeyDictionary()


def _fdt() -> Any:
    return importlib.import_module("kitty.fast_data_types")


def _log_kitty_error(msg: str) -> None:
    try:
        importlib.import_module("kitty.utils").log_error(msg)
    except ImportError:
        pass


def _short_cwd(cwd: str) -> str:
    if not cwd:
        return ""
    path = cwd.rstrip("/") or "/"
    if path == _HOME or path.startswith(_HOME + "/"):
        short = "~" + path[len(_HOME) :]
        parts = short.split("/")
        return "…/" + "/".join(parts[-2:]) if len(parts) > 3 else short
    parts = [p for p in path.split("/") if p]
    return "…/" + "/".join(parts[-2:]) if len(parts) > 2 else path


def _session_cwd(panes: Sequence[StatusEntry]) -> str:
    counts: dict[str, int] = {}
    best: dict[str, tuple[tuple[int, int, int, int], str]] = {}
    for idx, pane in enumerate(panes):
        short = _short_cwd(pane.cwd)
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
            and os.path.basename(parts[0]) in ("sh", "bash", "zsh", "fish")
            and parts[1] == "-c"
        ):
            return parts[2]
        return " ".join([os.path.basename(parts[0]), *parts[1:]])
    return str(term.get("title") or "")


def _osc_summary_states(recs: list[dict[str, Any]]) -> list[str]:
    return [
        st
        for r in recs
        if (st := "seen" if r.get("seen") else str(r.get("state") or "idle"))
        in _OSC_KNOWN_STATES
    ]


def _osc_bucket(urg: int) -> tuple[int, str]:
    if urg >= _OSC_URGENCY["error"]:
        return 0, "NEEDS ATTENTION"
    if urg == _OSC_URGENCY["working"]:
        return 1, "WORKING"
    return 2, "DONE"


def _task_bucket(task_state: str) -> tuple[int, int, str]:
    if task_state == "failed":
        return 0, 2, "NEEDS ATTENTION"
    if task_state == "running":
        return 1, 1, "WORKING"
    return 2, 1, "DONE"


def _session_sort_key(session: str) -> tuple[int, str, str]:
    if not session:
        return (2, "", "")
    if ":" in session:
        machine, name = session.split(":", 1)
        return (1, machine, name)
    return (0, "", session)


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
    bucket_ord, bucket_name = _osc_bucket(urg)
    entries = [
        StatusEntry(
            key=f"osc:{key_prefix}:{rid}",
            section="osc",
            state=str(rec.get("state") or "idle"),
            group=bucket_name,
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
    cur = addr
    visited: set[str] = set()
    while cur and cur not in visited:
        visited.add(cur)
        term = terms_by_addr.get(cur)
        if term is None:
            break
        if sess_label := str((term.get("labels") or {}).get(LABEL_KITTY_SESSION) or ""):
            return SessionKey(addr_machine(cur), sess_label).display
        raw_parent = term.get("parent")
        if not raw_parent:
            break
        cur = qualify_address(str(raw_parent), addr_machine(cur))
    return ""


def build_status_snapshot(
    open_sessions: set[str],
    win_by_hc_id: dict[str, dict[str, Any]],
    hc_listing: dict[str, Any] | None,
    *,
    is_seen: Callable[[dict[str, Any]], bool] | None = None,
    error: str = "",
) -> StatusSnapshot:
    hc_terms = (hc_listing or {}).get("terminals") or []
    terms_by_addr = {
        str(t["address"]): t
        for t in hc_terms
        if isinstance(t, dict) and t.get("address")
    }

    session_osc: dict[str, list[str]] = {}
    inbox_groups: list[
        tuple[int, int, tuple[int, str, str], int, str, list[StatusEntry]]
    ] = []
    session_panes: dict[str, list[StatusEntry]] = {}
    sess_counts: dict[str, dict[str, int]] = {}

    for term in hc_terms:
        addr = str(term.get("address") or "")
        if not addr:
            continue
        t_state = str(term.get("state") or "")
        is_task = not term.get("rm", True)
        cwd = str((term.get("foreground") or {}).get("cwd") or term.get("cwd") or "")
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
        if t_state == "live" and (
            hc_recs := hc_term_osc_records(term, root_seen=root_seen)
        ):
            if session:
                session_osc.setdefault(session, []).extend(_osc_summary_states(hc_recs))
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
            b_ord, sub_ord, b_name = _task_bucket(task_state)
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
                            group=b_name,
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
                        group="SESSIONS",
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
            session_panes.setdefault(session, []).append(
                StatusEntry(
                    key=f"pane:{addr}",
                    section="pane",
                    state="live",
                    group="SESSIONS",
                    kind="terminal",
                    title=cmd
                    or (str(open_info["window_title"]) if open_info else "")
                    or addr,
                    session=session,
                    tab_title=tab_title,
                    cwd=cwd,
                    window_id=open_wid,
                    hc_id=addr,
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
        states = list(session_osc.get(sname) or ())
        is_open = sname in open_sessions
        total_live = sc["live"] + sc["running"]
        has_tasks = (sc["failed"] + sc["running"] + sc["finished"]) > 0
        merged_counts = {
            "blocked": states.count("blocked"),
            "error": states.count("error") + sc["failed"],
            "done": states.count("done") + sc["finished"],
            "working": states.count("working") + sc["running"],
            "seen": states.count("seen"),
            "idle": states.count("idle"),
        }
        status_counts = tuple(
            (st, cnt)
            for st in ("blocked", "error", "done", "working", "seen", "idle")
            if (cnt := merged_counts[st])
        )
        has_urgent = merged_counts["blocked"] > 0 or merged_counts["error"] > 0
        try:
            skey = parse_session_spec(sname)
            machine_key, short_name = skey.machine, skey.name
        except ValueError:
            machine_key, short_name = None, sname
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
                    group="SESSIONS",
                    title="empty" if (not has_tasks and total_live == 0) else "",
                    session=sname,
                    cwd=_session_cwd(session_panes.get(sname) or ()),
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
        host = str(m.get("host") or "")
        target = str(m.get("target") or "")
        why = str(m.get("why") or "")
        detail = (
            target or (host if host != name else "")
            if state == "connected"
            else (f"{state} — {why}" if why else state)
        )
        remote_machines_by_name[name] = StatusEntry(
            key=f"machine:{name}",
            section="machine",
            state=state,
            group="SESSIONS",
            title=name,
            msg=detail,
        )
    for mname in sessions_by_machine:
        if mname is not None and mname not in remote_machines_by_name:
            remote_machines_by_name[mname] = StatusEntry(
                key=f"machine:{mname}",
                section="machine",
                state="unreachable",
                group="SESSIONS",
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

    ordered_machines: list[tuple[str | None, StatusEntry]] = [
        (
            None,
            StatusEntry(
                key="machine:local",
                section="machine",
                state="connected",
                group="SESSIONS",
                title="local",
            ),
        ),
        *(
            (m.title, m)
            for m in sorted(remote_machines_by_name.values(), key=_remote_sort_key)
        ),
    ]
    grouped_sessions: list[StatusEntry] = []
    for machine_key, machine_entry in ordered_machines:
        grouped_sessions.append(machine_entry)
        grouped_sessions.extend(
            e
            for _, e in sorted(
                sessions_by_machine.get(machine_key) or (), key=lambda x: x[0]
            )
        )

    return StatusSnapshot(
        entries=[*inbox_entries, *grouped_sessions],
        session_panes=session_panes,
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
        hub_socket_addr: str | None = None,
    ) -> None:
        self.boss = boss
        self.client = client or HerdrClient()
        self.store = store or WorkspaceStore(self.client)
        self._hub_socket_addr = hub_socket_addr or hub_socket_address(os.getpid())
        self.subscriber = subscriber or HcEventSubscriber(
            self.client,
            on_wake=self._wake_main_loop,
            is_hub_visible=self.is_hub_visible,
            has_pending_recovery=self.has_pending_recovery,
        )

        self._started = False
        self._boot_scheduled = False
        self._shutting_down = False

        self._bound_window_ids: set[int] = set()
        self._pending_tags: dict[int, tuple[SessionKey, str, bool]] = {}
        self._pending_flush_timer: int | None = None
        self._detaching_tms: weakref.WeakSet[Any] = weakref.WeakSet()
        self._window_cwds: dict[int, str] = {}
        self._last_session_os_wid: int | None = None

        self._seen_turn_ms: dict[str, tuple[int, int]] = {}
        self._term_tokens: dict[str, tuple[int, int]] = {}
        self._window_had_unseen: dict[int, bool] = {}
        self._reopen_seen: set[str] = set()
        self._sync_seen_addrs: set[str] = set()

        self._save_lock = threading.Lock()
        self._pending_saves: dict[SessionKey, SessionSnapshot | None] = {}
        self._last_saved_layout: dict[SessionKey, dict[str, Any]] = {}
        self._autosave_timers: dict[int, int] = {}
        self._save_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="herdr-save"
        )

        self._dropped_panes: dict[SessionKey, set[str]] = {}
        self._recently_dropped_sessions: dict[SessionKey, float] = {}

        self._hub_visible = False
        self._hub_visibility_gen = 0
        self._pending_hide_fallback_timer: int | None = None
        self._hub_debounce_timer: int | None = None
        self._last_hub_push_at = 0.0
        self._hub_server_sock: socket.socket | None = None
        self._hub_stop_r: socket.socket | None = None
        self._hub_stop_w: socket.socket | None = None
        self._hub_accept_thread: threading.Thread | None = None
        self._hub_clients_lock = threading.Lock()
        self._hub_clients: list[socket.socket] = []
        self._hub_last_frame: bytes | None = None
        self._hub_last_snapshot: StatusSnapshot | None = None
        self._hub_client_connected = False
        self._hub_repush_needed = False
        self._hub_push_lock = threading.Lock()
        self._hub_push_in_flight = False
        self._hub_push_pending = False
        self._hub_push_shown = False
        self._hub_push_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="herdr-hub"
        )

    def _listen_on(self) -> str:
        return str(
            getattr(self.boss, "listening_on", "")
            or os.environ.get("KITTY_LISTEN_ON", "")
        )

    def _wake_main_loop(self) -> None:
        listen_on = self._listen_on()
        if not listen_on:
            return
        try:
            wake_kitty_main_loop(listen_on)
        except RECOVERABLE_ERRORS as exc:
            _log_kitty_error(f"herdr wake failed: {exc}")

    def _status_kitten_path(self) -> str:
        return os.path.join(os.path.dirname(os.path.abspath(__file__)), "status.py")

    def on_load(self, _data: dict[str, Any]) -> None:
        self._mark_startup_hub_window()
        self._bind_existing_windows()
        if not self._started:
            self._started = True
            self._start_hub_server()
            self.subscriber.start()
        if not self._boot_scheduled:
            self._boot_scheduled = True
            self._schedule_timer(0.0, self._on_initial_boot)

    def _on_initial_boot(self, _timer_id: int | None = None) -> None:
        if self._shutting_down:
            return
        self._mark_startup_hub_window()
        self.flush_pending_tags()
        if os.environ.get("HERDR_BOOT_MODE") or self.find_hub_tm() is not None:
            mode = os.environ.get("HERDR_BOOT_MODE", "session")
            try:
                self.boot(mode)
            except RECOVERABLE_ERRORS as exc:
                self._show_error(f"herdr-core (boot {mode})", str(exc))
        with self._hub_clients_lock:
            has_cached = self._hub_last_frame is not None
        with self._hub_push_lock:
            in_flight = self._hub_push_in_flight
        if not has_cached and not in_flight:
            self.push_hub_snapshot()

    def _show_error(self, title: str, msg: str) -> None:
        if hasattr(self.boss, "show_error"):
            self.boss.show_error(title, msg)
        else:
            _log_kitty_error(f"{title}: {msg}")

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

    def _bind_window(self, window: Any, key: SessionKey, address: str) -> None:
        wid = int(window.id)
        uv = getattr(window, "user_vars", None) or {}
        if (
            wid in self._bound_window_ids
            and uv.get(USER_VAR_HC_SESSION) == key.display
            and uv.get(USER_VAR_HC_ID) == address
        ):
            return
        if uv.get(USER_VAR_HC_SESSION) != key.display:
            window.set_user_var(USER_VAR_HC_SESSION, key.display)
        if uv.get(USER_VAR_HC_ID) != address:
            window.set_user_var(USER_VAR_HC_ID, address)
        self._bound_window_ids.add(wid)

    def _bind_existing_windows(self) -> None:
        for tm in getattr(self.boss, "all_tab_managers", ()):
            for tab in getattr(tm, "tabs", ()):
                for win in tab:
                    self._ensure_window_bound(win)

    def _ensure_window_bound(self, window: Any) -> tuple[SessionKey | None, str | None]:
        if window is None:
            return None, None
        wid = int(window.id)
        if wid in self._pending_tags:
            key, addr, is_os_window = self._pending_tags.pop(wid)
            self._bind_window(window, key, addr)
            if is_os_window:
                os_wid = int(window.os_window_id)
                self.note_last_session_os_window(os_wid)
                self._focus_and_hide_hub(os_wid)
            return key, addr
        uv = getattr(window, "user_vars", None) or {}
        raw_sess = uv.get(USER_VAR_HC_SESSION)
        raw_id = uv.get(USER_VAR_HC_ID)
        key: SessionKey | None = None
        if raw_sess:
            with suppress(ValueError):
                key = parse_session_spec(str(raw_sess))
        addr = str(raw_id) if raw_id else None
        if key is not None and addr:
            self._bind_window(window, key, addr)
        return key, addr

    def register_pending_tag(
        self,
        window_id: int,
        key: SessionKey,
        address: str,
        *,
        is_os_window: bool = False,
    ) -> None:
        if not window_id:
            return
        self._pending_tags[window_id] = (key, address, is_os_window)
        if self._pending_flush_timer is None:
            self._pending_flush_timer = self._schedule_timer(
                0.0, self._on_flush_pending_timer
            )

    def _on_flush_pending_timer(self, _timer_id: int | None = None) -> None:
        self._pending_flush_timer = None
        self.flush_pending_tags()

    def flush_pending_tags(self) -> None:
        for wid in list(self._pending_tags):
            win = self.boss.window_id_map.get(wid)
            if win is None:
                continue
            key, addr, is_os_window = self._pending_tags.pop(wid)
            self._bind_window(win, key, addr)
            if is_os_window:
                os_wid = int(win.os_window_id)
                self.note_last_session_os_window(os_wid)
                self._focus_and_hide_hub(os_wid)
            tm = self.boss.os_window_map.get(win.os_window_id)
            if tm is not None:
                self.schedule_autosave(tm, key_hint=key)

    def window_hc_id(self, window: Any) -> str | None:
        _, addr = self._ensure_window_bound(window)
        return addr

    def window_session_key(self, window: Any) -> SessionKey | None:
        key, _ = self._ensure_window_bound(window)
        return key

    def window_screen_size(self, window: Any) -> tuple[int, int] | None:
        screen = getattr(window, "screen", None)
        if screen is None:
            return None
        return (max(20, int(screen.columns)), max(5, int(screen.lines)))

    def is_hub_window(self, window: Any) -> bool:
        return bool((getattr(window, "user_vars", None) or {}).get(USER_VAR_HC_HUB))

    def is_hub_tm(self, tm: Any) -> bool:
        if tm is None:
            return False
        return any(
            self.is_hub_window(w) for tab in getattr(tm, "tabs", ()) for w in tab
        )

    def _find_marked_hub_tm(self) -> Any:
        for tm in getattr(self.boss, "all_tab_managers", ()):
            if self.is_hub_tm(tm):
                return tm
        return None

    def find_hub_tm(self) -> Any:
        if (tm := self._find_marked_hub_tm()) is not None:
            return tm
        self._mark_startup_hub_window()
        return self._find_marked_hub_tm()

    def _mark_startup_hub_window(self) -> None:
        if self._find_marked_hub_tm() is not None:
            return
        for tm in getattr(self.boss, "all_tab_managers", ()):
            if getattr(tm, "wm_class", None) != HUB_WINDOW_CLASS:
                continue
            windows = [w for tab in getattr(tm, "tabs", ()) for w in tab]
            if not windows:
                continue
            # Do not mistake a session OS window that inherited args.cls for Hub.
            if any(
                int(w.id) in self._pending_tags
                or (getattr(w, "user_vars", None) or {}).get(USER_VAR_HC_ID)
                or (getattr(w, "user_vars", None) or {}).get(USER_VAR_HC_SESSION)
                for w in windows
            ):
                continue
            for w in windows:
                w.set_user_var(USER_VAR_HC_HUB, "1")
            return

    def tm_session_key(self, tm: Any) -> SessionKey | None:
        if tm is None or self.is_hub_tm(tm):
            return None
        for tab in getattr(tm, "tabs", ()):
            for w in tab:
                if (key := self.window_session_key(w)) is not None:
                    return key
        return None

    def _window_tm(self, window: Any) -> Any:
        if (tm := self.boss.os_window_map.get(window.os_window_id)) is not None:
            return tm
        # boss.on_os_window_closed pops os_window_map before calling tm.destroy().
        tab = window.tabref() if hasattr(window, "tabref") else None
        return tab.tab_manager_ref() if tab is not None else None

    def _find_open_session_tm(self, key: SessionKey) -> Any:
        for tm in getattr(self.boss, "all_tab_managers", ()):
            if self.tm_session_key(tm) == key:
                return tm
        return None

    def _open_session_keys(self) -> set[SessionKey]:
        keys: set[SessionKey] = set()
        for tm in getattr(self.boss, "all_tab_managers", ()):
            if (key := self.tm_session_key(tm)) is not None:
                keys.add(key)
        return keys

    def _find_window_by_hc_id(self, hc_id: str) -> Any:
        for tm in getattr(self.boss, "all_tab_managers", ()):
            for tab in getattr(tm, "tabs", ()):
                for w in tab:
                    if self.window_hc_id(w) == hc_id:
                        return w
        return None

    def _is_window_focused(self, window: Any) -> bool:
        if window is None:
            return False
        if getattr(self.boss, "active_window", None) is not window:
            return False
        with suppress(ImportError, RuntimeError):
            fdt = _fdt()
            if hasattr(fdt, "current_focused_os_window_id"):
                return int(fdt.current_focused_os_window_id()) == int(
                    window.os_window_id
                )
        return bool(getattr(window, "is_focused", False))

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
                    sname := str(
                        (term.get("labels") or {}).get(LABEL_KITTY_SESSION) or ""
                    )
                ):
                    used.add(sname)
        for _ in range(32):
            cand = random_session_name()
            if cand not in used:
                return SessionKey(machine, cand)
        return SessionKey(machine, f"{random_session_name()}-{secrets.token_hex(2)}")

    def on_cwd_change(self, window: Any, data: dict[str, Any]) -> None:
        cwd = str(data.get("cwd") or "")
        if cwd:
            self._window_cwds[int(window.id)] = cwd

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
                raw_cwd = getattr(window, "cwd_of_child", None)
                child_cwd = raw_cwd() if callable(raw_cwd) else raw_cwd
                if child_cwd and os.path.isdir(str(child_cwd)):
                    return str(child_cwd)
            if fallback_cwd and os.path.isdir(fallback_cwd):
                return fallback_cwd
            return _HOME

        hc_id = self.window_hc_id(window) if window is not None else None
        if hc_id and addr_machine(hc_id) == target_machine:
            with suppress(*RECOVERABLE_ERRORS):
                info = self.client.terminal_get(
                    hc_id, timeout=HerdrClient.REMOTE_CWD_TIMEOUT
                )
                fg = info.get("foreground") or {}
                cwd = fg.get("cwd") or info.get("cwd")
                if cwd:
                    return str(cwd)
        return None

    def mark_terminal_seen(
        self, hc_id: str, token: tuple[int, int] | None = None
    ) -> None:
        if not hc_id:
            return
        resolved = (
            token or self._term_tokens.get(hc_id) or self.subscriber.term_token(hc_id)
        )
        if resolved is not None:
            prev = self._seen_turn_ms.get(hc_id)
            if prev is None or resolved > prev:
                self._seen_turn_ms[hc_id] = resolved
        # Sync once against the next terminal.list in case OSC 7501 arrived ahead of hc events.
        self._sync_seen_addrs.add(hc_id)

    def is_terminal_seen(self, term: dict[str, Any]) -> bool:
        root = term.get("status")
        if (
            not isinstance(root, dict)
            or str(root.get("state") or "") not in OSC_UNSEEN_STATES
        ):
            return False
        addr = str(term.get("address") or "")
        seen = self._seen_turn_ms.get(addr)
        if seen is None:
            return False
        return term_status_token(term) <= seen

    def on_focus_change(self, window: Any, data: dict[str, Any]) -> None:
        focused = bool(data.get("focused"))
        if self.is_hub_window(window):
            if focused:
                was_visible = self._hub_visible
                self._hub_visible = True
                if not was_visible:
                    sent_cached = self._broadcast_cached_shown()
                    self.push_hub_snapshot(shown=not sent_cached)
                else:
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
        if (
            self.window_session_key(window) is not None
            or self.tm_session_key(self._window_tm(window)) is not None
        ):
            self.note_last_session_os_window(int(window.os_window_id))
        if hc_id := self.window_hc_id(window):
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
                if hasattr(window, "program_status_seen_by_user"):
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
        active_tab = getattr(tm, "active_tab", None)
        active_tab_index = 0

        for tab in getattr(tm, "tabs", ()):
            windows_data: list[WindowSnap] = []
            active_window = getattr(tab, "active_window", None)
            active_hc_id: str | None = None

            for w in tab:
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
            or getattr(self.boss, "is_quitting", False)
            or self._shutting_down
        ):
            return
        os_wid = int(tm.os_window_id)
        if not reset and os_wid in self._autosave_timers:
            return
        key = key_hint or self.tm_session_key(tm)
        if key is None:
            return

        self._cancel_autosave_timer(tm)

        def _fire(_timer_id: int | None) -> None:
            self._autosave_timers.pop(os_wid, None)
            live_tm = self.boss.os_window_map.get(os_wid)
            if (
                self._shutting_down
                or getattr(self.boss, "is_quitting", False)
                or live_tm is None
                or live_tm in self._detaching_tms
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

        tid = self._schedule_timer(_AUTOSAVE_DEBOUNCE_SECONDS, _fire)
        if tid is not None:
            self._autosave_timers[os_wid] = tid

    def _flush_saves(self) -> None:
        while True:
            with self._save_lock:
                if not self._pending_saves:
                    return
                key, snap = self._pending_saves.popitem()
            try:
                if snap is None:
                    self.store.drop_snapshot(key)
                else:
                    self.store.save_snapshot(key, snap)
            except RECOVERABLE_ERRORS as exc:
                self._last_saved_layout.pop(key, None)
                _log_kitty_error(f"herdr autosave failed for {key.display}: {exc}")

    def _run_store_sync(self, keys: Iterable[SessionKey], fn: Callable[[], _T]) -> _T:
        with self._save_lock:
            for key in keys:
                self._pending_saves.pop(key, None)
        return self._save_executor.submit(fn).result()

    def save_on_detach(self, tm: Any, key: SessionKey) -> None:
        self._cancel_autosave_timer(tm)
        snap = self._snapshot_tab_manager(tm)
        if not snap["tabs"]:
            return
        self._last_saved_layout[key] = snapshot_layout_payload(snap)
        full_snap: SessionSnapshot = {
            **snap,
            "updated_ms": int(time.time() * 1000),
        }
        self._run_store_sync(
            (key,), lambda: self.store.save_snapshot(key, full_snap, touch=True)
        )

    def drop_snapshot_sync(self, key: SessionKey) -> None:
        self._last_saved_layout.pop(key, None)
        self._run_store_sync((key,), lambda: self.store.drop_snapshot(key))

    def has_pending_recovery(self) -> bool:
        now = time.monotonic()
        self._prune_dropped_sessions(now)
        return bool(self._dropped_panes or self._recently_dropped_sessions)

    def _prune_dropped_sessions(self, now: float | None = None) -> None:
        ts = time.monotonic() if now is None else now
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
            machines = {
                str(m.get("name") or ""): str(m.get("state") or "")
                for m in (listing.get("machines") or [])
            }
            if machines.get(key.machine) != "connected":
                return True
            for term in listing.get("terminals") or []:
                if str(term.get("address") or "") == hc_id:
                    return term.get("state") == "live" and (
                        term.get("pid") is None or term.get("reason") is not None
                    )
            return False
        try:
            term = self.client.terminal_get(
                hc_id, timeout=HerdrClient.REMOTE_CWD_TIMEOUT
            )
        except HerdrRPCError:
            return False
        except RECOVERABLE_ERRORS:
            return True
        return term.get("state") == "live" and (
            term.get("pid") is None or term.get("reason") is not None
        )

    def on_close(self, window: Any, data: dict[str, Any]) -> None:
        wid = int(window.id)
        hc_id = self.window_hc_id(window)
        self._bound_window_ids.discard(wid)
        self._window_had_unseen.pop(wid, None)
        self._window_cwds.pop(wid, None)
        self._pending_tags.pop(wid, None)
        if hc_id:
            self._reopen_seen.discard(hc_id)
            self._sync_seen_addrs.discard(hc_id)

        if self.is_hub_window(window):
            self._hub_visible = False
            return

        tm = self._window_tm(window)
        if tm is None or tm in self._detaching_tms:
            return

        key = self.window_session_key(window) or self.tm_session_key(tm)
        if key is None:
            return

        reason = data.get("reason")
        cause = data.get("cause")
        if reason in ("os_window", "quit"):
            self._detaching_tms.add(tm)
            self.forget_os_window(int(window.os_window_id))
            self._recently_dropped_sessions.pop(key, None)
            self._dropped_panes.pop(key, None)
            try:
                self.save_on_detach(tm, key)
            except RECOVERABLE_ERRORS as exc:
                _log_kitty_error(f"herdr on_close save failed: {exc}")
            if self.is_hub_visible():
                self.schedule_hub_push()
            return

        if reason == "window" and hc_id:
            other_hc_windows = any(
                w is not window and self.window_hc_id(w)
                for t in getattr(tm, "tabs", ())
                for w in t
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
                    _log_kitty_error(f"herdr on_close kill failed for {hc_id}: {exc}")
                if dropped := self._dropped_panes.get(key):
                    dropped.discard(hc_id)
                    if not dropped:
                        self._dropped_panes.pop(key, None)

            if other_hc_windows:
                self.schedule_autosave(tm, key_hint=key, reset=True)
            else:
                self._cancel_autosave_timer(tm)
                self.forget_os_window(int(window.os_window_id))
                self._recently_dropped_sessions.pop(key, None)
                self._dropped_panes.pop(key, None)
                try:
                    self.drop_snapshot_sync(key)
                except RECOVERABLE_ERRORS as exc:
                    _log_kitty_error(
                        f"herdr on_close drop failed for {key.display}: {exc}"
                    )
            if self.is_hub_visible():
                self.schedule_hub_push()

    def on_quit(self, _window: Any, data: dict[str, Any]) -> None:
        if not data.get("confirmed"):
            return
        for tm in list(getattr(self.boss, "all_tab_managers", ())):
            if tm in self._detaching_tms:
                continue
            key = self.tm_session_key(tm)
            if key is None:
                continue
            self._detaching_tms.add(tm)
            with suppress(*RECOVERABLE_ERRORS):
                self.save_on_detach(tm, key)
        self.shutdown()

    def shutdown(self) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
        for tid in list(self._autosave_timers.values()):
            self._cancel_timer(tid)
        self._autosave_timers.clear()
        self._cancel_timer(self._hub_debounce_timer)
        self._hub_debounce_timer = None
        self._cancel_timer(self._pending_hide_fallback_timer)
        self._pending_hide_fallback_timer = None
        self._cancel_timer(self._pending_flush_timer)
        self._pending_flush_timer = None

        self._stop_hub_server()
        self.subscriber.stop()
        self._save_executor.shutdown(wait=True)
        self._hub_push_executor.shutdown(wait=False)
        self.client.close()

    def _trigger_urgent_bell(self, addr: str) -> None:
        win = self._find_window_by_hc_id(addr)
        if win is not None:
            if self._is_window_focused(win):
                return
            os_wid = int(win.os_window_id)
            if hasattr(win, "on_bell"):
                win.on_bell()
            if hasattr(self.boss, "ring_bell_if_allowed"):
                self.boss.ring_bell_if_allowed(os_wid)
            with suppress(ImportError, RuntimeError):
                fdt = _fdt()
                if hasattr(fdt, "request_attention"):
                    fdt.request_attention(os_wid)
            return

        target_os_wid = self._attention_os_window_id()
        if hasattr(self.boss, "ring_bell_if_allowed"):
            self.boss.ring_bell_if_allowed(target_os_wid)
        if target_os_wid:
            with suppress(ImportError, RuntimeError):
                fdt = _fdt()
                if hasattr(fdt, "request_attention"):
                    fdt.request_attention(target_os_wid)

    def _attention_os_window_id(self) -> int:
        if self._last_session_os_wid is not None:
            tm = self.boss.os_window_map.get(self._last_session_os_wid)
            if tm is not None and self.tm_session_key(tm) is not None:
                return int(tm.os_window_id)
        for tm in getattr(self.boss, "all_tab_managers", ()):
            if self.tm_session_key(tm) is not None:
                return int(tm.os_window_id)
        hub_tm = self.find_hub_tm()
        if hub_tm is not None:
            return int(hub_tm.os_window_id)
        return 0

    def _recovery_key_for_addr(self, addr: str) -> SessionKey | None:
        for key, addrs in self._dropped_panes.items():
            if addr in addrs:
                return key
        if sess_name := self.subscriber.session_for_addr(addr):
            return SessionKey(addr_machine(addr), sess_name)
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
    ) -> Any:
        anchor = getattr(tm, "active_window", None)
        if anchor is None:
            for tab in getattr(tm, "tabs", ()):
                anchor = getattr(tab, "active_window", None) or next(iter(tab), None)
                if anchor is not None:
                    break
        return self.launch_hc_window(
            key,
            hc_id,
            is_task=is_task,
            cwd=cwd,
            location="tab",
            src_win=anchor,
            title=title,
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
                if dropped := self._dropped_panes.get(key):
                    dropped.discard(addr)
                    if not dropped:
                        self._dropped_panes.pop(key, None)
                if self._find_window_by_hc_id(addr) is None:
                    self._reattach_pane_in_tm(tm, key, addr)
            elif key in self._recently_dropped_sessions:
                self._recently_dropped_sessions.pop(key, None)
                self._dropped_panes.pop(key, None)
                self.open_session(key, hide_hub=False)

        if missed_resync and (self._dropped_panes or self._recently_dropped_sessions):
            try:
                listing = self.client.terminal_list(include_finished=True)
            except RECOVERABLE_ERRORS:
                return
            all_terms = self.client.terminals_by_addr(listing)
            machines = {
                str(m.get("name") or ""): str(m.get("state") or "")
                for m in (listing.get("machines") or [])
            }
            for key, dropped_addrs in list(self._dropped_panes.items()):
                if key.machine is not None and machines.get(key.machine) != "connected":
                    continue
                tm = self._find_open_session_tm(key)
                if tm is None:
                    continue
                for addr in list(dropped_addrs):
                    info = all_terms.get(addr)
                    if (
                        info is not None
                        and info.get("state") == "live"
                        and info.get("pid") is not None
                    ):
                        dropped_addrs.discard(addr)
                        if self._find_window_by_hc_id(addr) is None:
                            self._reattach_pane_in_tm(
                                tm,
                                key,
                                addr,
                                is_task=not info.get("rm", True),
                            )
                if not dropped_addrs:
                    self._dropped_panes.pop(key, None)

            for key in list(self._recently_dropped_sessions):
                if key.machine is not None and machines.get(key.machine) != "connected":
                    continue
                has_live = any(
                    addr_machine(addr) == key.machine
                    and (info.get("labels") or {}).get(LABEL_KITTY_SESSION) == key.name
                    and info.get("state") == "live"
                    and info.get("pid") is not None
                    for addr, info in all_terms.items()
                )
                if has_live:
                    self._recently_dropped_sessions.pop(key, None)
                    self._dropped_panes.pop(key, None)
                    self.open_session(key, hide_hub=False)

    def engine_tick(self) -> None:
        self.flush_pending_tags()
        for addr in self.subscriber.drain_bells():
            self._trigger_urgent_bell(addr)
        self._process_recovery()
        hub_dirty = self.subscriber.consume_hub_dirty()
        immediate_push = self._consume_hub_immediate_push()
        if immediate_push:
            self.push_hub_snapshot()
        elif hub_dirty and self.is_hub_visible():
            self.schedule_hub_push()

    def is_hub_visible(self) -> bool:
        hub_tm = self.find_hub_tm()
        if hub_tm is None:
            return False
        with suppress(ImportError, RuntimeError):
            fdt = _fdt()
            if hasattr(fdt, "os_window_is_invisible"):
                return not bool(fdt.os_window_is_invisible(int(hub_tm.os_window_id)))
        return self._hub_visible

    def _is_hub_focused(self, hub_os_wid: int) -> bool:
        with suppress(ImportError, RuntimeError):
            fdt = _fdt()
            if hasattr(fdt, "os_window_is_invisible") and fdt.os_window_is_invisible(
                hub_os_wid
            ):
                return False
            if hasattr(fdt, "current_focused_os_window_id"):
                return int(fdt.current_focused_os_window_id()) == hub_os_wid
        return self._hub_visible

    def _hide_hub_window(self, hub_os_wid: int) -> None:
        self._hub_visibility_gen += 1
        self._cancel_timer(self._pending_hide_fallback_timer)
        self._pending_hide_fallback_timer = None
        self._hub_visible = False
        with suppress(ImportError, RuntimeError):
            _fdt().toggle_os_window_visibility(hub_os_wid, False)

    def _show_hub_window(self, hub_os_wid: int) -> None:
        was_visible = self.is_hub_visible()
        self._hub_visibility_gen += 1
        self._cancel_timer(self._pending_hide_fallback_timer)
        self._pending_hide_fallback_timer = None
        self._hub_visible = True
        with suppress(ImportError, RuntimeError):
            _fdt().toggle_os_window_visibility(
                hub_os_wid, visible=True, move_to_active_screen=True
            )
        if hasattr(self.boss, "focus_os_window"):
            self.boss.focus_os_window(hub_os_wid)
        sent_cached = self._broadcast_cached_shown() if not was_visible else False
        self.push_hub_snapshot(shown=(not was_visible) and not sent_cached)

    def _focus_and_hide_hub(self, target_os_wid: int) -> None:
        hub_tm = self.find_hub_tm()
        hub_os_wid = int(hub_tm.os_window_id) if hub_tm is not None else 0
        try:
            fdt = _fdt()
        except ImportError:
            fdt = None
        if (
            fdt is not None
            and getattr(fdt, "current_focused_os_window_id", lambda: 0)()
            == target_os_wid
        ):
            if hub_os_wid:
                self._hide_hub_window(hub_os_wid)
            return
        is_wayland = False
        with suppress(ImportError):
            is_wayland = bool(
                getattr(
                    importlib.import_module("kitty.constants"),
                    "is_wayland",
                    lambda: False,
                )()
            )
        if fdt is not None and is_wayland and hasattr(fdt, "run_with_activation_token"):
            hide_gen = self._hub_visibility_gen
            finished = False

            def _doit(token: str = "") -> None:
                nonlocal finished
                if finished:
                    return
                finished = True
                self._cancel_timer(self._pending_hide_fallback_timer)
                self._pending_hide_fallback_timer = None
                if self._hub_visibility_gen != hide_gen:
                    return
                try:
                    fdt.focus_os_window(target_os_wid, True, token)
                finally:
                    if hub_os_wid:
                        self._hide_hub_window(hub_os_wid)

            if fdt.run_with_activation_token(_doit):
                if not finished:
                    # Compositors can drop or delay xdg_activation_token_v1.done for
                    # layer-shell surfaces; hide via fallback timer so one keypress suffices.
                    self._cancel_timer(self._pending_hide_fallback_timer)
                    self._pending_hide_fallback_timer = self._schedule_timer(
                        _ACTIVATION_FALLBACK_SECONDS,
                        lambda _tid: _doit(""),
                    )
                return
        if hasattr(self.boss, "focus_os_window"):
            self.boss.focus_os_window(target_os_wid)
        if hub_os_wid:
            self._hide_hub_window(hub_os_wid)

    def _create_hub_window(self) -> Any:
        launch_mod = importlib.import_module("kitty.launch")
        kitty_exe = importlib.import_module("kitty.constants").kitty_exe()
        use_panel = False
        with suppress(ImportError, RuntimeError):
            fdt = _fdt()
            use_panel = bool(
                hasattr(fdt, "is_layer_shell_supported")
                and fdt.is_layer_shell_supported()
            )
        if use_panel:
            launch_args = [
                "--type=os-panel",
                "--os-panel=edge=center-sized",
                "--os-panel=layer=top",
                "--os-panel=focus-policy=on-demand",
                f"--os-panel=columns={HUB_PANEL_COLUMNS}",
                f"--os-panel=lines={HUB_PANEL_LINES}",
                f"--os-window-class={HUB_WINDOW_CLASS}",
                f"--var={USER_VAR_HC_HUB}=1",
                f"--cwd={_HOME}",
            ]
        else:
            launch_args = [
                "--type=os-window",
                f"--os-window-class={HUB_WINDOW_CLASS}",
                f"--var={USER_VAR_HC_HUB}=1",
                f"--cwd={_HOME}",
            ]
        opts, _ = launch_mod.parse_launch_args(launch_args)
        win = launch_mod.launch(
            self.boss, opts, [kitty_exe, "+kitten", self._status_kitten_path()]
        )
        if win is not None:
            self._hub_visibility_gen += 1
            self._hub_visible = True
            if hasattr(self.boss, "focus_os_window"):
                self.boss.focus_os_window(win.os_window_id)
            self.push_hub_snapshot(shown=True)
        return win

    def focus_last_session_or_hide_hub(self) -> bool:
        if self._last_session_os_wid is not None:
            tm = self.boss.os_window_map.get(self._last_session_os_wid)
            if tm is not None and self.tm_session_key(tm) is not None:
                self._focus_and_hide_hub(int(tm.os_window_id))
                return True
        for tm in getattr(self.boss, "all_tab_managers", ()):
            if self.tm_session_key(tm) is not None:
                self._focus_and_hide_hub(int(tm.os_window_id))
                return True
        hub_tm = self.find_hub_tm()
        if hub_tm is not None:
            self._hide_hub_window(int(hub_tm.os_window_id))
        return False

    def toggle_hub(self, *, toggle: bool = False) -> None:
        hub_tm = self.find_hub_tm()
        if hub_tm is not None:
            hub_os_wid = int(hub_tm.os_window_id)
            if toggle and self._is_hub_focused(hub_os_wid):
                self.focus_last_session_or_hide_hub()
                return
            active_tm = getattr(self.boss, "active_tab_manager", None)
            if active_tm is not None and self.tm_session_key(active_tm) is not None:
                self.note_last_session_os_window(int(active_tm.os_window_id))
            self._show_hub_window(hub_os_wid)
            return
        self._create_hub_window()

    def _pick_best_detached_local_session(self) -> SessionKey | None:
        try:
            listing = self.client.terminal_list(include_finished=True)
        except RECOVERABLE_ERRORS:
            return None
        terms = listing.get("terminals") or []
        terms_by_addr = {
            str(t["address"]): t
            for t in terms
            if isinstance(t, dict) and t.get("address")
        }
        try:
            local_snaps = self.store.get_all_snapshots(on=None)
        except RECOVERABLE_ERRORS:
            local_snaps = {}

        candidates: dict[str, dict[str, Any]] = {}
        for addr, term in terms_by_addr.items():
            if addr_machine(addr) is not None:
                continue
            if term.get("state") != "live" and term.get("rm", True):
                continue
            sess_display = _resolve_term_session(addr, terms_by_addr, {})
            if not sess_display or ":" in sess_display:
                continue
            cand = candidates.setdefault(
                sess_display, {"urgent": False, "fallback_ms": 0}
            )
            root = term.get("status")
            is_urgent_osc = (
                term.get("state") == "live"
                and isinstance(root, dict)
                and str(root.get("state") or "") in OSC_URGENT_STATES
            )
            is_failed_task = (
                not term.get("rm", True)
                and term.get("state") != "live"
                and term.get("exit_code") not in (None, 0)
            )
            if is_urgent_osc or is_failed_task:
                cand["urgent"] = True
            for ts_key in ("status_ms", "created_ms"):
                raw_ts = term.get(ts_key)
                if isinstance(raw_ts, (int, float)):
                    cand["fallback_ms"] = max(cand["fallback_ms"], int(raw_ts))

        if not candidates:
            return None

        best_name = max(
            candidates,
            key=lambda name: (
                1 if candidates[name]["urgent"] else 0,
                int((local_snaps.get(name) or {}).get("updated_ms") or 0),
                candidates[name]["fallback_ms"],
                name,
            ),
        )
        return SessionKey(None, best_name)

    def boot(self, mode: str = "session") -> None:
        if mode == "hub":
            self.toggle_hub(toggle=True)
            return
        if mode == "new":
            self.open_session(self.pick_new_session_key(None), hide_hub=True)
            return
        if mode != "session":
            raise ValueError(f"Unsupported boot mode: {mode!r}")

        if self._last_session_os_wid is not None:
            tm = self.boss.os_window_map.get(self._last_session_os_wid)
            if tm is not None and self.tm_session_key(tm) is not None:
                self._focus_and_hide_hub(int(tm.os_window_id))
                return
        for tm in getattr(self.boss, "all_tab_managers", ()):
            if self.tm_session_key(tm) is not None:
                os_wid = int(tm.os_window_id)
                self.note_last_session_os_window(os_wid)
                self._focus_and_hide_hub(os_wid)
                return

        if (best := self._pick_best_detached_local_session()) is not None:
            self.open_session(best, hide_hub=True)
            return
        self.open_session(self.pick_new_session_key(None), hide_hub=True)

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
        hc_bin = find_hc_binary()
        cmd = (
            make_task_viewer_cmd(hc_bin, hc_id)
            if is_task
            else [hc_bin, "attach", "--history", str(history_lines()), hc_id]
        )
        win = launch_mod.launch(
            self.boss,
            opts,
            cmd,
            target_tab=target_tab,
            force_target_tab=(not is_tab) and (target_tab is not None),
        )
        if win is not None:
            self._bind_window(win, key, hc_id)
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
        session = build_or_create_session(
            self.store,
            key,
            seen_hc_ids=seen_hc_ids,
            is_seen=self.is_terminal_seen,
        )
        self._reopen_seen.update(seen_hc_ids)
        os_window_id = int(self.boss.add_os_window(session))
        self.note_last_session_os_window(os_window_id)
        if (tm := self.boss.os_window_map.get(os_window_id)) is not None:
            for tab in getattr(tm, "tabs", ()):
                for w in tab:
                    self._ensure_window_bound(w)
        if hide_hub:
            self._focus_and_hide_hub(os_window_id)
        return os_window_id

    def focus_window(self, window_id: int) -> None:
        os_wid = self.boss.set_active_window(
            window_id, switch_os_window_if_needed=False
        )
        if os_wid is not None:
            self.note_last_session_os_window(int(os_wid))
            self._focus_and_hide_hub(int(os_wid))

    def _pick_session_for_orphan(self, hc_id: str) -> SessionKey:
        machine = addr_machine(hc_id)
        if self._last_session_os_wid is not None:
            tm = self.boss.os_window_map.get(self._last_session_os_wid)
            if (k := self.tm_session_key(tm)) is not None and k.machine == machine:
                return k
        for tm in getattr(self.boss, "all_tab_managers", ()):
            if (k := self.tm_session_key(tm)) is not None and k.machine == machine:
                return k
        return self.pick_new_session_key(machine)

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
            key = self._pick_session_for_orphan(hc_id)
            with suppress(*RECOVERABLE_ERRORS):
                self.client.terminal_label(hc_id, {LABEL_KITTY_SESSION: key.name})

        tm = self._find_open_session_tm(key)
        if tm is None:
            self.open_session(key, hide_hub=False)
            tm = self._find_open_session_tm(key)
            if tm is None:
                return
        os_wid = int(tm.os_window_id)
        for tab in getattr(tm, "tabs", ()):
            for w in tab:
                if self.window_hc_id(w) == hc_id:
                    self.boss.set_active_window(w.id, switch_os_window_if_needed=False)
                    self._focus_and_hide_hub(os_wid)
                    return
        new_win = self._reattach_pane_in_tm(
            tm, key, hc_id, is_task=is_task, cwd=cwd, title=title
        )
        if new_win is not None:
            self.boss.set_active_window(new_win.id, switch_os_window_if_needed=False)
        self._focus_and_hide_hub(os_wid)

    def remove_terminal(self, hc_id: str) -> None:
        for tm in list(getattr(self.boss, "all_tab_managers", ())):
            for tab in list(getattr(tm, "tabs", ())):
                for w in list(tab):
                    if self.window_hc_id(w) == hc_id:
                        self.boss.mark_window_for_close(w)
        self.client.terminal_kill(hc_id, remove=True)
        self.client.terminal_rm(hc_id)

    def rename_session(self, old_key: SessionKey, new_name: str) -> SessionKey:
        open_tm = self._find_open_session_tm(old_key)
        if open_tm is not None:
            self._cancel_autosave_timer(open_tm)
        cleaned = new_name.strip()
        keys: tuple[SessionKey, ...] = (
            (old_key, SessionKey(old_key.machine, cleaned))
            if cleaned and cleaned != old_key.name
            else (old_key,)
        )
        open_keys = self._open_session_keys()
        new_key = self._run_store_sync(
            keys,
            lambda: self.store.rename(old_key, new_name, open_sessions=open_keys),
        )
        self._last_saved_layout.pop(old_key, None)
        if open_tm is not None and new_key != old_key:
            for tab in getattr(open_tm, "tabs", ()):
                for w in tab:
                    if self.window_session_key(w) == old_key:
                        w.set_user_var(USER_VAR_HC_SESSION, new_key.display)
            self.save_on_detach(open_tm, new_key)
        return new_key

    def delete_session(self, key: SessionKey) -> None:
        open_tm = self._find_open_session_tm(key)
        if open_tm is not None:
            self._detaching_tms.add(open_tm)
            self._cancel_autosave_timer(open_tm)
        self._recently_dropped_sessions.pop(key, None)
        self._dropped_panes.pop(key, None)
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
            tok = argv[i]
            if not cmd_parts and tok == "--location" and i + 1 < len(argv):
                location = argv[i + 1]
                i += 2
                continue
            cmd_parts.append(tok)
            i += 1

        src_win = (
            self.boss.window_id_map.get(target_window_id) or self.boss.active_window
        )
        tm = (
            self.boss.os_window_map.get(src_win.os_window_id)
            if src_win is not None
            else self.boss.active_tab_manager
        )
        key = self.tm_session_key(tm)
        if key is None:
            self._show_error(
                "herdr-core run",
                "Current Kitty OS window is not attached to a herdr-core session.",
            )
            return

        cwd = self.resolve_window_cwd(src_win, target_machine=key.machine)

        def _run_line(raw_line: str) -> None:
            cmd_line = (raw_line or "").strip()
            if not cmd_line:
                return
            try:
                created = self.client.terminal_run(
                    on=key.machine,
                    line=cmd_line,
                    cwd=cwd,
                    labels={LABEL_KITTY_SESSION: key.name},
                    size=self.window_screen_size(src_win),
                )
                self.launch_hc_window(
                    key,
                    str(created["address"]),
                    is_task=True,
                    cwd=cwd,
                    location=location,
                    src_win=src_win,
                    title=cmd_line[:40],
                )
            except RECOVERABLE_ERRORS as exc:
                self._show_error("herdr-core (run)", str(exc))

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

    def quit_daemon(self) -> None:
        self.boss.quit()

    def handle_hub_action(self, payload: dict[str, Any]) -> None:
        action = payload.get("action")
        if action == "back":
            self.focus_last_session_or_hide_hub()
            return
        if action == "quit_daemon":
            self.quit_daemon()
            return
        if action == "refresh":
            self.push_hub_snapshot()
            return
        if action == "focus" and payload.get("window_id") is not None:
            self.focus_window(int(payload["window_id"]))
            return
        if action == "open" and payload.get("session"):
            self.open_session(parse_session_spec(str(payload["session"])))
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
        if action == "rm_terminal" and payload.get("hc_id"):
            self.remove_terminal(str(payload["hc_id"]))
            self.push_hub_snapshot()
            return
        if action == "rename" and payload.get("session") and payload.get("new_name"):
            self.rename_session(
                parse_session_spec(str(payload["session"])),
                str(payload["new_name"]),
            )
            self.push_hub_snapshot()
            return
        if action == "rm" and payload.get("session"):
            self.delete_session(parse_session_spec(str(payload["session"])))
            self.push_hub_snapshot()
            return
        if action == "machine_connect" and payload.get("machine"):
            self.client.machine_connect(str(payload["machine"]))
            self.push_hub_snapshot()
            return
        if action == "machine_rm" and payload.get("machine"):
            self.client.machine_rm(str(payload["machine"]))
            self.push_hub_snapshot()
            return
        raise ValueError(f"Unsupported hub-action: {action!r}")

    def _collect_kitty_windows(self) -> tuple[set[str], dict[str, dict[str, Any]]]:
        open_sessions: set[str] = set()
        win_by_hc_id: dict[str, dict[str, Any]] = {}
        for tm in getattr(self.boss, "all_tab_managers", ()):
            if self.is_hub_tm(tm):
                continue
            os_sess = ""
            for tab in getattr(tm, "tabs", ()):
                tab_title = str(
                    getattr(tab, "title", None) or getattr(tab, "name", "") or ""
                )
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
                            "window_title": str(getattr(win, "title", "") or ""),
                            "session": hc_sess,
                            "focused": self._is_window_focused(win),
                        }
            if os_sess:
                open_sessions.add(os_sess)
        return open_sessions, win_by_hc_id

    def _build_snapshot_from_listing(
        self,
        open_sessions: set[str],
        win_by_hc_id: dict[str, dict[str, Any]],
        hc_listing: dict[str, Any] | None,
        *,
        error: str = "",
    ) -> StatusSnapshot:
        for term in (hc_listing or {}).get("terminals") or []:
            if not isinstance(term, dict) or not term.get("address"):
                continue
            addr = str(term["address"])
            token = term_status_token(term)
            self._term_tokens[addr] = token
            open_info = win_by_hc_id.get(addr)
            if addr in self._sync_seen_addrs or (
                open_info is not None and open_info.get("focused")
            ):
                wid = int(open_info["window_id"]) if open_info is not None else -1
                if not self._window_had_unseen.get(wid, False):
                    prev = self._seen_turn_ms.get(addr)
                    if prev is None or token > prev:
                        self._seen_turn_ms[addr] = token
                self._sync_seen_addrs.discard(addr)
        return build_status_snapshot(
            open_sessions,
            win_by_hc_id,
            hc_listing,
            is_seen=self.is_terminal_seen,
            error=error,
        )

    def _start_hub_server(self) -> None:
        if self._hub_server_sock is not None:
            return
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.setblocking(False)
        server.bind(self._hub_socket_addr)
        server.listen(8)
        stop_r, stop_w = socket.socketpair()
        stop_r.setblocking(False)
        self._hub_server_sock = server
        self._hub_stop_r = stop_r
        self._hub_stop_w = stop_w
        self._hub_accept_thread = threading.Thread(
            target=self._accept_loop, name="herdr-hub-sock", daemon=True
        )
        self._hub_accept_thread.start()

    def _stop_hub_server(self) -> None:
        if self._hub_stop_w is not None:
            with suppress(OSError):
                self._hub_stop_w.send(b"x")
        if self._hub_accept_thread is not None and self._hub_accept_thread.is_alive():
            self._hub_accept_thread.join(timeout=2.0)
        self._hub_accept_thread = None
        for sock_attr in ("_hub_server_sock", "_hub_stop_r", "_hub_stop_w"):
            sock = getattr(self, sock_attr)
            if sock is not None:
                with suppress(OSError):
                    sock.close()
                setattr(self, sock_attr, None)
        with self._hub_clients_lock:
            for client in self._hub_clients:
                with suppress(OSError):
                    client.close()
            self._hub_clients.clear()

    def _accept_loop(self) -> None:
        server = self._hub_server_sock
        stop_r = self._hub_stop_r
        if server is None or stop_r is None:
            return
        with selectors.DefaultSelector() as sel:
            sel.register(server, selectors.EVENT_READ, data="accept")
            sel.register(stop_r, selectors.EVENT_READ, data="stop")
            while not self._shutting_down:
                for key, _ in sel.select():
                    if key.data == "stop":
                        return
                    while True:
                        try:
                            conn, _ = server.accept()
                        except BlockingIOError:
                            break
                        except OSError:
                            return
                        conn.settimeout(_HUB_CLIENT_SEND_TIMEOUT_SECONDS)
                        # Send cached frame under the same lock as _broadcast_frame so
                        # concurrent stream writes cannot interleave mid-JSON line.
                        with self._hub_clients_lock:
                            cached = self._hub_last_frame
                            if cached is not None and not self._send_to_client(
                                conn, cached
                            ):
                                continue
                            self._hub_clients.append(conn)
                        with self._hub_push_lock:
                            self._hub_client_connected = True
                        self.subscriber.wake()

    def _consume_hub_immediate_push(self) -> bool:
        with self._hub_push_lock:
            connected = self._hub_client_connected
            self._hub_client_connected = False
            repush = self._hub_repush_needed
            self._hub_repush_needed = False
        return connected or repush

    def _send_to_client(self, conn: socket.socket, frame: bytes) -> bool:
        try:
            conn.sendall(frame)
        except OSError:
            with suppress(OSError):
                conn.close()
            return False
        return True

    def _broadcast_frame(
        self, frame: bytes, *, snapshot: StatusSnapshot | None = None
    ) -> None:
        with self._hub_clients_lock:
            self._hub_last_frame = frame
            if snapshot is not None:
                self._hub_last_snapshot = snapshot
            dead: list[socket.socket] = []
            for conn in self._hub_clients:
                if not self._send_to_client(conn, frame):
                    dead.append(conn)
            for conn in dead:
                self._hub_clients.remove(conn)

    def _broadcast_cached_shown(self) -> bool:
        with self._hub_clients_lock:
            snap = self._hub_last_snapshot
            if snap is None:
                return False
            frame = encode_hub_message(snap, shown=True)
            self._hub_last_frame = frame
            dead: list[socket.socket] = []
            for conn in self._hub_clients:
                if not self._send_to_client(conn, frame):
                    dead.append(conn)
            for conn in dead:
                self._hub_clients.remove(conn)
            return True

    def schedule_hub_push(self) -> None:
        if self._shutting_down or self._hub_debounce_timer is not None:
            return

        def _fire(_timer_id: int | None) -> None:
            self._hub_debounce_timer = None
            if not self._shutting_down:
                self.push_hub_snapshot()

        self._hub_debounce_timer = self._schedule_timer(_HUB_DEBOUNCE_SECONDS, _fire)

    def push_hub_snapshot(self, *, shown: bool = False, sync: bool = False) -> None:
        if self._shutting_down:
            return
        self._last_hub_push_at = time.monotonic()
        open_sessions, win_by_hc_id = self._collect_kitty_windows()
        if sync:
            self._fetch_and_broadcast(open_sessions, win_by_hc_id, shown=shown)
            return

        with self._hub_push_lock:
            if shown:
                self._hub_push_shown = True
            if self._hub_push_in_flight:
                self._hub_push_pending = True
                return
            self._hub_push_in_flight = True
            use_shown = self._hub_push_shown
            self._hub_push_shown = False

        self._hub_push_executor.submit(
            self._hub_push_worker, open_sessions, win_by_hc_id, use_shown
        )

    def _fetch_and_broadcast(
        self,
        open_sessions: set[str],
        win_by_hc_id: dict[str, dict[str, Any]],
        *,
        shown: bool,
    ) -> None:
        hc_listing: dict[str, Any] | None = None
        err = ""
        try:
            hc_listing = self.client.terminal_list(include_finished=True)
        except RECOVERABLE_ERRORS as exc:
            err = f"hc: {exc}"
        snap = self._build_snapshot_from_listing(
            open_sessions, win_by_hc_id, hc_listing, error=err
        )
        self._broadcast_frame(encode_hub_message(snap, shown=shown), snapshot=snap)

    def _hub_push_worker(
        self,
        open_sessions: set[str],
        win_by_hc_id: dict[str, dict[str, Any]],
        shown: bool,
    ) -> None:
        try:
            self._fetch_and_broadcast(open_sessions, win_by_hc_id, shown=shown)
        finally:
            retrigger = False
            with self._hub_push_lock:
                self._hub_push_in_flight = False
                if self._hub_push_pending and not self._shutting_down:
                    self._hub_push_pending = False
                    self._hub_repush_needed = True
                    retrigger = True
            if retrigger:
                self.subscriber.wake()


def get_engine(boss: Any) -> HerdrEngine:
    engine = _engines.get(boss)
    if engine is None:
        engine = HerdrEngine(boss)
        _engines[boss] = engine
    return engine
