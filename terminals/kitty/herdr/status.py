from __future__ import annotations

import base64
import importlib
import importlib.util
import json
import os
import signal
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from typing import TYPE_CHECKING, Any, NamedTuple


def _register_herdr_package() -> None:
    if "herdr" in sys.modules:
        return
    herdr_dir = os.path.dirname(
        os.path.abspath(_register_herdr_package.__code__.co_filename)
    )
    spec = importlib.util.spec_from_file_location(
        "herdr",
        os.path.join(herdr_dir, "__init__.py"),
        submodule_search_locations=[herdr_dir],
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load herdr package from {herdr_dir}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["herdr"] = module
    spec.loader.exec_module(module)


_register_herdr_package()

from herdr.common import (
    LABEL_KITTY_SESSION,
    RECOVERABLE_ERRORS,
    USER_VAR_HC_HUB,
    USER_VAR_HC_ID,
    USER_VAR_HC_SESSION,
    SessionKey,
    addr_machine,
    hc_term_osc_records,
    parse_session_spec,
    random_session_name,
)
from herdr.rpc import HerdrClient

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

_HOME = os.path.expanduser("~")
_REFRESH_SECONDS = 1.0
_OSC_URGENCY = {"blocked": 4, "error": 3, "done": 2, "working": 1, "idle": 0}
_TASK_ORDER = {"running": 0, "failed": 1, "finished": 2}
_MACHINE_ORDER = {"needs_login": 0, "unreachable": 1, "connecting": 2, "connected": 3}
_OSC_STYLE: dict[str, tuple[str, str, bool]] = {
    "blocked": ("\uf071", "yellow", True),
    "error": ("\uea87", "red", True),
    "done": ("\uf00c", "green", True),
    "working": ("\uf110", "cyan", False),
    "seen": ("\uea70", "gray", False),
    "idle": ("·", "gray", False),
}
_TASK_STYLE: dict[str, tuple[str, str, bool]] = {
    "failed": ("\uea87", "red", True),
    "running": ("\uf110", "cyan", False),
    "finished": ("\uf00c", "green", False),
}
_MACHINE_COLOR: dict[str, tuple[str, bool]] = {
    "connected": ("green", False),
    "connecting": ("cyan", False),
    "needs_login": ("yellow", True),
    "unreachable": ("red", True),
}
_GROUP_COLORS: dict[str, str] = {
    "NEEDS ATTENTION": "yellow",
    "WORKING": "cyan",
    "DONE": "green",
    "SESSIONS": "blue",
}
_ICON_LOCAL, _ICON_REMOTE = "\U000f0322", "\U000f048b"
_ICON_TERM = "\ue795"
_ICON_EXPANDED, _ICON_COLLAPSED = "\uf47c", "\uf460"

_fdt = importlib.import_module("kitty.fast_data_types")
_kitty_constants = importlib.import_module("kitty.constants")
_tui_handler = importlib.import_module("kittens.tui.handler")
_tui_loop = importlib.import_module("kittens.tui.loop")
_tui_ops = importlib.import_module("kittens.tui.operations")
_styled = _tui_ops.styled
_pending_update = _tui_ops.pending_update
_BaseHandler: Any = _tui_handler.Handler


class StatusEntry(NamedTuple):
    key: str
    section: str  # "osc" | "task" | "machine" | "session" | "pane"
    state: str
    group: str = ""  # "NEEDS ATTENTION" | "WORKING" | "DONE" | "SESSIONS"
    kind: str | None = None
    progress: int | None = None
    app: str = ""
    record_id: str = ""
    title: str = ""
    msg: str = ""
    session: str = ""
    tab_title: str = ""
    cwd: str = ""
    window_id: int | None = None
    hc_id: str = ""
    exit_code: int | None = None
    seen: bool = False
    status_counts: tuple[tuple[str, int], ...] = ()
    live_count: int = 0

    @property
    def is_open(self) -> bool:
        return self.window_id is not None


class StatusSnapshot(NamedTuple):
    entries: list[StatusEntry]
    session_panes: dict[str, list[StatusEntry]]
    error: str = ""


class _VisibleRow(NamedTuple):
    entry: StatusEntry
    parent_key: str = ""
    expanded: bool = False
    child_count: int = 0
    parent_cwd: str = ""


def _wcswidth(text: str) -> int:
    return int(_fdt.wcswidth(text))


def _osc_summary_states(recs: list[dict[str, Any]]) -> list[str]:
    return [
        st
        for r in recs
        if (st := "seen" if r.get("seen") else str(r.get("state") or "idle"))
        in _OSC_STYLE
    ]


def _truncate(text: str, max_cols: int) -> str:
    if max_cols <= 0:
        return ""
    clean = text.replace("\r", " ").replace("\n", " ")
    if _wcswidth(clean) <= max_cols:
        return clean
    if max_cols == 1:
        return "…"
    return clean[: int(_fdt.truncate_point_for_length(clean, max_cols - 1))] + "…"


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


def build_status_snapshot(
    kitty_ls: list[dict[str, Any]],
    hc_listing: dict[str, Any] | None,
    *,
    error: str = "",
) -> StatusSnapshot:
    hc_terms = (hc_listing or {}).get("terminals") or []

    open_sessions: set[str] = set()
    win_by_hc_id: dict[str, dict[str, Any]] = {}
    session_osc: dict[str, list[str]] = {}
    inbox_groups: list[
        tuple[int, int, tuple[int, str, str], int, str, list[StatusEntry]]
    ] = []

    for os_win in kitty_ls:
        os_sess = ""
        for tab in os_win.get("tabs") or []:
            tab_title = str(tab.get("title") or "")
            for win in tab.get("windows") or []:
                uv = win.get("user_vars") or {}
                if win.get("is_self") or uv.get(USER_VAR_HC_HUB):
                    continue
                hc_id = str(uv.get(USER_VAR_HC_ID) or "")
                hc_sess = str(uv.get(USER_VAR_HC_SESSION) or "")
                os_sess = os_sess or hc_sess
                if hc_id:
                    win_by_hc_id[hc_id] = {
                        "window_id": int(win["id"]),
                        "tab_title": tab_title,
                        "window_title": str(win.get("title") or ""),
                        "session": hc_sess,
                    }
        if os_sess:
            open_sessions.add(os_sess)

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
        sess_label = str((term.get("labels") or {}).get(LABEL_KITTY_SESSION) or "")
        session = (
            str(open_info["session"])
            if open_info and open_info["session"]
            else (
                SessionKey(addr_machine(addr), sess_label).display if sess_label else ""
            )
        )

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
        if t_state == "live" and (hc_recs := hc_term_osc_records(term)):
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


def _build_visible_rows(
    snapshot: StatusSnapshot,
    collapsed_machines: set[str],
    expanded_sessions: set[str],
) -> list[_VisibleRow]:
    rows: list[_VisibleRow] = []
    entries = snapshot.entries
    i = 0
    while i < len(entries):
        entry = entries[i]
        if entry.section != "machine":
            rows.append(_VisibleRow(entry=entry))
            i += 1
            continue
        j = i + 1
        while j < len(entries) and entries[j].section == "session":
            j += 1
        sess_rows = entries[i + 1 : j]
        m_expanded = entry.title not in collapsed_machines
        rows.append(
            _VisibleRow(
                entry=entry,
                expanded=m_expanded,
                child_count=len(sess_rows),
            )
        )
        if m_expanded:
            for s_entry in sess_rows:
                panes = snapshot.session_panes.get(s_entry.session) or []
                s_expanded = s_entry.session in expanded_sessions and bool(panes)
                rows.append(
                    _VisibleRow(
                        entry=s_entry,
                        parent_key=entry.key,
                        expanded=s_expanded,
                        child_count=len(panes),
                    )
                )
                if s_expanded:
                    for p_entry in panes:
                        rows.append(
                            _VisibleRow(
                                entry=p_entry,
                                parent_key=s_entry.key,
                                parent_cwd=s_entry.cwd,
                            )
                        )
        i = j
    return rows


def _remote_control(
    cmd: Sequence[str], *, timeout: float = 4.0
) -> subprocess.CompletedProcess[str]:
    listen_on = os.environ.get("KITTY_LISTEN_ON", "")
    if not listen_on:
        raise RuntimeError(
            "KITTY_LISTEN_ON is not set (enable listen_on in kitty.conf)"
        )
    return subprocess.run(
        [_kitty_constants.kitten_exe(), "@", "--to", listen_on, *cmd],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _dispatch_hub_action(payload: dict[str, Any]) -> str | None:
    encoded = (
        base64.urlsafe_b64encode(
            json.dumps(payload, separators=(",", ":")).encode("utf-8")
        )
        .decode("ascii")
        .rstrip("=")
    )
    try:
        proc = _remote_control(
            ["action", "kitten", "launch_wrapper.py", "hub-action", encoded],
            timeout=10.0,
        )
    except RECOVERABLE_ERRORS as exc:
        return str(exc)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        return detail or f"exit status {proc.returncode}"
    return None


def _fetch_snapshot() -> StatusSnapshot:
    def _fetch_kitty() -> tuple[list[dict[str, Any]], str]:
        try:
            proc = _remote_control(["ls"], timeout=4.0)
            if proc.returncode == 0 and proc.stdout:
                return json.loads(proc.stdout), ""
            return [], f"kitty ls: {(proc.stderr or '').strip() or proc.returncode}"
        except RECOVERABLE_ERRORS as exc:
            return [], f"kitty ls: {exc}"

    def _fetch_hc() -> tuple[dict[str, Any] | None, str]:
        try:
            return HerdrClient().terminal_list(include_finished=True), ""
        except RECOVERABLE_ERRORS as exc:
            return None, f"hc: {exc}"

    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_kitty = pool.submit(_fetch_kitty)
        fut_hc = pool.submit(_fetch_hc)
        kitty_ls, err_k = fut_kitty.result()
        hc_listing, err_h = fut_hc.result()

    errors = [e for e in (err_k, err_h) if e]
    return build_status_snapshot(kitty_ls, hc_listing, error="; ".join(errors))


def _action_for_entry(entry: StatusEntry) -> dict[str, Any] | None:
    if entry.window_id is not None:
        return {"action": "focus", "window_id": entry.window_id}
    if entry.section in ("task", "osc", "pane") and entry.hc_id and entry.session:
        is_task = entry.section == "task" or (
            entry.section == "pane" and entry.kind == "task"
        )
        return {
            "action": "attach",
            "hc_id": entry.hc_id,
            "session": entry.session,
            "is_task": is_task,
            "cwd": entry.cwd,
            "title": entry.title[:40] if is_task else "",
        }
    return {"action": "open", "session": entry.session} if entry.session else None


def _session_pill(session: str, *, is_open: bool) -> tuple[str, str, bool] | None:
    if not session:
        return None
    icon = _ICON_REMOTE if ":" in session else _ICON_LOCAL
    return (f"  {icon} {session}", "cyan" if is_open else "gray", False)


def _render_segments(
    segments: list[tuple[str, str, bool]], cols: int, *, selected: bool
) -> str:
    width = max(1, cols)
    cleaned = [
        (t.replace("\r", " ").replace("\n", " "), fg, b) for t, fg, b in segments
    ]
    plain = "".join(t for t, _, _ in cleaned)
    if selected:
        clipped = _truncate(plain, width)
        padded = clipped + " " * max(0, width - _wcswidth(clipped))
        return _styled(padded, reverse=True, bold=True)
    need_ellipsis = _wcswidth(plain) > width
    rem = max(0, width - int(need_ellipsis))
    out: list[str] = []
    for text, fg, bold in cleaned:
        if rem <= 0:
            break
        w = _wcswidth(text)
        chunk = (
            text if w <= rem else text[: int(_fdt.truncate_point_for_length(text, rem))]
        )
        rem = rem - w if w <= rem else 0
        if chunk:
            out.append(
                _styled(chunk, fg=fg or None, bold=bold) if (fg or bold) else chunk
            )
    if need_ellipsis:
        out.append("…")
    return "".join(out)


def _render_entry_row(row: _VisibleRow, cols: int, *, selected: bool) -> str:
    entry = row.entry

    if entry.section == "machine":
        chevron = (
            (_ICON_EXPANDED if row.expanded else _ICON_COLLAPSED) + " "
            if row.child_count
            else "  "
        )
        if entry.title == "local":
            icon, color, bold = _ICON_LOCAL, "green", False
        else:
            color, bold = _MACHINE_COLOR.get(entry.state, ("gray", False))
            icon = _ICON_REMOTE
        segs: list[tuple[str, str, bool]] = [
            (" " + chevron, "gray", False),
            (f"{icon} {entry.title}", color, bold),
        ]
        if not row.expanded and row.child_count:
            segs.append((f"  ({row.child_count})", "gray", False))
        if entry.msg:
            segs.append(("  " + entry.msg, "gray", False))
        return _render_segments(segs, cols, selected=selected)

    if entry.section == "session":
        chevron = (
            (_ICON_EXPANDED if row.expanded else _ICON_COLLAPSED) + " "
            if row.child_count
            else "  "
        )
        is_open = entry.state == "open"
        sym, color = ("●", "green") if is_open else ("○", "gray")
        segs = [
            (" │ " + chevron, "gray", False),
            (f"{sym} ", color, False),
            (entry.session.rsplit(":", 1)[-1], "" if is_open else "gray", is_open),
        ]
        if entry.status_counts:
            segs.append(("  ", "", False))
            for i, (st, cnt) in enumerate(entry.status_counts):
                s_sym, s_fg, s_bold = _OSC_STYLE.get(st, ("·", "gray", False))
                segs.append((f"{' ' if i else ''}{s_sym}×{cnt}", s_fg, s_bold))
        if not row.expanded and row.child_count:
            segs.append((f"  ({row.child_count})", "gray", False))
        elif entry.title:
            segs.append(("  " + entry.title, "gray", False))
        if short_dir := _short_cwd(entry.cwd):
            segs.append(("  " + short_dir, "gray", False))
        return _render_segments(segs, cols, selected=selected)

    if entry.section == "pane":
        if entry.kind == "task":
            sym, color, bold = _TASK_STYLE.get(entry.state, ("\uf00c", "green", False))
        elif entry.is_open:
            sym, color, bold = _ICON_TERM, "green", False
        else:
            sym, color, bold = "○", "gray", False
        segs = [
            (" │ │   ", "gray", False),
            (f"{sym} ", color, bold),
        ]
        if entry.kind == "task":
            segs.append(("$ ", "gray", False))
        segs.append(
            (
                entry.title or entry.hc_id,
                "" if (entry.is_open or entry.kind == "task") else "gray",
                False,
            )
        )
        if entry.kind == "task" and entry.state == "failed":
            segs.append((f"  failed({entry.exit_code})", "red", True))
        short_dir = _short_cwd(entry.cwd)
        parent_short = _short_cwd(row.parent_cwd)
        if (
            short_dir
            and short_dir != parent_short
            and short_dir not in entry.title
            and entry.cwd not in entry.title
        ):
            segs.append(("  " + short_dir, "gray", False))
        return _render_segments(segs, cols, selected=selected)

    if entry.section == "osc":
        sym, color, bold = (
            _OSC_STYLE["seen"]
            if entry.seen
            else _OSC_STYLE.get(entry.state, ("·", "gray", False))
        )
        indent = (
            "  " * (entry.record_id.count("/") + 1) + "└ " if entry.record_id else ""
        )
        segs = [("  " + indent, "gray", False), (f"{sym} ", color, bold)]
        primary = entry.record_id.rsplit("/", 1)[-1] if entry.record_id else entry.app
        title = entry.title or (entry.tab_title if not entry.app else "")
        text_fg = "gray" if entry.seen else ""
        if primary:
            segs.append((primary, text_fg, not entry.seen and not entry.record_id))
        if title:
            segs.append((("  " if primary else "") + title, text_fg, False))
        if not entry.seen:
            if entry.state == "blocked" and entry.kind:
                segs.append((f"  ({entry.kind})", "yellow", True))
            elif entry.state in ("working", "blocked") and entry.progress is not None:
                segs.append((f"  {entry.progress}%", color, False))
        if entry.msg:
            segs.append((f"  — {entry.msg}", text_fg, False))
        if not entry.record_id:
            if pill := _session_pill(entry.session, is_open=entry.is_open):
                segs.append(pill)
            if short_dir := _short_cwd(entry.cwd):
                segs.append(("  " + short_dir, "gray", False))
        return _render_segments(segs, cols, selected=selected)

    # Top-level task row inside NEEDS ATTENTION / WORKING / DONE
    sym, color, bold = _TASK_STYLE.get(entry.state, ("\uf00c", "green", False))
    segs = [
        ("  ", "", False),
        (f"{sym} ", color, bold),
        ("$ ", "gray", False),
        (entry.title or entry.hc_id, "", False),
    ]
    if entry.state == "failed":
        segs.append((f"  failed({entry.exit_code})", "red", True))
    if pill := _session_pill(entry.session, is_open=entry.is_open):
        segs.append(pill)
    if short_dir := _short_cwd(entry.cwd):
        segs.append(("  " + short_dir, "gray", False))
    return _render_segments(segs, cols, selected=selected)


_HELP_ROWS: tuple[tuple[str, str], ...] = (
    ("NAVIGATION", ""),
    ("j / k  ↑ / ↓", "Move cursor"),
    ("g / G", "Jump to top / bottom"),
    ("l / →", "Expand node (or enter child / open leaf)"),
    ("h / ←", "Collapse node (or jump to parent)"),
    ("Space / Tab", "Toggle fold on machine or session"),
    ("ACTIONS", ""),
    ("Enter / o", "Open session or focus / attach pane"),
    ("n / a", "New session on current machine"),
    ("r", "Rename session"),
    ("x / d", "Kill terminal / task or delete session / machine"),
    ("R", "Refresh now"),
    ("q / Esc", "Back to last session"),
    ("? / F1", "Toggle this help"),
)


def _render_top_border(*, margin: str, inner_cols: int, label: str = "herdr") -> str:
    title = _truncate(f" {label} ", max(1, inner_cols - 2))
    avail = max(0, inner_cols - _wcswidth(title))
    left_fill = avail // 2
    right_fill = avail - left_fill
    return (
        _styled(f"{margin}╭{'─' * left_fill}", dim=True)
        + _styled(title, fg="cyan", bold=True)
        + _styled(f"{'─' * right_fill}╮", dim=True)
    )


class _StatusHandler(_BaseHandler):
    def __init__(self) -> None:
        self.snapshot = StatusSnapshot(entries=[], session_panes={})
        self.collapsed_machines: set[str] = set()
        self.expanded_sessions: set[str] = set()
        self.visible_rows: list[_VisibleRow] = []
        self.selected_idx = 0
        self.scroll_offset = 0
        self.status_note = ""
        self.mode = "normal"  # "normal" | "new" | "rename" | "confirm_rm" | "help"
        self.input_text = ""
        self.input_error = ""
        self.new_machine: str | None = None
        self.pending_rm: StatusEntry | None = None
        self.pending_rename: SessionKey | None = None
        self._focused = True
        self._closing = False
        self._refresh_in_flight = False
        self._refresh_pending = False
        self._action_in_flight = False
        self._timer: Any = None

    def initialize(self) -> None:
        self.cmd.set_cursor_visible(False)
        self.cmd.set_line_wrapping(False)
        with suppress(NotImplementedError, RuntimeError, ValueError):
            self.asyncio_loop.add_signal_handler(signal.SIGUSR1, self._on_focus_in)
            self.asyncio_loop.add_signal_handler(signal.SIGUSR2, self._on_focus_out)
        threading.Thread(target=self._register_hub_pid, daemon=True).start()
        self._draw()
        self._refresh()
        self._arm_timer()

    def finalize(self) -> None:
        self._closing = True
        self._cancel_timer()
        with suppress(NotImplementedError, RuntimeError, ValueError):
            self.asyncio_loop.remove_signal_handler(signal.SIGUSR1)
            self.asyncio_loop.remove_signal_handler(signal.SIGUSR2)
        self.cmd.set_cursor_visible(True)
        self.cmd.set_line_wrapping(True)

    def _register_hub_pid(self) -> None:
        raw_wid = os.environ.get("KITTY_WINDOW_ID", "")
        if not raw_wid:
            return
        with suppress(ValueError):
            wid = int(raw_wid)
            if wid > 0:
                _dispatch_hub_action(
                    {"action": "hub_ready", "window_id": wid, "pid": os.getpid()}
                )

    def _cancel_timer(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _arm_timer(self) -> None:
        self._cancel_timer()
        if self._focused and not self._closing:
            self._timer = self.asyncio_loop.call_later(_REFRESH_SECONDS, self._on_tick)

    def _on_focus_in(self) -> None:
        self._focused = True
        if self.mode == "normal":
            self._refresh()
        self._arm_timer()

    def _on_focus_out(self) -> None:
        self._focused = False
        self._cancel_timer()

    def _on_tick(self) -> None:
        self._timer = None
        if not self._focused or self._closing:
            return
        if self.mode == "normal":
            self._refresh()
        self._arm_timer()

    def _current_row(self) -> _VisibleRow | None:
        rows = self.visible_rows
        return rows[max(0, min(self.selected_idx, len(rows) - 1))] if rows else None

    def _current_entry(self) -> StatusEntry | None:
        row = self._current_row()
        return row.entry if row is not None else None

    def _select_key(self, target_key: str) -> bool:
        for idx, r in enumerate(self.visible_rows):
            if r.entry.key == target_key:
                self.selected_idx = idx
                return True
        return False

    def _rebuild_visible(self, *, preserve_key: str | None = None) -> None:
        target_key = preserve_key
        if target_key is None:
            prev = self._current_entry()
            target_key = prev.key if prev is not None else None
        self.visible_rows = _build_visible_rows(
            self.snapshot, self.collapsed_machines, self.expanded_sessions
        )
        rows = self.visible_rows
        if target_key is not None:
            self._select_key(target_key)
        self.selected_idx = max(0, min(self.selected_idx, len(rows) - 1)) if rows else 0

    def _redraw_preserving(self, key: str) -> None:
        self._rebuild_visible(preserve_key=key)
        self._draw()

    def _apply_snapshot(self, snap: StatusSnapshot) -> None:
        self._refresh_in_flight = False
        if self._closing:
            return
        self.snapshot = snap
        self._rebuild_visible()
        self._draw()
        if self._refresh_pending:
            self._refresh_pending = False
            self._refresh()

    def _refresh(self, *, note: str | None = None) -> None:
        if note is not None:
            self.status_note = note
            self._draw()
        if self._refresh_in_flight:
            self._refresh_pending = True
            return
        self._refresh_in_flight = True
        loop = self.asyncio_loop

        def _worker() -> None:
            snap = _fetch_snapshot()
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(self._apply_snapshot, snap)

        threading.Thread(target=_worker, daemon=True).start()

    def _finish_action(self, err: str | None, *, refresh: bool, ok_note: str) -> None:
        self._action_in_flight = False
        if self._closing:
            return
        if err:
            self.status_note = err
            self._draw()
            return
        if refresh:
            self._refresh(note=ok_note)
        else:
            self.status_note = ok_note
            self._draw()

    def _run_action(
        self,
        payload: dict[str, Any],
        *,
        refresh: bool = False,
        ok_note: str = "",
        busy_note: str = "",
    ) -> None:
        if self._action_in_flight:
            return
        self._action_in_flight = True
        if busy_note:
            self.status_note = busy_note
            self._draw()
        loop = self.asyncio_loop

        def _worker() -> None:
            err = _dispatch_hub_action(payload)
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(
                    lambda: self._finish_action(err, refresh=refresh, ok_note=ok_note)
                )

        threading.Thread(target=_worker, daemon=True).start()

    def _move(self, delta: int) -> None:
        rows = self.visible_rows
        if rows:
            self.selected_idx = max(0, min(len(rows) - 1, self.selected_idx + delta))
            self.status_note = ""
            self._draw()

    def on_resize(self, new_size: Any) -> None:
        super().on_resize(new_size)
        self._draw()

    def on_interrupt(self) -> None:
        if self.mode != "normal":
            self._cancel_mode()
        else:
            self._run_action({"action": "back"})

    def on_eot(self) -> None:
        self.quit_loop(0)

    def _cancel_mode(self) -> None:
        self.mode = "normal"
        self.input_text = self.input_error = ""
        self.new_machine = None
        self.pending_rm = self.pending_rename = None
        self._draw()

    def _start_new_session(self, machine: str | None) -> None:
        self.new_machine = machine
        self.input_text = random_session_name()
        self.input_error = ""
        self.mode = "new"
        self._draw()

    def _new_session_from_selected(self) -> None:
        entry = self._current_entry()
        if entry is None:
            self._start_new_session(None)
            return
        if entry.section == "machine":
            if entry.state != "connected":
                self.status_note = f"{entry.title}: {entry.state}"
                self._draw()
                return
            self._start_new_session(None if entry.title == "local" else entry.title)
            return
        if entry.session:
            with suppress(ValueError):
                self._start_new_session(parse_session_spec(entry.session).machine)
                return
        self._start_new_session(None)

    def _start_rename_session(self) -> None:
        entry = self._current_entry()
        if entry is None or not entry.session:
            return
        try:
            key = parse_session_spec(entry.session)
        except ValueError:
            return
        self.pending_rename = key
        self.input_text, self.input_error, self.mode = key.name, "", "rename"
        self._draw()

    def _submit_input(self) -> None:
        raw = self.input_text.strip()
        if not raw or ":" in raw or "\n" in raw or "\r" in raw:
            self.input_error = "Invalid session name: cannot be empty or contain ':'."
            self._draw()
            return
        if self.mode == "new":
            key = SessionKey(self.new_machine, raw)
            self.mode = "normal"
            self.input_text = self.input_error = ""
            self.new_machine = None
            self._run_action(
                {"action": "open", "session": key.display},
                refresh=True,
                busy_note=f"opening {key.display}…",
            )
            return
        old_key = self.pending_rename
        if old_key is None:
            self._cancel_mode()
            return
        new_key = SessionKey(old_key.machine, raw)
        if new_key == old_key:
            self._cancel_mode()
            return
        if any(
            e.section == "session" and e.session == new_key.display
            for e in self.snapshot.entries
        ):
            self.input_error = f"Session {new_key.display!r} already exists."
            self._draw()
            return
        self.mode = "normal"
        self.input_text = self.input_error = ""
        self.pending_rename = None
        if old_key.display in self.expanded_sessions:
            self.expanded_sessions.discard(old_key.display)
            self.expanded_sessions.add(new_key.display)
        self._run_action(
            {
                "action": "rename",
                "session": old_key.display,
                "new_name": new_key.name,
            },
            refresh=True,
            ok_note=f"renamed to {new_key.display}",
            busy_note=f"renaming {old_key.display}…",
        )

    def _remove_selected(self) -> None:
        entry = self._current_entry()
        if entry is None:
            return
        is_finished_task = (
            (
                entry.section == "task"
                or (entry.section == "pane" and entry.kind == "task")
            )
            and entry.state in ("finished", "failed")
            and bool(entry.hc_id)
        )
        if is_finished_task:
            try:
                HerdrClient().terminal_rm(entry.hc_id)
                note = f"removed {entry.hc_id}"
            except RECOVERABLE_ERRORS as exc:
                note = f"remove failed: {exc}"
            self._refresh(note=note)
            return
        if entry.section == "machine":
            if entry.title == "local":
                self.status_note = "cannot remove local machine"
                self._draw()
                return
            self.pending_rm, self.mode = entry, "confirm_rm"
            self._draw()
            return
        if entry.section == "session" or (
            entry.section in ("task", "osc", "pane") and entry.hc_id
        ):
            self.pending_rm, self.mode = entry, "confirm_rm"
            self._draw()

    def _confirm_rm_key(self, ch: str) -> None:
        entry, self.pending_rm, self.mode = self.pending_rm, None, "normal"
        if ch.lower() != "y" or entry is None:
            self.status_note = "cancelled"
            self._draw()
            return
        if entry.section == "session":
            self.expanded_sessions.discard(entry.session)
            self._run_action(
                {"action": "rm", "session": entry.session},
                refresh=True,
                ok_note=f"deleted {entry.session}",
                busy_note=f"deleting {entry.session}…",
            )
            return
        if entry.section == "machine":
            try:
                HerdrClient().machine_rm(entry.title)
                note = f"removed machine {entry.title}"
            except RECOVERABLE_ERRORS as exc:
                note = f"remove failed: {exc}"
            self._refresh(note=note)
            return
        if entry.section in ("task", "osc", "pane") and entry.hc_id:
            try:
                HerdrClient().terminal_kill(entry.hc_id, remove=True)
                note = f"killed {entry.hc_id}"
            except RECOVERABLE_ERRORS as exc:
                note = f"kill failed: {exc}"
            self._refresh(note=note)
            return
        self._draw()

    def _connect_machine(self, name: str) -> None:
        try:
            res = HerdrClient().machine_connect(name)
            note = f"{name}: {res.get('state') or 'connecting'}"
        except RECOVERABLE_ERRORS as exc:
            note = f"connect failed: {exc}"
        self._refresh(note=note)

    def _toggle_fold(self) -> None:
        row = self._current_row()
        if row is None:
            return
        entry = row.entry
        if entry.section == "machine":
            if entry.title in self.collapsed_machines:
                self.collapsed_machines.discard(entry.title)
            else:
                self.collapsed_machines.add(entry.title)
            self._redraw_preserving(entry.key)
        elif entry.section == "session":
            if entry.session in self.expanded_sessions:
                self.expanded_sessions.discard(entry.session)
            elif self.snapshot.session_panes.get(entry.session):
                self.expanded_sessions.add(entry.session)
            self._redraw_preserving(entry.key)

    def _expand_or_enter_node(self) -> None:
        row = self._current_row()
        if row is None:
            return
        entry = row.entry
        if entry.section == "machine":
            if entry.title in self.collapsed_machines:
                self.collapsed_machines.discard(entry.title)
                self._redraw_preserving(entry.key)
            elif row.child_count and self.selected_idx + 1 < len(self.visible_rows):
                self._move(1)
            return
        if entry.section == "session":
            if not self.snapshot.session_panes.get(entry.session):
                return
            if entry.session not in self.expanded_sessions:
                self.expanded_sessions.add(entry.session)
                self._redraw_preserving(entry.key)
            elif self.selected_idx + 1 < len(self.visible_rows):
                self._move(1)
            return
        self._open_selected()

    def _collapse_or_parent(self) -> None:
        row = self._current_row()
        if row is None:
            return
        entry = row.entry
        if entry.section == "machine":
            if entry.title not in self.collapsed_machines and row.child_count:
                self.collapsed_machines.add(entry.title)
                self._redraw_preserving(entry.key)
            return
        if entry.section == "session" and entry.session in self.expanded_sessions:
            self.expanded_sessions.discard(entry.session)
            self._redraw_preserving(entry.key)
            return
        if row.parent_key and self._select_key(row.parent_key):
            self.status_note = ""
            self._draw()

    def _enter_selected(self) -> None:
        row = self._current_row()
        if row is None:
            return
        entry = row.entry
        if entry.section == "machine":
            if entry.state != "connected" and not row.child_count:
                self._connect_machine(entry.title)
                return
            self._toggle_fold()
            return
        self._open_selected()

    def _open_selected(self) -> None:
        entry = self._current_entry()
        if entry is None:
            return
        if entry.section == "machine":
            if entry.state == "connected":
                self._start_new_session(None if entry.title == "local" else entry.title)
            else:
                self._connect_machine(entry.title)
            return
        action = _action_for_entry(entry)
        if action is None:
            self.status_note = "no session for terminal"
            self._draw()
            return
        busy_note = ""
        if action["action"] == "open" and entry.state != "open":
            busy_note = f"opening {entry.session}…"
        elif action["action"] == "attach":
            busy_note = f"attaching {entry.hc_id}…"
        self._run_action(action, busy_note=busy_note)

    def _toggle_help(self) -> None:
        self.mode = "normal" if self.mode == "help" else "help"
        self._draw()

    def on_key(self, key_event: Any) -> None:
        self.on_key_event(key_event)

    def on_text(self, text: str, _in_bracketed_paste: bool = False) -> None:
        if self.mode in ("new", "rename") and (
            printable := "".join(c for c in text if c.isprintable())
        ):
            self.input_text += printable
            self.input_error = ""
            self._draw()

    def on_key_event(self, key_event: Any, _in_bracketed_paste: bool = False) -> None:
        if key_event.type not in (1, 2) or key_event.key.endswith(
            ("_SHIFT", "_CONTROL", "_ALT", "_SUPER", "_HYPER", "_META", "_LOCK")
        ):
            return
        if self.mode == "help":
            if key_event.type == 1 and (
                key_event.text == "?"
                or any(
                    key_event.matches(k)
                    for k in ("f1", "esc", "ctrl+c", "q", "enter", "kp_enter", "?")
                )
            ):
                self._cancel_mode()
            return
        if self.mode == "confirm_rm":
            if key_event.type == 1:
                self._confirm_rm_key(
                    "y"
                    if key_event.matches("y")
                    or key_event.matches("shift+y")
                    or key_event.text.lower() == "y"
                    else "n"
                )
            return
        if self.mode in ("new", "rename"):
            if key_event.matches("esc") or key_event.matches("ctrl+c"):
                self._cancel_mode()
            elif key_event.matches("enter") or key_event.matches("kp_enter"):
                self._submit_input()
            elif key_event.matches("backspace"):
                self.input_text, self.input_error = self.input_text[:-1], ""
                self._draw()
            elif key_event.matches("ctrl+u") or key_event.matches("ctrl+w"):
                self.input_text = self.input_error = ""
                self._draw()
            elif key_event.text and not (
                key_event.ctrl or key_event.alt or key_event.super
            ):
                self.on_text(key_event.text)
            return
        for specs, delta in (
            (("down", "j"), 1),
            (("up", "k"), -1),
            (("g",), -10_000),
            (("shift+g",), 10_000),
        ):
            if any(key_event.matches(s) for s in specs):
                self._move(delta)
                return
        if key_event.type != 1:
            return
        if key_event.text == "?":
            self._toggle_help()
            return
        press_actions: tuple[tuple[tuple[str, ...], Callable[[], None]], ...] = (
            (("f1", "?"), self._toggle_help),
            (("esc", "ctrl+c", "q"), lambda: self._run_action({"action": "back"})),
            (("enter", "kp_enter"), self._enter_selected),
            (("o",), self._open_selected),
            (("space", "tab"), self._toggle_fold),
            (("right", "l"), self._expand_or_enter_node),
            (("left", "h"), self._collapse_or_parent),
            (("n", "a"), self._new_session_from_selected),
            (("r",), self._start_rename_session),
            (("shift+r",), lambda: self._refresh(note="refreshed")),
            (("x", "d"), self._remove_selected),
        )
        for keys, fn in press_actions:
            if any(key_event.matches(k) for k in keys):
                fn()
                return

    def _render_footer(self, inner_cols: int) -> str:
        if self.mode == "help":
            return _styled(
                _truncate(" Press ?, F1, q, or Esc to close help", inner_cols), dim=True
            )
        if self.mode in ("new", "rename"):
            if self.mode == "new":
                pref = f"{self.new_machine}:" if self.new_machine else ""
                label = f"New ({self.new_machine or 'local'})"
                ok_hint = "Enter create · Esc cancel"
            else:
                rk = self.pending_rename
                pref = f"{rk.machine}:" if rk and rk.machine else ""
                label = f"Rename {rk.display}" if rk else "Rename"
                ok_hint = "Enter save · Esc cancel"
            text = (
                f" {self.input_error} | {label}: {pref}{self.input_text}█"
                if self.input_error
                else f" {label}: {pref}{self.input_text}█  ({ok_hint})"
            )
            return _styled(
                _truncate(text, inner_cols),
                fg="red" if self.input_error else "cyan",
                bold=True,
            )
        if self.mode == "confirm_rm" and self.pending_rm is not None:
            e = self.pending_rm
            if e.section == "machine":
                what = f"Remove machine {e.title!r}? (remote terminals keep running)"
            elif e.section == "task" or (e.section == "pane" and e.kind == "task"):
                desc = (
                    f"{e.hc_id} ({_truncate(e.title, 32)})"
                    if e.title and e.title != e.hc_id
                    else e.hc_id
                )
                what = f"Kill task {desc}?"
            elif e.section in ("osc", "pane"):
                label = e.app or e.title
                desc = (
                    f"{e.hc_id} ({_truncate(label, 32)})"
                    if label and label != e.hc_id
                    else e.hc_id
                )
                what = f"Kill terminal {desc}?"
            elif e.live_count:
                what = f"Kill {e.live_count} terminal(s) and delete {e.session!r}?"
            elif e.state == "detached":
                what = f"Delete session {e.session!r}?"
            else:
                what = f"Close and delete open session {e.session!r}?"
            return _styled(
                _truncate(f" {what} [y/N]", inner_cols), fg="yellow", bold=True
            )
        if self.status_note:
            footer = f" [{self.status_note}] · ? help"
        elif self.snapshot.error:
            footer = f" [err: {self.snapshot.error}] · ? help"
        else:
            footer = " ? / F1 help"
        cur = self._current_entry()
        if cur is not None and cur.hc_id:
            right = f"{cur.hc_id} "
            right_w = _wcswidth(right)
            if inner_cols > right_w + 14:
                left = _truncate(footer, inner_cols - right_w - 2)
                pad = max(1, inner_cols - _wcswidth(left) - right_w)
                return _styled(left + (" " * pad) + right, dim=True)
        return _styled(_truncate(footer, inner_cols), dim=True)

    def _write_frame(
        self,
        *,
        label: str,
        body: list[str],
        cols: int,
        rows: int,
        box_cols: int,
        list_rows: int,
    ) -> None:
        inner_cols = box_cols - 2
        left_pad = max(0, (cols - box_cols) // 2)
        top_pad = max(0, (rows - (list_rows + 4)) // 2)
        margin, right_col = " " * left_pad, left_pad + box_cols
        vbar = _styled("│", dim=True)

        def _box_line(content: str) -> str:
            return f"{margin}{vbar}{content}\x1b[{right_col}G{vbar}\x1b[K"

        framed = [_render_top_border(margin=margin, inner_cols=inner_cols, label=label)]
        framed.extend(_box_line(line) for line in body[:list_rows])
        while len(framed) < list_rows + 1:
            framed.append(_box_line(""))
        framed.extend(
            [
                _styled(f"{margin}├{'─' * inner_cols}┤", dim=True),
                _box_line(self._render_footer(inner_cols)),
                _styled(f"{margin}╰{'─' * inner_cols}╯", dim=True),
            ]
        )
        with _pending_update(self.write):
            self.cmd.clear_screen()
            self.cmd.set_cursor_position(0, top_pad)
            self.write("\r\n".join(framed[:rows]))

    def _draw(self) -> None:
        cols, rows = (
            max(24, int(self.screen_size.cols)),
            max(10, int(self.screen_size.rows)),
        )
        box_cols = min(cols, 104) if cols < 44 else min(cols - 4, 104)
        inner_cols = box_cols - 2
        max_list_rows = max(2, (rows - 2 if rows >= 12 else rows) - 4)

        if self.mode == "help":
            list_rows = max(min(4, max_list_rows), min(len(_HELP_ROWS), max_list_rows))
            body = [
                _styled(_truncate(f" {key_col}", inner_cols), fg="blue", bold=True)
                if not desc
                else _render_segments(
                    [
                        ("  ", "", False),
                        (f"{key_col:<16}", "cyan", True),
                        (desc, "", False),
                    ],
                    inner_cols,
                    selected=False,
                )
                for key_col, desc in _HELP_ROWS[:list_rows]
            ]
            self._write_frame(
                label="herdr · help",
                body=body,
                cols=cols,
                rows=rows,
                box_cols=box_cols,
                list_rows=list_rows,
            )
            return

        visible = self.visible_rows
        display_items: list[str | int] = []
        last_group, selected_row = "", 0
        for idx, vrow in enumerate(visible):
            if (group := vrow.entry.group) and group != last_group:
                last_group = group
                display_items.append(group)
            if idx == self.selected_idx:
                selected_row = len(display_items)
            display_items.append(idx)

        list_rows = max(
            min(4, max_list_rows), min(max(len(display_items), 1), max_list_rows)
        )
        if selected_row < self.scroll_offset:
            self.scroll_offset = max(0, selected_row - 1)
        elif selected_row >= self.scroll_offset + list_rows:
            self.scroll_offset = selected_row - list_rows + 1

        body = [
            _styled(
                _truncate(f" {item}", inner_cols),
                fg=_GROUP_COLORS.get(item, "blue"),
                bold=True,
            )
            if isinstance(item, str)
            else _render_entry_row(
                visible[item],
                inner_cols,
                selected=(item == self.selected_idx),
            )
            for item in display_items[
                self.scroll_offset : self.scroll_offset + list_rows
            ]
        ]
        self._write_frame(
            label="herdr",
            body=body,
            cols=cols,
            rows=rows,
            box_cols=box_cols,
            list_rows=list_rows,
        )


def main(_args: list[str]) -> None:
    signal.signal(signal.SIGUSR1, signal.SIG_IGN)
    signal.signal(signal.SIGUSR2, signal.SIG_IGN)
    _tui_loop.Loop().loop(_StatusHandler())
