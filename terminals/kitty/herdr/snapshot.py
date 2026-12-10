from __future__ import annotations

import os
from collections import Counter
from typing import TYPE_CHECKING, Any

from .common import (
    INBOX_SECTIONS,
    SHELL_BIN_NAMES,
    SessionKey,
    StatusEntry,
    StatusSnapshot,
    TabInfo,
    addr_machine,
    hc_term_osc_records,
    listing_machine_states,
    listing_terms_by_addr,
    short_cwd,
    split_session_display,
    term_cwd,
    term_is_task,
    term_session_name,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

_OSC_URGENCY = {"blocked": 4, "error": 3, "done": 2, "working": 1, "idle": 0}
_OSC_STATE_ORDER = ("blocked", "error", "done", "working", "idle")
_OSC_KNOWN_STATES = frozenset(_OSC_STATE_ORDER)
_TASK_ORDER = {"running": 0, "failed": 1, "finished": 2}


def _session_cwd(panes: Sequence[StatusEntry]) -> str:
    counts: dict[str, int] = {}
    best: dict[str, tuple[tuple[int, int, int, int], str]] = {}
    for idx, pane in enumerate(panes):
        short = short_cwd(pane.cwd, remote=":" in pane.session)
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
    fallback_title: str = "",
) -> tuple[int, int, list[StatusEntry]]:
    urg = max(
        (_OSC_URGENCY.get(str(r.get("state") or "idle"), 0) for r in records),
        default=0,
    )
    bucket_ord = _osc_bucket(urg)
    app_by_id = {
        str(r.get("id") or ""): app for r in records if (app := str(r.get("app") or ""))
    }

    def _resolve_app(rid: str) -> str:
        cur = rid
        while True:
            if app := app_by_id.get(cur):
                return app
            if not cur:
                return ""
            cur = cur.rpartition("/")[0]

    entries = [
        StatusEntry(
            key=f"osc:{key_prefix}:{rid}",
            section="osc",
            state=str(rec.get("state") or "idle"),
            kind=str(rec["kind"]) if rec.get("kind") else None,
            progress=int(p) if (p := rec.get("progress")) is not None else None,
            app=_resolve_app(rid),
            record_id=rid,
            title=str(rec.get("title") or ""),
            msg=str(rec.get("msg") or ""),
            session=session,
            tab_title=tab_title,
            cwd=cwd,
            window_id=window_id,
            hc_id=hc_id,
        )
        for rec in records
        for rid in (str(rec.get("id") or ""),)
    ]
    entries.sort(
        key=lambda e: (
            bool(e.record_id),
            -_OSC_URGENCY.get(e.state, 0),
            e.record_id,
        )
    )
    if entries and not entries[0].record_id and len(entries) > 1:
        best_child = entries[1]
        if _OSC_URGENCY.get(best_child.state, 0) > _OSC_URGENCY.get(
            entries[0].state, 0
        ):
            entries[0] = entries[0]._replace(
                state=best_child.state,
                kind=(
                    best_child.kind
                    if best_child.state == "blocked"
                    else entries[0].kind
                ),
            )
    if fallback_title and entries and not entries[0].app and not entries[0].title:
        entries[0] = entries[0]._replace(title=fallback_title)
    return bucket_ord, urg, entries


def _resolve_term_session(
    addr: str,
    terms_by_addr: dict[str, dict[str, Any]],
    open_info: dict[str, Any] | None,
) -> str:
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
    session_tabs: dict[str, list[TabInfo]] | None = None,
    error: str = "",
) -> StatusSnapshot:
    terms_by_addr = listing_terms_by_addr(hc_listing)

    session_osc: dict[str, Counter[str]] = {}
    inbox_groups: list[
        tuple[int, int, tuple[int, str, str], int, str, list[StatusEntry]]
    ] = []
    session_panes: dict[str, list[StatusEntry]] = {}
    sess_counts: dict[str, Counter[str]] = {}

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
        session = _resolve_term_session(addr, terms_by_addr, open_info)

        tab_title = str(open_info["tab_title"]) if open_info else ""
        open_wid = int(open_info["window_id"]) if open_info else None
        cmd = _format_cmd(term)
        hc_recs = hc_term_osc_records(term) if t_state == "live" else []
        primary_osc: StatusEntry | None = None
        if hc_recs:
            b_ord, urg, grp = _build_osc_group(
                hc_recs,
                key_prefix=str(open_wid) if open_wid is not None else addr,
                session=session,
                tab_title=tab_title,
                cwd=cwd,
                window_id=open_wid,
                hc_id=addr,
                fallback_title=cmd or tab_title,
            )
            primary_osc = grp[0]
            if session and primary_osc.state in _OSC_KNOWN_STATES:
                session_osc.setdefault(session, Counter())[primary_osc.state] += 1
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

        if session:
            sc = sess_counts.setdefault(session, Counter())
            if is_task and primary_osc is None:
                sc[task_state] += 1
            elif t_state == "live":
                sc["live"] += 1

        if is_task:
            title = cmd or tab_title or addr
            if primary_osc is None:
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
                        state=(primary_osc.state if primary_osc else "") or task_state,
                        kind="task",
                        app=primary_osc.app if primary_osc else "",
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
                    state=(primary_osc.state if primary_osc else "") or "live",
                    kind="terminal",
                    app=primary_osc.app if primary_osc else "",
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

    ranked_sessions: list[tuple[tuple[int, int, int, int, str], StatusEntry]] = []
    for sname in open_sessions | set(sess_counts):
        sc = sess_counts.get(sname, Counter())
        osc_counts = session_osc.get(sname) or Counter()
        is_open = sname in open_sessions
        total_live = sc["live"] + sc["running"]
        merged_counts = {
            "blocked": osc_counts["blocked"],
            "error": osc_counts["error"] + sc["failed"],
            "done": osc_counts["done"] + sc["finished"],
            "working": osc_counts["working"] + sc["running"],
            "idle": osc_counts["idle"],
        }
        status_counts = tuple(
            (st, cnt) for st in _OSC_STATE_ORDER if (cnt := merged_counts[st])
        )
        has_urgent = merged_counts["blocked"] > 0 or merged_counts["error"] > 0
        machine_key, _ = split_session_display(sname)
        scwd = _session_cwd(session_panes.get(sname) or ())
        ranked_sessions.append(
            (
                (
                    0 if has_urgent else 1,
                    0 if is_open else 1,
                    0 if machine_key is None else 1,
                    -total_live,
                    sname,
                ),
                StatusEntry(
                    key=f"session:{sname}",
                    section="session",
                    state="open" if is_open else "detached",
                    session=sname,
                    cwd=scwd,
                    status_counts=status_counts,
                ),
            )
        )

    ranked_sessions.sort(key=lambda item: item[0])
    session_entries = [entry for _, entry in ranked_sessions]

    machines = tuple(
        sorted(
            listing_machine_states(hc_listing).items(),
            key=lambda item: (0 if item[1] == "connected" else 1, item[0]),
        )
    )

    return StatusSnapshot(
        entries=[*inbox_entries, *session_entries],
        session_panes=session_panes,
        session_tabs=dict(session_tabs) if session_tabs else {},
        machines=machines,
        error=error,
    )


_SUMMARY_RANK: dict[str, tuple[int, str]] = {
    "error": (4, "error"),
    "failed": (4, "error"),
    "blocked": (3, "blocked"),
    "working": (2, "working"),
    "running": (2, "working"),
    "done": (1, "done"),
    "finished": (1, "done"),
}


def primary_inbox_entries(snapshot: StatusSnapshot) -> list[StatusEntry]:
    seen_hc: set[str] = set()
    progs: list[StatusEntry] = []
    for e in snapshot.entries:
        if e.section not in INBOX_SECTIONS:
            continue
        if e.hc_id:
            if e.hc_id in seen_hc:
                continue
            seen_hc.add(e.hc_id)
        elif e.section == "osc" and e.record_id:
            continue
        progs.append(e)
    return progs


def highest_status(states: Iterable[str]) -> str:
    best_rank, best_state = 0, ""
    for st in states:
        if (spec := _SUMMARY_RANK.get(st)) is not None and spec[0] > best_rank:
            best_rank, best_state = spec
    return best_state


def snapshot_counts(snapshot: StatusSnapshot) -> tuple[int, int, int, int]:
    errors = blocked = working = done = 0
    for e in primary_inbox_entries(snapshot):
        if (spec := _SUMMARY_RANK.get(e.state)) is None:
            continue
        state = spec[1]
        if state == "error":
            errors += 1
        elif state == "blocked":
            blocked += 1
        elif state == "working":
            working += 1
        elif state == "done":
            done += 1
    return errors, blocked, working, done
