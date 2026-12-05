from __future__ import annotations

import importlib
import importlib.util
import json
import os
import sys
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
    USER_VAR_HC_ID,
    USER_VAR_HC_SESSION,
    SessionKey,
    addr_machine,
    hc_term_osc_records,
    parse_session_spec,
    random_session_name,
)
from herdr.kitty_bridge import (
    RECOVERABLE_ERRORS,
    delete_session_in_kitty,
    launch_hc_window,
    open_session_in_new_kitty,
    rename_session_in_kitty,
)
from herdr.rpc import HerdrClient

if TYPE_CHECKING:
    from collections.abc import Callable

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
_SESSION_STYLE: dict[str, tuple[str, str, str, bool]] = {
    "current": ("★", "current", "cyan", True),
    "open": ("●", "open", "green", False),
}
_MACHINE_STYLE: dict[str, tuple[str, str, bool]] = {
    "connected": ("●", "green", False),
    "connecting": ("\uf110", "cyan", False),
    "needs_login": ("\uf071", "yellow", True),
    "unreachable": ("\uea87", "red", True),
}
_SECTION_TITLES = {
    "osc": "PROGRAM STATUS",
    "task": "TASKS",
    "live": "LIVE TERMINALS",
    "session": "SESSIONS",
    "machine": "MACHINES",
}
_ICON_AGENT, _ICON_TASK = "\U000f06a9", "\uf489"

_fdt = importlib.import_module("kitty.fast_data_types")
_tui_handler = importlib.import_module("kittens.tui.handler")
_tui_loop = importlib.import_module("kittens.tui.loop")
_tui_ops = importlib.import_module("kittens.tui.operations")
kitten_ui = _tui_handler.kitten_ui
result_handler = _tui_handler.result_handler
_styled = _tui_ops.styled
_pending_update = _tui_ops.pending_update
_BaseHandler: Any = _tui_handler.Handler


class StatusEntry(NamedTuple):
    key: str
    section: str  # "osc" | "task" | "live" | "session" | "machine"
    state: str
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
    osc_counts: tuple[tuple[str, int], ...] = ()
    task_counts: tuple[tuple[str, int], ...] = ()
    live_count: int = 0

    @property
    def is_open(self) -> bool:
        return self.window_id is not None


class StatusSnapshot(NamedTuple):
    current_session: str
    entries: list[StatusEntry]
    error: str = ""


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


def _build_osc_group(
    records: list[dict[str, Any]],
    *,
    key_prefix: str,
    session: str,
    tab_title: str,
    cwd: str,
    window_id: int | None,
    hc_id: str,
) -> tuple[int, list[StatusEntry]]:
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
    return (
        max(
            (0 if e.seen else _OSC_URGENCY.get(e.state, 0) for e in entries),
            default=0,
        ),
        entries,
    )


def build_status_snapshot(
    kitty_ls: list[dict[str, Any]],
    hc_listing: dict[str, Any] | None,
    *,
    error: str = "",
) -> StatusSnapshot:
    current_os = next(
        (
            o
            for o in kitty_ls
            if any(
                w.get("is_self")
                for t in (o.get("tabs") or [])
                for w in (t.get("windows") or [])
            )
        ),
        None,
    ) or next(
        (o for o in kitty_ls if o.get("is_focused")),
        kitty_ls[0] if kitty_ls else None,
    )
    hc_terms = (hc_listing or {}).get("terminals") or []
    hc_addrs = {str(t["address"]) for t in hc_terms if t.get("address")}

    current_session = ""
    open_sessions: set[str] = set()
    win_by_hc_id: dict[str, dict[str, Any]] = {}
    session_osc: dict[str, list[str]] = {}
    osc_groups: list[tuple[int, int, str, list[StatusEntry]]] = []
    plain_live: list[StatusEntry] = []

    for os_win in kitty_ls:
        is_cur = os_win is current_os
        os_sess, os_states = "", []
        for tab in os_win.get("tabs") or []:
            tab_title = str(tab.get("title") or "")
            for win in tab.get("windows") or []:
                if win.get("is_self"):
                    continue
                wid = int(win["id"])
                uv = win.get("user_vars") or {}
                hc_id = str(uv.get(USER_VAR_HC_ID) or "")
                hc_sess = str(uv.get(USER_VAR_HC_SESSION) or "")
                win_cwd = str(win.get("cwd") or "")
                os_sess = os_sess or hc_sess
                if hc_id:
                    win_by_hc_id[hc_id] = {
                        "window_id": wid,
                        "tab_title": tab_title,
                        "window_title": str(win.get("title") or ""),
                        "session": hc_sess,
                    }
                if is_cur and not os_sess:
                    plain_live.append(
                        StatusEntry(
                            key=f"win:{wid}",
                            section="live",
                            state="live",
                            title=str(win.get("title") or "")
                            or tab_title
                            or f"win #{wid}",
                            tab_title=tab_title,
                            cwd=win_cwd,
                            window_id=wid,
                        )
                    )
                if not hc_id or hc_id not in hc_addrs:
                    recs = win.get("program_status") or []
                    os_states.extend(_osc_summary_states(recs))
                    if is_cur and recs:
                        urg, grp = _build_osc_group(
                            recs,
                            key_prefix=str(wid),
                            session=hc_sess,
                            tab_title=tab_title,
                            cwd=win_cwd if not hc_id else "",
                            window_id=wid,
                            hc_id=hc_id,
                        )
                        osc_groups.append((-urg, 0, f"{wid:08d}", grp))
        if is_cur:
            current_session = os_sess
        if os_sess:
            open_sessions.add(os_sess)
            if os_states:
                session_osc.setdefault(os_sess, []).extend(os_states)

    task_entries: list[StatusEntry] = []
    live_entries: list[StatusEntry] = []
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
        wid = int(open_info["window_id"]) if open_info else None
        if t_state == "live" and (
            hc_recs := hc_term_osc_records(term, include_seen=True)
        ):
            if session:
                session_osc.setdefault(session, []).extend(_osc_summary_states(hc_recs))
            if current_session and session == current_session:
                urg, grp = _build_osc_group(
                    hc_recs,
                    key_prefix=str(wid) if wid is not None else addr,
                    session=session,
                    tab_title=tab_title,
                    cwd=cwd,
                    window_id=wid,
                    hc_id=addr,
                )
                osc_groups.append(
                    (
                        -urg,
                        0 if wid is not None else 1,
                        f"{wid:08d}" if wid is not None else addr,
                        grp,
                    )
                )

        if not current_session or session != current_session:
            continue
        cmd = _format_cmd(term)
        if is_task:
            task_entries.append(
                StatusEntry(
                    key=f"task:{addr}",
                    section="task",
                    state=task_state,
                    title=cmd or tab_title or addr,
                    session=session,
                    tab_title=tab_title,
                    cwd=cwd,
                    window_id=wid,
                    hc_id=addr,
                    exit_code=exit_code,
                )
            )
        elif t_state == "live":
            live_entries.append(
                StatusEntry(
                    key=f"live:{addr}",
                    section="live",
                    state="live",
                    title=cmd
                    or (str(open_info["window_title"]) if open_info else "")
                    or addr,
                    session=session,
                    tab_title=tab_title,
                    cwd=cwd,
                    window_id=wid,
                    hc_id=addr,
                )
            )

    osc_entries = [
        e for _, _, _, grp in sorted(osc_groups, key=lambda g: g[:3]) for e in grp
    ]
    if not current_session:
        live_entries = plain_live
    task_entries.sort(key=lambda e: (_TASK_ORDER.get(e.state, 9), e.hc_id))
    live_entries.sort(key=lambda e: (not e.is_open, e.tab_title, e.hc_id or e.key))

    session_rows: list[tuple[tuple[int, int, int, str], StatusEntry]] = []
    for sname in open_sessions | set(sess_counts):
        sc = sess_counts.get(
            sname, {"live": 0, "running": 0, "failed": 0, "finished": 0}
        )
        states = session_osc.get(sname) or []
        is_cur, is_open = sname == current_session, sname in open_sessions
        total_live = sc["live"] + sc["running"]
        task_counts = tuple(
            (st, sc[st]) for st in ("failed", "running", "finished") if sc[st]
        )
        osc_counts = tuple(
            (st, cnt)
            for st in ("blocked", "error", "done", "working", "seen", "idle")
            if (cnt := states.count(st))
        )
        has_urgent = not is_cur and (
            any(_OSC_URGENCY.get(s, 0) >= _OSC_URGENCY["error"] for s in states)
            or sc["failed"] > 0
        )
        session_rows.append(
            (
                (
                    0 if has_urgent else 1,
                    0 if is_cur else (1 if is_open else 2),
                    -(total_live + sc["failed"] + sc["finished"]),
                    sname,
                ),
                StatusEntry(
                    key=f"session:{sname}",
                    section="session",
                    state="current" if is_cur else ("open" if is_open else "detached"),
                    title="empty" if (not task_counts and total_live == 0) else "",
                    session=sname,
                    osc_counts=osc_counts,
                    task_counts=task_counts,
                    live_count=total_live,
                ),
            )
        )
    session_entries = [e for _, e in sorted(session_rows, key=lambda x: x[0])]

    remote_machines: list[StatusEntry] = []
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
        remote_machines.append(
            StatusEntry(
                key=f"machine:{name}",
                section="machine",
                state=state,
                title=name,
                msg=detail,
            )
        )
    remote_machines.sort(key=lambda e: (_MACHINE_ORDER.get(e.state, 9), e.title))
    machine_entries = [
        StatusEntry(
            key="machine:local",
            section="machine",
            state="connected",
            title="local",
        ),
        *remote_machines,
    ]

    return StatusSnapshot(
        current_session=current_session,
        entries=[
            *osc_entries,
            *task_entries,
            *live_entries,
            *session_entries,
            *machine_entries,
        ],
        error=error,
    )


def _badge_parts(entry: StatusEntry) -> tuple[str, str, str, bool]:
    if entry.section == "osc":
        if entry.seen:
            sym, color, bold = _OSC_STYLE["seen"]
            return sym, entry.state, color, bold
        sym, color, bold = _OSC_STYLE.get(entry.state, ("·", "gray", False))
        label = entry.state
        if entry.state == "blocked" and entry.kind:
            label = f"{label}:{entry.kind}"
        elif entry.state in ("working", "blocked") and entry.progress is not None:
            label = f"{label} {entry.progress}%"
        return sym, label, color, bold
    if entry.section == "task":
        sym, color, bold = _TASK_STYLE.get(entry.state, ("\uf00c", "green", False))
        return (
            sym,
            f"failed({entry.exit_code})" if entry.state == "failed" else entry.state,
            color,
            bold,
        )
    if entry.section == "session":
        return _SESSION_STYLE.get(entry.state, ("○", "detached", "gray", False))
    if entry.section == "machine":
        if entry.title == "local":
            return "\uf109", "local", "green", False
        sym, color, bold = _MACHINE_STYLE.get(entry.state, ("○", "gray", False))
        return sym, entry.title, color, bold
    return (
        ("●", "live", "green", False)
        if entry.is_open
        else ("○", "detached", "gray", False)
    )


def _fetch_snapshot(remote_control: Callable[..., Any]) -> StatusSnapshot:
    kitty_ls: list[dict[str, Any]] = []
    hc_listing: dict[str, Any] | None = None
    errors: list[str] = []
    try:
        proc = remote_control(["ls"], capture_output=True, text=True, timeout=4.0)
        if proc.returncode == 0 and proc.stdout:
            kitty_ls = json.loads(proc.stdout)
        else:
            errors.append(f"kitty ls: {(proc.stderr or '').strip() or proc.returncode}")
    except RECOVERABLE_ERRORS as exc:
        errors.append(f"kitty ls: {exc}")
    try:
        hc_listing = HerdrClient().terminal_list(include_finished=True)
    except RECOVERABLE_ERRORS as exc:
        errors.append(f"hc: {exc}")
    return build_status_snapshot(kitty_ls, hc_listing, error="; ".join(errors))


def _action_for_entry(entry: StatusEntry) -> dict[str, Any] | None:
    if entry.window_id is not None:
        return {"action": "focus", "window_id": entry.window_id}
    if entry.section in ("live", "task", "osc") and entry.hc_id and entry.session:
        return {
            "action": "attach",
            "hc_id": entry.hc_id,
            "session": entry.session,
            "is_task": entry.section == "task",
            "cwd": entry.cwd,
            "title": entry.title[:40] if entry.section == "task" else "",
        }
    return {"action": "open", "session": entry.session} if entry.session else None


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


def _render_entry_row(entry: StatusEntry, cols: int, *, selected: bool) -> str:
    sym, badge, color, bold = _badge_parts(entry)
    indent = (
        "  " * entry.record_id.count("/") + "└ "
        if entry.section == "osc" and entry.record_id
        else ""
    )
    segs: list[tuple[str, str, bool]] = [
        (f"{'▸ ' if selected else '  '}{indent}{sym} {badge:<12}", color, bold)
    ]

    if entry.section == "session":
        segs.append(("  " + entry.session, "", False))
        for icon, counts, styles in (
            (_ICON_AGENT, entry.osc_counts, _OSC_STYLE),
            (_ICON_TASK, entry.task_counts, _TASK_STYLE),
        ):
            if counts:
                segs.append((f"  {icon} : ", "gray", False))
                for i, (st, cnt) in enumerate(counts):
                    s_sym, s_fg, s_bold = styles.get(st, ("·", "gray", False))
                    segs.append((f"{' ' if i else ''}{s_sym} ×{cnt}", s_fg, s_bold))
        if entry.title:
            segs.append(("  " + entry.title, "gray", False))
    elif entry.section == "osc":
        parts = [
            p
            for p in (
                entry.record_id.rsplit("/", 1)[-1] if entry.record_id else entry.app,
                entry.title or (entry.tab_title if not entry.app else ""),
                f"— {entry.msg}" if entry.msg else "",
            )
            if p
        ]
        if parts:
            segs.append(("  " + "  ".join(parts), "", False))
        if not entry.record_id and (short_dir := _short_cwd(entry.cwd)):
            segs.append(("  " + short_dir, "gray", False))
    elif entry.section == "machine":
        if entry.msg:
            segs.append(("  " + entry.msg, "gray", False))
    else:
        parts = [
            p
            for p in (entry.hc_id, entry.title if entry.title != entry.hc_id else "")
            if p
        ]
        if parts:
            segs.append(("  " + "  ".join(parts), "", False))
        if entry.section != "task":
            short_dir = _short_cwd(entry.cwd)
            if (
                short_dir
                and short_dir not in entry.title
                and entry.cwd not in entry.title
            ):
                segs.append(("  " + short_dir, "gray", False))
    return _render_segments(segs, cols, selected=selected)


def _render_top_border(snap: StatusSnapshot, *, margin: str, inner_cols: int) -> str:
    title = _truncate(f" {snap.current_session or 'window'} ", max(1, inner_cols - 2))
    avail = max(0, inner_cols - _wcswidth(title))
    left_fill = avail // 2
    right_fill = avail - left_fill
    return (
        _styled(f"{margin}╭{'─' * left_fill}", dim=True)
        + _styled(title, fg="cyan", bold=True)
        + _styled(f"{'─' * right_fill}╮", dim=True)
    )


class _StatusHandler(_BaseHandler):
    def __init__(self, remote_control: Callable[..., Any]) -> None:
        self._remote_control = remote_control
        self.snapshot = StatusSnapshot(current_session="", entries=[])
        self.selected_idx = 0
        self.scroll_offset = 0
        self.result_payload = ""
        self.status_note = ""
        self.mode = "normal"  # "normal" | "new" | "rename" | "confirm_rm"
        self.input_text = ""
        self.input_error = ""
        self.new_machine: str | None = None
        self.pending_rm: StatusEntry | None = None
        self.pending_rename: SessionKey | None = None
        self._timer: Any = None

    def initialize(self) -> None:
        self.cmd.set_cursor_visible(False)
        self.cmd.set_line_wrapping(False)
        self._refresh()
        self._arm_timer()

    def finalize(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        self.cmd.set_cursor_visible(True)
        self.cmd.set_line_wrapping(True)

    def _arm_timer(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
        self._timer = self.asyncio_loop.call_later(_REFRESH_SECONDS, self._on_tick)

    def _on_tick(self) -> None:
        self._timer = None
        if self.mode == "normal":
            self._refresh()
        self._arm_timer()

    def _current_entry(self) -> StatusEntry | None:
        entries = self.snapshot.entries
        return (
            entries[max(0, min(self.selected_idx, len(entries) - 1))]
            if entries
            else None
        )

    def _refresh(self, *, note: str | None = None) -> None:
        if note is not None:
            self.status_note = note
        prev = self._current_entry()
        target_key = prev.key if prev is not None else None
        self.snapshot = _fetch_snapshot(self._remote_control)
        entries = self.snapshot.entries
        if target_key is not None:
            for idx, e in enumerate(entries):
                if e.key == target_key:
                    self.selected_idx = idx
                    break
        self.selected_idx = (
            max(0, min(self.selected_idx, len(entries) - 1)) if entries else 0
        )
        self._draw()

    def _move(self, delta: int) -> None:
        entries = self.snapshot.entries
        if entries:
            self.selected_idx = max(0, min(len(entries) - 1, self.selected_idx + delta))
            self.status_note = ""
            self._draw()

    def on_resize(self, new_size: Any) -> None:
        super().on_resize(new_size)
        self._draw()

    def on_interrupt(self) -> None:
        self._cancel_mode() if self.mode != "normal" else self.quit_loop(0)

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

    def _start_rename_session(self) -> None:
        entry = self._current_entry()
        if entry is not None and entry.section == "session":
            target = entry.session
        elif self.snapshot.current_session:
            target = self.snapshot.current_session
        else:
            return
        try:
            key = parse_session_spec(target)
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
            self.result_payload = json.dumps({"action": "open", "session": key.display})
            self.quit_loop(0)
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
        self.result_payload = json.dumps(
            {
                "action": "rename",
                "session": old_key.display,
                "new_name": new_key.name,
            }
        )
        self.quit_loop(0)

    def _remove_selected(self) -> None:
        entry = self._current_entry()
        if entry is None:
            return
        if (
            entry.section == "task"
            and entry.state in ("finished", "failed")
            and entry.hc_id
        ):
            with suppress(*RECOVERABLE_ERRORS):
                HerdrClient().terminal_rm(entry.hc_id)
            self._refresh(note=f"removed {entry.hc_id}")
            return
        if entry.section != "session":
            return
        self.pending_rm, self.mode = entry, "confirm_rm"
        self._draw()

    def _confirm_rm_key(self, ch: str) -> None:
        entry, self.pending_rm, self.mode = self.pending_rm, None, "normal"
        if ch.lower() != "y" or entry is None:
            self.status_note = "cancelled"
            self._draw()
            return
        self.result_payload = json.dumps({"action": "rm", "session": entry.session})
        self.quit_loop(0)

    def _activate_selected(self) -> None:
        entry = self._current_entry()
        if entry is None:
            self.quit_loop(0)
            return
        if entry.section == "machine":
            if entry.state == "connected":
                self._start_new_session(None if entry.title == "local" else entry.title)
                return
            try:
                res = HerdrClient().call("machine.connect", {"machine": entry.title})
                note = f"{entry.title}: {(res or {}).get('state') or 'connecting'}"
            except RECOVERABLE_ERRORS as exc:
                note = f"connect failed: {exc}"
            self._refresh(note=note)
            return
        if action := _action_for_entry(entry):
            self.result_payload = json.dumps(action)
        self.quit_loop(0)

    def on_text(self, text: str, _in_bracketed_paste: bool = False) -> None:
        if self.mode == "confirm_rm":
            self._confirm_rm_key(text[:1])
            return
        if self.mode in ("new", "rename"):
            if printable := "".join(c for c in text if c.isprintable()):
                self.input_text += printable
                self.input_error = ""
                self._draw()
            return
        actions: dict[str, Callable[[], None]] = {
            "q": lambda: self.quit_loop(0),
            "j": lambda: self._move(1),
            "k": lambda: self._move(-1),
            "g": lambda: self._move(-10_000),
            "G": lambda: self._move(10_000),
            "r": self._start_rename_session,
            "R": lambda: self._refresh(note="refreshed"),
            "x": self._remove_selected,
        }
        if fn := actions.get(text):
            fn()

    def on_key_event(self, key_event: Any, _in_bracketed_paste: bool = False) -> None:
        if key_event.type not in (1, 2) or key_event.key.endswith(
            ("_SHIFT", "_CONTROL", "_ALT", "_SUPER", "_HYPER", "_META", "_LOCK")
        ):
            return
        if self.mode == "confirm_rm":
            self._confirm_rm_key(
                "y" if key_event.matches("y") or key_event.matches("shift+y") else "n"
            )
            return
        if self.mode in ("new", "rename"):
            if key_event.matches("esc") or key_event.matches("ctrl+c"):
                self._cancel_mode()
                return
            if key_event.matches("enter"):
                self._submit_input()
                return
            if key_event.matches("backspace"):
                self.input_text, self.input_error = self.input_text[:-1], ""
                self._draw()
                return
            if key_event.matches("ctrl+u") or key_event.matches("ctrl+w"):
                self.input_text = self.input_error = ""
                self._draw()
                return
        elif key_event.matches("esc") or key_event.matches("ctrl+c"):
            self.quit_loop(0)
            return
        elif key_event.matches("down"):
            self._move(1)
            return
        elif key_event.matches("up"):
            self._move(-1)
            return
        elif key_event.matches("enter"):
            self._activate_selected()
            return
        if key_event.text and not (key_event.ctrl or key_event.alt or key_event.super):
            self.on_text(key_event.text)

    def _render_footer(self, inner_cols: int) -> str:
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
            if e.live_count:
                what = f"Kill {e.live_count} live terminal(s) and delete {e.session!r}?"
            elif e.state == "detached":
                what = f"Delete session {e.session!r}?"
            else:
                what = f"Close and delete open session {e.session!r}?"
            return _styled(
                _truncate(f" {what} [y/N]", inner_cols), fg="yellow", bold=True
            )
        footer = " ↑/↓ j/k · Enter open · r rename · x del · R refresh · q/Esc"
        if self.status_note:
            footer = f" [{self.status_note}] ·{footer}"
        elif self.snapshot.error:
            footer = f" [err: {self.snapshot.error}] ·{footer}"
        return _styled(_truncate(footer, inner_cols), dim=True)

    def _draw(self) -> None:
        cols, rows = (
            max(24, int(self.screen_size.cols)),
            max(10, int(self.screen_size.rows)),
        )
        entries = self.snapshot.entries
        box_cols = min(cols, 104) if cols < 44 else min(cols - 4, 104)
        inner_cols = box_cols - 2

        display_items: list[tuple[str, int | None]] = []
        last_section, selected_row = "", 0
        for idx, entry in enumerate(entries):
            if entry.section != last_section:
                last_section = entry.section
                display_items.append((_SECTION_TITLES[entry.section], None))
            if idx == self.selected_idx:
                selected_row = len(display_items)
            display_items.append((entry.key, idx))

        max_list_rows = max(2, (rows - 2 if rows >= 12 else rows) - 4)
        list_rows = max(
            min(4, max_list_rows), min(max(len(display_items), 1), max_list_rows)
        )
        if selected_row < self.scroll_offset:
            self.scroll_offset = max(0, selected_row - 1)
        elif selected_row >= self.scroll_offset + list_rows:
            self.scroll_offset = selected_row - list_rows + 1

        left_pad = max(0, (cols - box_cols) // 2)
        top_pad = max(0, (rows - (list_rows + 4)) // 2)
        margin, right_col = " " * left_pad, left_pad + box_cols
        vbar = _styled("│", dim=True)

        def _box_line(content: str) -> str:
            return f"{margin}{vbar}{content}\x1b[{right_col}G{vbar}\x1b[K"

        framed = [
            _render_top_border(self.snapshot, margin=margin, inner_cols=inner_cols)
        ]
        for label, entry_idx in display_items[
            self.scroll_offset : self.scroll_offset + list_rows
        ]:
            framed.append(
                _box_line(
                    _styled(_truncate(f" {label}", inner_cols), fg="blue", bold=True)
                    if entry_idx is None
                    else _render_entry_row(
                        entries[entry_idx],
                        inner_cols,
                        selected=(entry_idx == self.selected_idx),
                    )
                )
            )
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


def _run_overlay(remote_control: Callable[..., Any]) -> str:
    handler = _StatusHandler(remote_control)
    _tui_loop.Loop().loop(handler)
    return handler.result_payload


@kitten_ui(allow_remote_control=True, remote_control_password="ls")
def main(_args: list[str]) -> str:
    return _run_overlay(main.remote_control)


@result_handler()
def handle_result(
    _args: list[str], answer: str | None, target_window_id: int, boss: Any
) -> None:
    if not answer:
        return
    try:
        payload = json.loads(answer)
    except ValueError:
        return
    action = payload.get("action")
    try:
        if action == "focus" and payload.get("window_id") is not None:
            boss.set_active_window(
                int(payload["window_id"]), switch_os_window_if_needed=True
            )
        elif action == "attach" and payload.get("hc_id") and payload.get("session"):
            key = parse_session_spec(str(payload["session"]))
            src_win = boss.window_id_map.get(target_window_id) or boss.active_window
            launch_hc_window(
                boss,
                key,
                str(payload["hc_id"]),
                is_task=bool(payload.get("is_task")),
                cwd=str(payload.get("cwd") or "") or None,
                src_win=src_win,
                title=str(payload.get("title") or "") or None,
            )
        elif action == "open" and payload.get("session"):
            open_session_in_new_kitty(boss, parse_session_spec(str(payload["session"])))
        elif action == "rename" and payload.get("session") and payload.get("new_name"):
            rename_session_in_kitty(
                boss,
                parse_session_spec(str(payload["session"])),
                str(payload["new_name"]),
            )
        elif action == "rm" and payload.get("session"):
            delete_session_in_kitty(boss, parse_session_spec(str(payload["session"])))
    except RECOVERABLE_ERRORS as exc:
        boss.show_error("herdr-core (status)", str(exc))
