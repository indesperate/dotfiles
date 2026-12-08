from __future__ import annotations

import ctypes
import importlib
import os
import secrets
import selectors
import socket
import threading
import time
import weakref
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from typing import TYPE_CHECKING, Any, TypeVar

from .common import (
    ACTIVITY_SECTIONS,
    HOME,
    HUB_MIN_ROWS,
    HUB_PANEL_COLUMNS,
    HUB_WINDOW_CLASS,
    LABEL_KITTY_SESSION,
    OSC_UNSEEN_STATES,
    RECOVERABLE_ERRORS,
    SHELL_BIN_NAMES,
    USER_VAR_HC_HUB,
    USER_VAR_HC_ID,
    USER_VAR_HC_SESSION,
    WRAPPER_TITLES,
    SessionKey,
    SessionSnapshot,
    StatusEntry,
    StatusSnapshot,
    TabSnap,
    WindowSnap,
    addr_machine,
    clamp_hub_rows,
    encode_hub_message,
    hc_term_osc_records,
    hub_socket_address,
    kitty_remote_action,
    listing_machine_states,
    listing_terms_by_addr,
    log_kitty_error,
    make_pane_cmd,
    parse_machine_add_spec,
    parse_session_spec,
    random_session_name,
    short_cwd,
    snapshot_layout_payload,
    split_session_display,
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
from .layout import build_or_create_session
from .rpc import HcEventSubscriber, HerdrClient, HerdrRPCError, find_hc_binary
from .store import WorkspaceStore

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Sequence

_T = TypeVar("_T")

_AUTOSAVE_DEBOUNCE_SECONDS = 1.0
_HUB_DEBOUNCE_SECONDS = 0.05
_HUB_FOCUS_REFRESH_MIN_INTERVAL_SECONDS = 0.25
_HUB_CLIENT_SEND_TIMEOUT_SECONDS = 0.2
_ACTIVATION_FALLBACK_SECONDS = 0.12
_X11_HUB_FOCUS_VERIFY_SECONDS = 0.05
_PANEL_RESIZE_SETTLE_SECONDS = 0.15
_PANEL_RESIZE_TIMEOUT_SECONDS = 0.35
_DROPPED_SESSION_TTL_SECONDS = 60.0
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


def _is_wayland() -> bool:
    with suppress(ImportError):
        return bool(importlib.import_module("kitty.constants").is_wayland())
    return False


_X11_PROPERTY_NOTIFY = 28
_X11_CLIENT_MESSAGE = 33
_X11_SUBSTRUCTURE_REDIRECT_MASK = 1 << 20
_X11_SUBSTRUCTURE_NOTIFY_MASK = 1 << 19
_X11_PROPERTY_CHANGE_MASK = 1 << 22
_X11_XA_ATOM = 4
_X11_XA_CARDINAL = 6
_X11_XA_WINDOW = 33
_X11_PROP_MODE_REPLACE = 0
_X11_PROP_MODE_APPEND = 2
_X11_ALL_DESKTOPS = 0xFFFFFFFF


class _XClientMessageEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("window", ctypes.c_ulong),
        ("message_type", ctypes.c_ulong),
        ("format", ctypes.c_int),
        ("data", ctypes.c_long * 5),
    ]


class _XPropertyEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("window", ctypes.c_ulong),
        ("atom", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("state", ctypes.c_int),
    ]


class _XEvent(ctypes.Union):
    _fields_ = [
        ("xclient", _XClientMessageEvent),
        ("xproperty", _XPropertyEvent),
        ("pad", ctypes.c_long * 24),
    ]


_x11_lib_loaded = False
_x11_lib: ctypes.CDLL | None = None
_x11_leader_dpy = 0
_x11_leader_win = 0


def _get_x11_lib() -> ctypes.CDLL | None:
    global _x11_lib_loaded, _x11_lib
    if _x11_lib_loaded:
        return _x11_lib
    _x11_lib_loaded = True
    try:
        lib = ctypes.CDLL("libX11.so.6")
        lib.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        lib.XDefaultRootWindow.restype = ctypes.c_ulong
        lib.XCreateSimpleWindow.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint,
            ctypes.c_uint,
            ctypes.c_uint,
            ctypes.c_ulong,
            ctypes.c_ulong,
        ]
        lib.XCreateSimpleWindow.restype = ctypes.c_ulong
        lib.XSelectInput.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_long]
        lib.XSelectInput.restype = ctypes.c_int
        lib.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
        lib.XInternAtom.restype = ctypes.c_ulong
        lib.XGetWindowProperty.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_ulong,
            ctypes.c_long,
            ctypes.c_long,
            ctypes.c_int,
            ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_void_p),
        ]
        lib.XGetWindowProperty.restype = ctypes.c_int
        lib.XChangeProperty.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_ulong,
            ctypes.c_ulong,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_int,
        ]
        lib.XChangeProperty.restype = ctypes.c_int
        lib.XDeleteProperty.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong]
        lib.XDeleteProperty.restype = ctypes.c_int
        lib.XSendEvent.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_int,
            ctypes.c_long,
            ctypes.POINTER(_XEvent),
        ]
        lib.XSendEvent.restype = ctypes.c_int
        lib.XCheckTypedWindowEvent.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_int,
            ctypes.POINTER(_XEvent),
        ]
        lib.XCheckTypedWindowEvent.restype = ctypes.c_int
        lib.XRaiseWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        lib.XRaiseWindow.restype = ctypes.c_int
        lib.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.XSync.restype = ctypes.c_int
        lib.XFlush.argtypes = [ctypes.c_void_p]
        lib.XFlush.restype = ctypes.c_int
        lib.XFree.argtypes = [ctypes.c_void_p]
        lib.XFree.restype = ctypes.c_int
        _x11_lib = lib
    except (OSError, AttributeError):
        _x11_lib = None
    return _x11_lib


def _x11_display_and_root() -> tuple[ctypes.CDLL, int, int] | None:
    if _is_wayland():
        return None
    try:
        dpy = _fdt().x11_display()
    except (ImportError, AttributeError, RuntimeError, ValueError, TypeError):
        return None
    if not dpy:
        return None
    lib = _get_x11_lib()
    if lib is None:
        return None
    dpy_ptr = int(dpy)
    root = int(lib.XDefaultRootWindow(dpy_ptr))
    if not root:
        return None
    return lib, dpy_ptr, root


def _x11_window_xid(os_wid: int) -> int:
    try:
        return int(_fdt().x11_window_id(os_wid))
    except (ImportError, AttributeError, RuntimeError, ValueError, TypeError):
        return 0


def _x11_get_ulong_prop(
    lib: ctypes.CDLL,
    dpy: int,
    win: int,
    prop_atom: int,
    req_type: int,
    max_items: int,
) -> list[int]:
    actual_type = ctypes.c_ulong(0)
    actual_fmt = ctypes.c_int(0)
    nitems = ctypes.c_ulong(0)
    bytes_after = ctypes.c_ulong(0)
    data = ctypes.c_void_p()
    status = lib.XGetWindowProperty(
        dpy,
        win,
        prop_atom,
        0,
        max_items,
        0,
        req_type,
        ctypes.byref(actual_type),
        ctypes.byref(actual_fmt),
        ctypes.byref(nitems),
        ctypes.byref(bytes_after),
        ctypes.byref(data),
    )
    if not data.value:
        return []
    try:
        if status != 0 or actual_fmt.value != 32 or not nitems.value:
            return []
        arr = ctypes.cast(data.value, ctypes.POINTER(ctypes.c_ulong))
        return [int(arr[i]) for i in range(nitems.value)]
    finally:
        lib.XFree(data)


def _x11_set_ulong_prop(
    lib: ctypes.CDLL,
    dpy: int,
    win: int,
    prop_atom: int,
    prop_type: int,
    value: int,
) -> None:
    val = ctypes.c_ulong(value)
    lib.XChangeProperty(
        dpy,
        win,
        prop_atom,
        prop_type,
        32,
        _X11_PROP_MODE_REPLACE,
        ctypes.byref(val),
        1,
    )


def _x11_get_leader_window(lib: ctypes.CDLL, dpy: int, root: int) -> int:
    global _x11_leader_dpy, _x11_leader_win
    if _x11_leader_win and _x11_leader_dpy == dpy:
        return _x11_leader_win
    leader = int(lib.XCreateSimpleWindow(dpy, root, -1, -1, 1, 1, 0, 0, 0))
    if not leader:
        return 0
    lib.XSelectInput(dpy, leader, _X11_PROPERTY_CHANGE_MASK)
    a_leader = int(lib.XInternAtom(dpy, b"WM_CLIENT_LEADER", 0))
    a_pid = int(lib.XInternAtom(dpy, b"_NET_WM_PID", 0))
    _x11_set_ulong_prop(lib, dpy, leader, a_leader, _X11_XA_WINDOW, leader)
    _x11_set_ulong_prop(lib, dpy, leader, a_pid, _X11_XA_CARDINAL, os.getpid())
    _x11_leader_dpy = dpy
    _x11_leader_win = leader
    return leader


def _x11_server_time(lib: ctypes.CDLL, dpy: int, leader: int) -> int:
    if not leader:
        return 0
    a_user_time = int(lib.XInternAtom(dpy, b"_NET_WM_USER_TIME", 0))
    lib.XChangeProperty(
        dpy,
        leader,
        a_user_time,
        _X11_XA_CARDINAL,
        32,
        _X11_PROP_MODE_APPEND,
        None,
        0,
    )
    lib.XSync(dpy, 0)
    ev = _XEvent()
    ts = 0
    while lib.XCheckTypedWindowEvent(
        dpy, leader, _X11_PROPERTY_NOTIFY, ctypes.byref(ev)
    ):
        ts = int(ev.xproperty.time) & _X11_ALL_DESKTOPS
    return ts


def _x11_tag_client_leader(os_wids: Iterable[int]) -> None:
    ctx = _x11_display_and_root()
    if ctx is None:
        return
    lib, dpy_ptr, root = ctx
    leader = _x11_get_leader_window(lib, dpy_ptr, root)
    if not leader:
        return
    a_leader = int(lib.XInternAtom(dpy_ptr, b"WM_CLIENT_LEADER", 0))
    tagged = False
    for os_wid in os_wids:
        if xid := _x11_window_xid(os_wid):
            _x11_set_ulong_prop(lib, dpy_ptr, xid, a_leader, _X11_XA_WINDOW, leader)
            tagged = True
    if tagged:
        lib.XFlush(dpy_ptr)


def _x11_prepare_window_for_map(target_os_wid: int, all_os_wids: Iterable[int]) -> None:
    ctx = _x11_display_and_root()
    if ctx is None:
        return
    lib, dpy_ptr, root = ctx
    target_xid = _x11_window_xid(target_os_wid)
    if not target_xid:
        return
    leader = _x11_get_leader_window(lib, dpy_ptr, root)
    if leader:
        a_leader = int(lib.XInternAtom(dpy_ptr, b"WM_CLIENT_LEADER", 0))
        for os_wid in set(all_os_wids) | {target_os_wid}:
            if xid := _x11_window_xid(os_wid):
                _x11_set_ulong_prop(lib, dpy_ptr, xid, a_leader, _X11_XA_WINDOW, leader)
    # Clear any stale startup notification ID on the pre-created hidden Hub and
    # stamp a fresh X server timestamp so KWin/Mutter grant initial focus on map.
    a_startup_id = int(lib.XInternAtom(dpy_ptr, b"_NET_STARTUP_ID", 0))
    lib.XDeleteProperty(dpy_ptr, target_xid, a_startup_id)
    if ts := _x11_server_time(lib, dpy_ptr, leader):
        a_user_time = int(lib.XInternAtom(dpy_ptr, b"_NET_WM_USER_TIME", 0))
        _x11_set_ulong_prop(lib, dpy_ptr, target_xid, a_user_time, _X11_XA_CARDINAL, ts)
    lib.XFlush(dpy_ptr)


def _x11_send_client_message(
    lib: ctypes.CDLL,
    dpy: int,
    root: int,
    target_win: int,
    msg_type: int,
    data: tuple[int, int, int, int, int],
) -> None:
    ev = _XEvent()
    ev.xclient.type = _X11_CLIENT_MESSAGE
    ev.xclient.send_event = 1
    ev.xclient.display = dpy
    ev.xclient.window = target_win
    ev.xclient.message_type = msg_type
    ev.xclient.format = 32
    for idx, val in enumerate(data):
        ev.xclient.data[idx] = val
    lib.XSendEvent(
        dpy,
        root,
        0,
        _X11_SUBSTRUCTURE_REDIRECT_MASK | _X11_SUBSTRUCTURE_NOTIFY_MASK,
        ctypes.byref(ev),
    )


def _x11_raise_and_activate(os_wid: int) -> bool:
    ctx = _x11_display_and_root()
    if ctx is None:
        return False
    lib, dpy_ptr, root = ctx
    target_xid = _x11_window_xid(os_wid)
    if not target_xid:
        return False

    a_supported = int(lib.XInternAtom(dpy_ptr, b"_NET_SUPPORTED", 0))
    a_active = int(lib.XInternAtom(dpy_ptr, b"_NET_ACTIVE_WINDOW", 0))
    supported = set(
        _x11_get_ulong_prop(lib, dpy_ptr, root, a_supported, _X11_XA_ATOM, 256)
    )
    if a_active not in supported:
        # Non-EWMH X11: raise to top of stack and let Kitty's focus_os_window
        # call XSetInputFocus safely after checking window visibility.
        lib.XRaiseWindow(dpy_ptr, target_xid)
        lib.XFlush(dpy_ptr)
        return False

    a_wm_desk = int(lib.XInternAtom(dpy_ptr, b"_NET_WM_DESKTOP", 0))
    a_cur_desk = int(lib.XInternAtom(dpy_ptr, b"_NET_CURRENT_DESKTOP", 0))
    if a_wm_desk in supported and a_cur_desk in supported:
        win_desks = _x11_get_ulong_prop(
            lib, dpy_ptr, target_xid, a_wm_desk, _X11_XA_CARDINAL, 1
        )
        cur_desks = _x11_get_ulong_prop(
            lib, dpy_ptr, root, a_cur_desk, _X11_XA_CARDINAL, 1
        )
        if win_desks and cur_desks:
            # libX11 sign-extends 32-bit 0xFFFFFFFF (sticky/all desktops) on 64-bit.
            win_desk = win_desks[0] & _X11_ALL_DESKTOPS
            cur_desk = cur_desks[0] & _X11_ALL_DESKTOPS
            if win_desk != _X11_ALL_DESKTOPS and win_desk != cur_desk:
                _x11_send_client_message(
                    lib, dpy_ptr, root, root, a_cur_desk, (win_desk, 0, 0, 0, 0)
                )

    # EWMH source=2 (pager/switcher) bypasses WM focus-stealing prevention,
    # unminimizes, raises, and focuses; XRaiseWindow reinforces top-of-stack order.
    _x11_send_client_message(lib, dpy_ptr, root, target_xid, a_active, (2, 0, 0, 0, 0))
    lib.XRaiseWindow(dpy_ptr, target_xid)
    lib.XFlush(dpy_ptr)
    return True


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
    if sess_name := term_session_name(addr, terms_by_addr):
        return SessionKey(addr_machine(addr), sess_name).display
    return ""


def build_status_snapshot(
    open_sessions: set[str],
    win_by_hc_id: dict[str, dict[str, Any]],
    hc_listing: dict[str, Any] | None,
    *,
    is_seen: Callable[[dict[str, Any]], bool] | None = None,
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
        why = str(m.get("why") or "")
        detail = "" if state == "connected" else (f"{state} — {why}" if why else state)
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
        self._shutting_down = False

        self._pending_tags: dict[int, tuple[SessionKey, str, bool, str, str]] = {}
        self._pending_flush_timer: int | None = None
        self._detaching_tms: weakref.WeakSet[Any] = weakref.WeakSet()
        self._window_cwds: dict[int, str] = {}
        self._last_session_os_wid: int | None = None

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

        self._hub_visible = False
        self._hub_visibility_gen = 0
        self._hub_sized_os_wid: int | None = None
        self._hub_rows: int | None = None
        self._hub_panel_resize_pending = False
        self._hub_panel_resized_at = 0.0
        self._hub_deferred_hide_timer: int | None = None
        self._pending_hide_fallback_timer: int | None = None
        self._hub_focus_retry_timer: int | None = None
        self._hub_debounce_timer: int | None = None
        self._gil_pump_timer: int | None = None
        self._gil_pump_delay = float("inf")
        self._gil_burst_until = 0.0
        self._last_hub_push_at = 0.0
        self._hub_server_sock: socket.socket | None = None
        self._hub_stop_r: socket.socket | None = None
        self._hub_stop_w: socket.socket | None = None
        self._hub_accept_thread: threading.Thread | None = None
        self._hub_clients_lock = threading.Lock()
        self._hub_clients: list[socket.socket] = []
        self._hub_last_frame: bytes | None = None
        self._hub_last_snapshot: StatusSnapshot | None = None
        self._hub_immediate_push = False
        self._hub_push_lock = threading.Lock()
        self._hub_push_in_flight = False
        self._hub_push_pending = False
        self._hub_push_shown = False
        self._hub_push_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="herdr-hub"
        )

    def _listen_on(self) -> str:
        return str(self.boss.listening_on or os.environ.get("KITTY_LISTEN_ON", ""))

    def _wake_main_loop(self) -> None:
        listen_on = self._listen_on()
        if not listen_on:
            return
        try:
            kitty_remote_action(listen_on, "kitten launch_wrapper.py engine-tick")
        except RECOVERABLE_ERRORS as exc:
            log_kitty_error(f"herdr wake failed: {exc}")

    def _needs_fast_gil_pump(self) -> bool:
        if self._shutting_down:
            return False
        if self.client.in_flight > 0:
            return True
        with self._hub_push_lock:
            if self._hub_push_in_flight or self._hub_push_pending:
                return True
        with self._save_lock:
            if self._save_in_flight or self._pending_saves:
                return True
        with self._hub_clients_lock:
            if not self._hub_clients:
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
        # briefly releasing it lets hc event, autosave, and Hub socket threads run.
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
        self._mark_startup_hub_window()
        if not self._started:
            self._started = True
            self._start_hub_server()
            self.subscriber.start()
            self._kick_gil_pump()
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
                self.boss.show_error(f"herdr-core (boot {mode})", str(exc))
        _x11_tag_client_leader(self.boss.os_window_map.keys())
        with self._hub_clients_lock:
            has_cached = self._hub_last_frame is not None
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
            _x11_tag_client_leader((os_wid,))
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
        return window is not None and bool(window.user_vars.get(USER_VAR_HC_HUB))

    def is_hub_tm(self, tm: Any) -> bool:
        return tm is not None and any(
            self.is_hub_window(w) for w in self._iter_tm_windows(tm)
        )

    def _find_marked_hub_tm(self) -> Any:
        return next(
            (tm for tm in self.boss.all_tab_managers if self.is_hub_tm(tm)), None
        )

    def find_hub_tm(self) -> Any:
        return self._find_marked_hub_tm() or self._mark_startup_hub_window()

    def _mark_startup_hub_window(self) -> Any:
        if (marked := self._find_marked_hub_tm()) is not None:
            return marked
        for tm in self.boss.all_tab_managers:
            if tm.wm_class != HUB_WINDOW_CLASS:
                continue
            windows = list(self._iter_tm_windows(tm))
            if not windows:
                continue
            # Do not mistake a session OS window that inherited args.cls for Hub.
            if any(
                int(w.id) in self._pending_tags
                or w.user_vars.get(USER_VAR_HC_ID)
                or w.user_vars.get(USER_VAR_HC_SESSION)
                for w in windows
            ):
                continue
            for w in windows:
                w.set_user_var(USER_VAR_HC_HUB, "1")
            return tm
        return None

    def tm_session_key(self, tm: Any) -> SessionKey | None:
        if tm is None or tm in self._detaching_tms or self.is_hub_tm(tm):
            return None
        for w in self._iter_tm_windows(tm):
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
            (w for w in self._iter_all_windows() if self.window_hc_id(w) == hc_id),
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
                if (
                    self._pending_hide_fallback_timer is not None
                    or self._hub_deferred_hide_timer is not None
                ):
                    return
                self._cancel_timer_attr("_hub_focus_retry_timer")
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
            if self._hub_panel_resize_pending:
                self._hub_panel_resize_pending = False
                self._hub_panel_resized_at = time.monotonic()
                if self._hub_deferred_hide_timer is not None and not self._hub_visible:
                    self._schedule_panel_deferred_hide(
                        int(window.os_window_id),
                        self._hub_visibility_gen,
                        _PANEL_RESIZE_SETTLE_SECONDS,
                    )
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
            active_window = tab.active_window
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
            self._cancel_timer_attr(
                "_pending_hide_fallback_timer",
                "_hub_deferred_hide_timer",
                "_hub_focus_retry_timer",
            )
            self._hub_visible = False
            self._hub_rows = None
            self._hub_sized_os_wid = None
            self._hub_panel_resize_pending = False
            self._hub_panel_resized_at = 0.0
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
                w is not window and self.window_hc_id(w)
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
            "_pending_hide_fallback_timer",
            "_hub_deferred_hide_timer",
            "_hub_focus_retry_timer",
            "_pending_flush_timer",
            "_gil_pump_timer",
        )
        self._gil_pump_delay = float("inf")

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
            win.on_bell()
            target_os_wid = int(win.os_window_id)
        else:
            target_os_wid = self._attention_os_window_id()
        self.boss.ring_bell_if_allowed(target_os_wid)
        if target_os_wid:
            with suppress(ImportError, RuntimeError):
                _fdt().request_attention(target_os_wid)

    def _find_last_session_os_window_id(self) -> int | None:
        for tm, _ in self._iter_session_tms():
            return int(tm.os_window_id)
        return None

    def _attention_os_window_id(self) -> int:
        if (os_wid := self._find_last_session_os_window_id()) is not None:
            return os_wid
        hub_tm = self.find_hub_tm()
        return int(hub_tm.os_window_id) if hub_tm is not None else 0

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
            if win is not None and int(win.os_window_id) == int(tm.os_window_id):
                return win
        if (anchor := tm.active_window) is not None:
            return anchor
        for tab in tm.tabs:
            anchor = tab.active_window or next(iter(tab), None)
            if anchor is not None:
                return anchor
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
        if self._hub_deferred_hide_timer is not None:
            return False
        hub_tm = self.find_hub_tm()
        if hub_tm is None:
            return False
        with suppress(ImportError, RuntimeError):
            return not bool(_fdt().os_window_is_invisible(int(hub_tm.os_window_id)))
        return self._hub_visible

    def _is_hub_focused(self, hub_os_wid: int) -> bool:
        if self._hub_deferred_hide_timer is not None:
            return False
        with suppress(ImportError, RuntimeError):
            fdt = _fdt()
            if fdt.os_window_is_invisible(hub_os_wid):
                return False
            return int(fdt.current_focused_os_window_id()) == hub_os_wid
        return self._hub_visible

    def _schedule_panel_deferred_hide(
        self, hub_os_wid: int, hide_gen: int, delay: float
    ) -> None:
        self._cancel_timer(self._hub_deferred_hide_timer)

        def _finish_hide(_tid: int | None = None) -> None:
            self._hub_deferred_hide_timer = None
            self._hub_panel_resize_pending = False
            if self._hub_visibility_gen != hide_gen or self._hub_visible:
                return
            with suppress(ImportError, RuntimeError):
                _fdt().toggle_os_window_visibility(hub_os_wid, False)

        self._hub_deferred_hide_timer = self._schedule_timer(delay, _finish_hide)

    def _hide_hub_window(self, hub_os_wid: int) -> None:
        self._hub_visibility_gen += 1
        hide_gen = self._hub_visibility_gen
        self._cancel_timer_attr(
            "_pending_hide_fallback_timer",
            "_hub_deferred_hide_timer",
            "_hub_focus_retry_timer",
        )
        self._hub_visible = False
        self._hub_rows = 0
        # Kitty's Wayland layer_surface_handle_configure queues a post-swap
        # layer_set_properties commit after set_layer_shell_config and acks
        # configures even after unmap; wait briefly if a panel resize just ran
        # so wlroots does not abort with "wrong configure serial".
        if self._hub_panel_resize_pending:
            self._schedule_panel_deferred_hide(
                hub_os_wid, hide_gen, _PANEL_RESIZE_TIMEOUT_SECONDS
            )
            return
        if (
            rem := _PANEL_RESIZE_SETTLE_SECONDS
            - (time.monotonic() - self._hub_panel_resized_at)
        ) > 0:
            self._schedule_panel_deferred_hide(hub_os_wid, hide_gen, rem)
            return
        with suppress(ImportError, RuntimeError):
            _fdt().toggle_os_window_visibility(hub_os_wid, False)

    @staticmethod
    def _estimate_snapshot_rows(snap: StatusSnapshot | None) -> int:
        if snap is None:
            return HUB_MIN_ROWS
        chrome = 4 if snap.error else 2
        act_entries = [e for e in snap.entries if e.section in ACTIVITY_SECTIONS]
        groups = 0
        last_group = ""
        for entry in act_entries:
            if entry.group and entry.group != last_group:
                last_group = entry.group
                groups += 1
        items = len(act_entries) + groups
        return clamp_hub_rows(chrome + max(1, items))

    def _resize_hub(
        self,
        hub_os_wid: int,
        rows: int,
        *,
        set_width: bool = False,
        allow_invisible: bool = False,
    ) -> bool:
        clamped = clamp_hub_rows(rows)
        with suppress(ImportError, AttributeError, RuntimeError, TypeError, ValueError):
            fdt = _fdt()
            metrics = fdt.get_os_window_size(hub_os_wid)
            if not metrics:
                return False
            if metrics.get("is_layer_shell"):
                if not set_width and self._hub_rows == clamped:
                    return True
                if not allow_invisible and (
                    not self._hub_visible or fdt.os_window_is_invisible(hub_os_wid)
                ):
                    return False
                lsc = fdt.layer_shell_config_for_os_window(hub_os_wid)
                if lsc is None:
                    return False
                if not (
                    lsc.get("y_size_in_cells") == clamped
                    and (
                        not set_width or lsc.get("x_size_in_cells") == HUB_PANEL_COLUMNS
                    )
                ):
                    panel_mod = importlib.import_module("kittens.panel.main")
                    opts = (
                        [f"columns={HUB_PANEL_COLUMNS}", f"lines={clamped}"]
                        if set_width
                        else [f"lines={clamped}"]
                    )
                    fdt.set_layer_shell_config(
                        hub_os_wid,
                        panel_mod.incrementally_update_layer_shell_config(lsc, opts),
                    )
                    if _is_wayland():
                        self._hub_panel_resize_pending = True
                        self._hub_panel_resized_at = time.monotonic()
            else:
                if allow_invisible:
                    return False
                cell_h = int(metrics.get("cell_height") or 0)
                cur_rows = (
                    int(metrics.get("height") or 0) // cell_h if cell_h > 0 else 0
                )
                if not set_width and (
                    cur_rows == clamped if cur_rows > 0 else self._hub_rows == clamped
                ):
                    return True
                self.boss.resize_os_window(
                    hub_os_wid,
                    HUB_PANEL_COLUMNS if set_width else 0,
                    clamped,
                    "cells",
                    False,
                    metrics,
                )
            self._hub_rows = clamped
            if set_width:
                self._hub_sized_os_wid = hub_os_wid
            return True
        return False

    def _focus_os_window(self, os_wid: int) -> None:
        if not _x11_raise_and_activate(os_wid):
            self.boss.focus_os_window(os_wid)

    def _schedule_x11_hub_focus_verify(self, hub_os_wid: int, show_gen: int) -> None:
        if _is_wayland():
            return
        self._cancel_timer_attr("_hub_focus_retry_timer")

        def _verify(_tid: int | None = None) -> None:
            self._hub_focus_retry_timer = None
            if (
                self._shutting_down
                or self._hub_visibility_gen != show_gen
                or not self._hub_visible
                or self._is_hub_focused(hub_os_wid)
            ):
                return
            self._focus_os_window(hub_os_wid)

        self._hub_focus_retry_timer = self._schedule_timer(
            _X11_HUB_FOCUS_VERIFY_SECONDS, _verify
        )

    def _show_hub_window(self, hub_os_wid: int) -> None:
        was_visible = self.is_hub_visible()
        was_focused = self._is_hub_focused(hub_os_wid) if was_visible else False
        self._hub_visibility_gen += 1
        show_gen = self._hub_visibility_gen
        self._cancel_timer_attr(
            "_pending_hide_fallback_timer",
            "_hub_deferred_hide_timer",
            "_hub_focus_retry_timer",
        )
        self._hub_visible = True
        need_initial_size = self._hub_sized_os_wid != hub_os_wid
        est_rows = HUB_MIN_ROWS
        if need_initial_size or (not was_visible and not _is_wayland()):
            with self._hub_clients_lock:
                est_rows = self._estimate_snapshot_rows(self._hub_last_snapshot)
        pre_sized = False
        if not _is_wayland() and not was_visible:
            # Configure X11 layer-shell size before XMapWindow so update_wm_hints
            # does not rewrite _NET_WM_STATE after the WM starts managing the window.
            pre_sized = self._resize_hub(
                hub_os_wid,
                est_rows,
                set_width=need_initial_size,
                allow_invisible=True,
            )
            _x11_prepare_window_for_map(hub_os_wid, self.boss.os_window_map.keys())
        with suppress(ImportError, RuntimeError):
            _fdt().toggle_os_window_visibility(
                hub_os_wid, visible=True, move_to_active_screen=True
            )
        if need_initial_size and not pre_sized:
            self._resize_hub(hub_os_wid, est_rows, set_width=True)
        self._focus_os_window(hub_os_wid)
        if not _is_wayland():
            self._schedule_x11_hub_focus_verify(hub_os_wid, show_gen)
        needs_shown = not was_visible or not was_focused
        sent_cached = self._broadcast_cached_shown() if needs_shown else False
        self.push_hub_snapshot(shown=needs_shown and not sent_cached)
        self._kick_gil_pump()

    def _focus_and_hide_hub(self, target_os_wid: int) -> None:
        hub_tm = self.find_hub_tm()
        hub_os_wid = int(hub_tm.os_window_id) if hub_tm is not None else 0
        try:
            fdt = _fdt()
        except ImportError:
            fdt = None
        if fdt is not None and _is_wayland():
            if int(fdt.current_focused_os_window_id()) == target_os_wid:
                if hub_os_wid:
                    self._hide_hub_window(hub_os_wid)
                return
            # Mark Hub as hiding immediately so no late resize_hub touches the panel
            # while waiting for xdg_activation_token_v1.done.
            self._hub_visible = False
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
            self.boss.focus_os_window(target_os_wid)
            if hub_os_wid:
                self._hide_hub_window(hub_os_wid)
            return
        # On X11, hide Hub before raising/activating target so Hub's UnmapNotify
        # cannot cause the WM to revert focus back to the previous session window.
        if hub_os_wid:
            self._hide_hub_window(hub_os_wid)
        self._focus_os_window(target_os_wid)

    def _create_hub_window(self) -> Any:
        launch_mod = importlib.import_module("kitty.launch")
        kitty_exe = importlib.import_module("kitty.constants").kitty_exe()
        use_panel = False
        with suppress(ImportError, RuntimeError):
            use_panel = bool(_fdt().is_layer_shell_supported())
        with self._hub_clients_lock:
            init_rows = self._estimate_snapshot_rows(self._hub_last_snapshot)
        base_args = [
            f"--os-window-class={HUB_WINDOW_CLASS}",
            f"--os-window-name={HUB_WINDOW_CLASS}",
            f"--var={USER_VAR_HC_HUB}=1",
            f"--cwd={HOME}",
        ]
        status_path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "status.py"
        )
        cmd = [kitty_exe, "+kitten", status_path]
        win = None
        if use_panel:
            panel_args = [
                "--type=os-panel",
                "--os-panel=edge=center-sized",
                "--os-panel=layer=top",
                "--os-panel=focus-policy=on-demand",
                f"--os-panel=columns={HUB_PANEL_COLUMNS}",
                f"--os-panel=lines={init_rows}",
                *base_args,
            ]
            opts, _ = launch_mod.parse_launch_args(panel_args)
            try:
                win = launch_mod.launch(self.boss, opts, cmd)
            except (OSError, RuntimeError):
                win = None
            if win is None:
                use_panel = False
        if win is None:
            opts, _ = launch_mod.parse_launch_args(["--type=os-window", *base_args])
            win = launch_mod.launch(self.boss, opts, cmd)
        if win is not None:
            self._hub_visibility_gen += 1
            show_gen = self._hub_visibility_gen
            self._cancel_timer_attr(
                "_pending_hide_fallback_timer",
                "_hub_deferred_hide_timer",
                "_hub_focus_retry_timer",
            )
            self._hub_visible = True
            os_wid = int(win.os_window_id)
            if not _is_wayland():
                _x11_tag_client_leader(self.boss.os_window_map.keys())
            if use_panel:
                self._hub_rows = init_rows
                self._hub_sized_os_wid = os_wid
            else:
                self._resize_hub(os_wid, init_rows, set_width=True)
            self._focus_os_window(os_wid)
            if not _is_wayland():
                self._schedule_x11_hub_focus_verify(os_wid, show_gen)
            self.push_hub_snapshot(shown=True)
        return win

    def focus_last_session_or_hide_hub(self) -> bool:
        if (os_wid := self._find_last_session_os_window_id()) is not None:
            self._focus_and_hide_hub(os_wid)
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
            active_tm = self.boss.active_tab_manager
            if active_tm is not None and self.tm_session_key(active_tm) is not None:
                self.note_last_session_os_window(int(active_tm.os_window_id))
            self._show_hub_window(hub_os_wid)
            return
        self._create_hub_window()

    def _pick_recent_detached_session(self) -> SessionKey | None:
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

        return max(
            candidates,
            key=lambda key: (
                int(
                    (snaps_by_machine.get(key.machine, {}).get(key.name) or {}).get(
                        "updated_ms"
                    )
                    or 0
                ),
                candidates[key],
                key.display,
            ),
        )

    def boot(self, mode: str = "session") -> None:
        if mode == "hub":
            self.toggle_hub(toggle=True)
            return
        if mode == "new":
            self.open_session(self.pick_new_session_key(None), hide_hub=True)
            return
        if mode != "session":
            raise ValueError(f"Unsupported boot mode: {mode!r}")

        if (os_wid := self._find_last_session_os_window_id()) is not None:
            self.note_last_session_os_window(os_wid)
            self._focus_and_hide_hub(os_wid)
            return

        if (recent := self._pick_recent_detached_session()) is not None:
            self.open_session(recent, hide_hub=True)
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
        _x11_tag_client_leader((os_window_id,))
        if (tm := self.boss.os_window_map.get(os_window_id)) is not None:
            for win in self._iter_tm_windows(tm):
                if hc_id := self.window_hc_id(win):
                    default_title, initial_title = pane_titles.get(
                        hc_id, (key.display, key.display)
                    )
                    self._apply_window_default_title(
                        win, default_title, initial_title=initial_title
                    )
        self.note_last_session_os_window(os_window_id)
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

    def rename_tab(self, window_id: int, title: str) -> None:
        cleaned = title.strip()
        if not cleaned:
            raise ValueError("Tab title cannot be empty.")
        win = self.boss.window_id_map.get(window_id)
        tab = win.tabref() if win is not None else None
        if win is None or tab is None:
            raise ValueError("Pane is not open in a Kitty tab.")
        tab.set_title(cleaned)
        if (tm := self._window_tm(win)) is not None:
            self.schedule_autosave(tm, reset=True)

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

    def handle_hub_action(self, payload: dict[str, Any]) -> None:
        action = payload.get("action")
        if action == "back":
            self.focus_last_session_or_hide_hub()
            return
        if action == "quit_daemon":
            self.boss.quit()
            return
        if action == "refresh":
            self.push_hub_snapshot()
            return
        if action == "resize_hub" and payload.get("rows") is not None:
            if (hub_tm := self.find_hub_tm()) is not None:
                self._resize_hub(int(hub_tm.os_window_id), int(payload["rows"]))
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
        if action == "run_task" and payload.get("line"):
            raw_sess = str(payload.get("session") or "")
            raw_wid = payload.get("window_id")
            self.run_task_in_session(
                str(payload["line"]),
                key=parse_session_spec(raw_sess) if raw_sess else None,
                machine=str(payload.get("machine") or "") or None,
                window_id=int(raw_wid) if raw_wid is not None else None,
                cwd=str(payload.get("cwd") or "") or None,
                location=str(payload.get("location") or "tab"),
                hide_hub=True,
            )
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
            self.detach_session(parse_session_spec(str(payload["session"])))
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
            self.rename_session(
                parse_session_spec(str(payload["session"])),
                str(payload["new_name"]),
            )
        elif (
            action == "rename_tab"
            and payload.get("window_id") is not None
            and payload.get("title")
        ):
            self.rename_tab(int(payload["window_id"]), str(payload["title"]))
        elif action == "rm" and payload.get("session"):
            self.delete_session(parse_session_spec(str(payload["session"])))
        elif action == "machine_add" and payload.get("spec"):
            self.client.machine_add(**parse_machine_add_spec(str(payload["spec"])))
        elif action == "machine_connect" and payload.get("machine"):
            self.client.machine_connect(str(payload["machine"]))
        elif action == "machine_rm" and payload.get("machine"):
            self.client.machine_rm(str(payload["machine"]))
        else:
            raise ValueError(f"Unsupported hub-action: {action!r}")
        self.push_hub_snapshot()

    def _collect_kitty_windows(self) -> tuple[set[str], dict[str, dict[str, Any]]]:
        open_sessions: set[str] = set()
        win_by_hc_id: dict[str, dict[str, Any]] = {}
        for tm in self.boss.all_tab_managers:
            if tm in self._detaching_tms or self.is_hub_tm(tm):
                continue
            os_sess = ""
            for tab in tm.tabs:
                tab_title = str(tab.name or "")
                for win in tab:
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
        return open_sessions, win_by_hc_id

    def _build_snapshot_from_listing(
        self,
        open_sessions: set[str],
        win_by_hc_id: dict[str, dict[str, Any]],
        hc_listing: dict[str, Any] | None,
        *,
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

    def _accept_pending_hub_clients(
        self, *, send_cached: bool = True, notify: bool = False
    ) -> int:
        server = self._hub_server_sock
        if server is None or self._shutting_down:
            return 0
        accepted = 0
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                break
            conn.settimeout(_HUB_CLIENT_SEND_TIMEOUT_SECONDS)
            # Send cached frame under the same lock as _broadcast_frame so
            # concurrent stream writes cannot interleave mid-JSON line.
            with self._hub_clients_lock:
                cached = self._hub_last_frame
                if (
                    send_cached
                    and cached is not None
                    and not self._send_to_client(conn, cached)
                ):
                    continue
                self._hub_clients.append(conn)
            accepted += 1
            if notify:
                with self._hub_push_lock:
                    self._hub_immediate_push = True
                self.subscriber.wake()
        return accepted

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
                    self._accept_pending_hub_clients(send_cached=True, notify=True)

    def _consume_hub_immediate_push(self) -> bool:
        with self._hub_push_lock:
            val = self._hub_immediate_push
            self._hub_immediate_push = False
        return val

    def _send_to_client(self, conn: socket.socket, frame: bytes) -> bool:
        try:
            conn.sendall(frame)
        except OSError:
            with suppress(OSError):
                conn.close()
            return False
        return True

    def _send_frame_locked(self, frame: bytes) -> None:
        self._hub_last_frame = frame
        dead: list[socket.socket] = []
        for conn in self._hub_clients:
            if not self._send_to_client(conn, frame):
                dead.append(conn)
        for conn in dead:
            self._hub_clients.remove(conn)

    def _broadcast_frame(
        self,
        frame: bytes,
        *,
        snapshot: StatusSnapshot | None = None,
    ) -> None:
        self._accept_pending_hub_clients(send_cached=False)
        with self._hub_clients_lock:
            if snapshot is not None:
                self._hub_last_snapshot = snapshot
            self._send_frame_locked(frame)

    def _broadcast_cached_shown(self) -> bool:
        self._accept_pending_hub_clients(send_cached=False)
        with self._hub_clients_lock:
            snap = self._hub_last_snapshot
            if snap is None:
                return False
            self._send_frame_locked(encode_hub_message(snap, shown=True))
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
                self._kick_gil_pump()
                return
            self._hub_push_in_flight = True
            use_shown = self._hub_push_shown
            self._hub_push_shown = False

        self._hub_push_executor.submit(
            self._hub_push_worker, open_sessions, win_by_hc_id, use_shown
        )
        self._kick_gil_pump()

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
