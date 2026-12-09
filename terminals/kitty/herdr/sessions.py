from __future__ import annotations

from contextlib import suppress
from typing import Any

from .common import (
    HUB_VIEW_SESSIONS,
    SessionKey,
    StatusEntry,
    StatusSnapshot,
    parse_machine_add_spec,
    parse_session_spec,
    random_session_name,
    short_cwd,
    split_session_display,
    validate_session_name,
)
from .tui import (
    ICON_LOCAL,
    ICON_REMOTE,
    ICON_TERM,
    Prompt,
    Seg,
    VisibleRow,
    action_for_entry,
    entry_filter_score,
    is_task_entry,
    osc_style,
    program_icon,
    render_row_aligned,
    render_top_border,
    spinner,
    task_style,
)

_MACHINE_COLOR: dict[str, tuple[str, bool]] = {
    "connected": ("green", False),
    "connecting": ("cyan", False),
    "needs_login": ("yellow", True),
    "unreachable": ("red", True),
}
_ACTIVE_STATES = frozenset({"blocked", "error", "working", "done"})


class SessionsView:
    name = HUB_VIEW_SESSIONS
    hint_text = "Enter open · Space fold · / filter · a new · M machine · r rename · D detach · x del"

    def __init__(self) -> None:
        self._collapsed_machines: set[str] = set()
        self._expanded_sessions: set[str] = set()

    def reset_view_state(self) -> None:
        self._collapsed_machines.clear()
        self._expanded_sessions.clear()

    def empty_message(self, *, filtering: bool) -> str:
        return "  No matches" if filtering else "  No sessions — press a to create one"

    def top_border(
        self, _snapshot: StatusSnapshot, *, inner_cols: int, frame: int = 0
    ) -> str:
        del frame
        return render_top_border(
            inner_cols=inner_cols, label=f"{ICON_TERM} sessions", color="cyan"
        )

    def border_animates(self, _snapshot: StatusSnapshot) -> bool:
        return False

    def default_index(self, rows: list[VisibleRow]) -> int:
        return next(
            (idx for idx, row in enumerate(rows) if row.entry.section == "session"), 0
        )

    @staticmethod
    def _machine_row(
        entry: StatusEntry, count: int, *, collapsed: bool, score: int = 2
    ) -> VisibleRow:
        return VisibleRow(
            entry=entry,
            match_score=score,
            collapsed=collapsed,
            has_children=bool(count),
            child_count=count,
            chevron_cols=(1, 3) if count else None,
        )

    @staticmethod
    def _session_row(
        entry: StatusEntry,
        count: int,
        *,
        parent_key: str,
        collapsed: bool,
        score: int = 2,
    ) -> VisibleRow:
        return VisibleRow(
            entry=entry,
            match_score=score,
            collapsed=collapsed,
            has_children=bool(count),
            child_count=count,
            parent_key=parent_key,
            chevron_cols=(3, 5) if count else None,
        )

    def build_rows(
        self, snapshot: StatusSnapshot, filter_query: str = ""
    ) -> list[VisibleRow]:
        query = filter_query.strip()
        machines: list[StatusEntry] = []
        by_machine: dict[str, list[StatusEntry]] = {}
        for entry in snapshot.entries:
            if entry.section == "machine":
                machines.append(entry)
            elif entry.section == "session":
                m_name = split_session_display(entry.session)[0] or "local"
                by_machine.setdefault(m_name, []).append(entry)
        seen = {m.title for m in machines}
        for m_name in by_machine:
            if m_name not in seen:
                machines.append(
                    StatusEntry(
                        f"machine:{m_name}", "machine", "connected", title=m_name
                    )
                )

        rows: list[VisibleRow] = []
        for m_entry in machines:
            m_sessions = by_machine.get(m_entry.title) or []
            if not query:
                m_col = bool(m_sessions) and (m_entry.key in self._collapsed_machines)
                rows.append(
                    self._machine_row(m_entry, len(m_sessions), collapsed=m_col)
                )
                if m_col:
                    continue
                for s_entry in m_sessions:
                    panes = snapshot.session_panes.get(s_entry.session) or []
                    expanded = bool(panes) and (s_entry.key in self._expanded_sessions)
                    rows.append(
                        self._session_row(
                            s_entry,
                            len(panes),
                            parent_key=m_entry.key,
                            collapsed=bool(panes) and not expanded,
                        )
                    )
                    if expanded:
                        rows.extend(
                            VisibleRow(p, parent_key=s_entry.key) for p in panes
                        )
                continue

            m_score = entry_filter_score(m_entry, query, machine_name=m_entry.title)
            children: list[VisibleRow] = []
            for s_entry in m_sessions:
                panes = snapshot.session_panes.get(s_entry.session) or []
                s_score = entry_filter_score(s_entry, query, machine_name=m_entry.title)
                matched = [
                    (p, sc)
                    for p in panes
                    if (sc := entry_filter_score(p, query, machine_name=m_entry.title))
                ]
                if not matched and not s_score:
                    continue
                show_panes = bool(matched) or (
                    bool(panes) and s_entry.key in self._expanded_sessions
                )
                children.append(
                    self._session_row(
                        s_entry,
                        len(panes),
                        parent_key=m_entry.key,
                        collapsed=bool(panes) and not show_panes,
                        score=s_score,
                    )
                )
                if matched:
                    children.extend(
                        VisibleRow(p, match_score=sc, parent_key=s_entry.key)
                        for p, sc in matched
                    )
                elif show_panes:
                    children.extend(
                        VisibleRow(p, match_score=0, parent_key=s_entry.key)
                        for p in panes
                    )

            if children or m_score:
                rows.append(
                    self._machine_row(
                        m_entry, len(m_sessions), collapsed=False, score=m_score
                    )
                )
                if children:
                    rows.extend(children)
                else:
                    for s_entry in m_sessions:
                        panes = snapshot.session_panes.get(s_entry.session) or []
                        rows.append(
                            self._session_row(
                                s_entry,
                                len(panes),
                                parent_key=m_entry.key,
                                collapsed=bool(panes),
                                score=0,
                            )
                        )
        return rows

    def row_animates(self, row: VisibleRow) -> bool:
        e = row.entry
        if e.section == "machine":
            return e.state == "connecting"
        if e.section == "session":
            return any(st in ("working", "blocked") for st, _ in e.status_counts)
        return (e.kind == "task" and e.state == "running") or e.state in (
            "working",
            "blocked",
        )

    def render_row(
        self, row: VisibleRow, cols: int, *, selected: bool, frame: int = 0
    ) -> str:
        e = row.entry
        if e.section == "machine":
            color, bold = _MACHINE_COLOR.get(e.state, ("gray", False))
            icon = ICON_LOCAL if e.title == "local" else ICON_REMOTE
            chev = ("▸ " if row.collapsed else "▾ ") if row.has_children else "  "
            left = [
                Seg(" "),
                Seg(chev, "gray"),
                Seg(f"{icon} {e.title}", color, bold=bold),
            ]
            right: list[Seg] = []
            if e.state == "connecting":
                right.append(Seg(f"{spinner(frame)} {e.msg or 'connecting'}", "cyan"))
            elif e.msg:
                mcol = (
                    "red"
                    if e.state == "unreachable"
                    else "yellow"
                    if e.state == "needs_login"
                    else "gray"
                )
                right.append(Seg(e.msg, mcol))
            elif row.collapsed:
                unit = "session" if row.child_count == 1 else "sessions"
                right.append(Seg(f"{row.child_count} {unit}", "gray", dim=True))
            elif e.state == "connected" and not row.has_children:
                right.append(Seg("no sessions", "gray", dim=True))
            return render_row_aligned(left, right, cols=cols, selected=selected)

        if e.section == "session":
            is_open = e.state == "open"
            _, sname = split_session_display(e.session)
            chev = ("▸ " if row.collapsed else "▾ ") if row.has_children else "  "
            left = [
                Seg("   "),
                Seg(chev, "gray", dim=True),
                Seg(sname, "" if is_open else "gray", bold=is_open),
            ]
            active = [(st, cnt) for st, cnt in e.status_counts if st in _ACTIVE_STATES]
            if active:
                left.append(Seg("  "))
                for idx, (st, cnt) in enumerate(active):
                    sym, fg, bold = osc_style(st, frame=frame)
                    left.append(
                        Seg(
                            f"{' ' if idx else ''}{sym}{cnt if cnt > 1 else ''}",
                            fg,
                            bold=bold,
                        )
                    )
            if not is_open:
                left.append(Seg("  detached", "gray", dim=True))
            elif e.title == "empty":
                left.append(Seg("  empty", "gray", dim=True))

            right = []
            if short_dir := short_cwd(e.cwd):
                right.append(Seg(short_dir, "gray", dim=True))
            if row.collapsed and row.child_count > 0:
                right.append(
                    Seg(f"{'  ' if right else ''}{row.child_count}p", "gray", dim=True)
                )
            return render_row_aligned(left, right, cols=cols, selected=selected)

        if e.kind == "task" and e.state in ("failed", "running", "finished"):
            sym, color, bold = task_style(e.state, frame=frame)
        elif e.state in _ACTIVE_STATES:
            sym, color, bold = osc_style(e.state, frame=frame)
        else:
            sym, pcol = program_icon(e.app, e.title)
            color, bold = (pcol if e.is_open else "gray"), False
        left = [
            Seg("     "),
            Seg(f"{sym} ", color, bold=bold),
            Seg(e.title or e.hc_id, "" if (e.is_open or e.kind == "task") else "gray"),
        ]
        right = (
            [Seg(f"exit {e.exit_code}", "red", bold=True)]
            if e.kind == "task" and e.state == "failed"
            else []
        )
        return render_row_aligned(left, right, cols=cols, selected=selected)

    def _set_collapsed(self, row: VisibleRow, *, collapse: bool, host: Any) -> bool:
        e = row.entry
        if not row.has_children:
            return False
        if e.section == "machine":
            (
                self._collapsed_machines.add
                if collapse
                else self._collapsed_machines.discard
            )(e.key)
        elif e.section == "session":
            (
                self._expanded_sessions.discard
                if collapse
                else self._expanded_sessions.add
            )(e.key)
        else:
            return False
        host.rebuild_and_draw(preserve_key=e.key)
        return True

    def on_chevron_click(self, row: VisibleRow, host: Any) -> bool:
        return self._set_collapsed(row, collapse=not row.collapsed, host=host)

    def _prompt_new_session(self, machine: str | None, host: Any) -> None:
        host.open_prompt(
            Prompt(
                kind="new_session",
                label=f"New ({machine or 'local'})",
                hint="Enter create · Esc cancel",
                text=random_session_name(),
                prefix=f"{machine}:" if machine else "",
                ctx=machine,
            )
        )

    def on_activate(self, row: VisibleRow, host: Any) -> None:
        e = row.entry
        if e.section == "machine":
            if e.state == "connected":
                self._prompt_new_session(None if e.title == "local" else e.title, host)
            else:
                host.run_action(
                    {"action": "machine_connect", "machine": e.title},
                    ok_note=f"{e.title}: connecting",
                    busy_note=f"connecting {e.title}…",
                )
            return
        if (action := action_for_entry(e)) is None:
            host.note("no action for item")
            return
        busy = (
            f"opening {e.session}…"
            if action["action"] == "open" and e.state != "open"
            else f"attaching {e.hc_id}…"
            if action["action"] == "attach"
            else ""
        )
        host.run_action(action, busy_note=busy)

    def on_key(
        self, key: str, row: VisibleRow | None, snapshot: StatusSnapshot, host: Any
    ) -> bool:
        entry = row.entry if row is not None else None
        if key in ("space", "tab"):
            return (
                self._set_collapsed(row, collapse=not row.collapsed, host=host)
                if row is not None and row.has_children
                else True
            )
        if key in ("l", "right"):
            if row is not None and row.has_children:
                if row.collapsed:
                    self._set_collapsed(row, collapse=False, host=host)
                else:
                    host.move(1)
            return True
        if key in ("h", "left"):
            if row is not None:
                if row.has_children and not row.collapsed:
                    self._set_collapsed(row, collapse=True, host=host)
                elif row.parent_key and host.select_key(row.parent_key):
                    host.redraw()
            return True
        if key == "a":
            if entry is not None and entry.section == "machine":
                if entry.state != "connected":
                    host.note(f"{entry.title}: {entry.state}")
                else:
                    self._prompt_new_session(
                        None if entry.title == "local" else entry.title, host
                    )
            else:
                machine = (
                    split_session_display(entry.session)[0]
                    if entry is not None and entry.session
                    else None
                )
                self._prompt_new_session(machine, host)
            return True
        if key == "M":
            host.open_prompt(
                Prompt(
                    "new_machine",
                    "Add machine",
                    "user@host or --name <n> --via <cmd> · Esc",
                )
            )
            return True
        if key == "r":
            if entry is not None and entry.session:
                with suppress(ValueError):
                    k = parse_session_spec(entry.session)
                    host.open_prompt(
                        Prompt(
                            "rename_session",
                            "Rename session",
                            "Enter save · Esc cancel",
                            text=k.name,
                            prefix=f"{k.machine}:" if k.machine else "",
                            ctx=k,
                        )
                    )
            return True
        if key == "D":
            if entry is None or not entry.session:
                host.note("select an open session to detach")
            elif not any(
                e.section == "session"
                and e.session == entry.session
                and e.state == "open"
                for e in snapshot.entries
            ):
                host.note(f"{entry.session} is already detached")
            else:
                host.run_action(
                    {"action": "detach", "session": entry.session},
                    ok_note=f"detached {entry.session}",
                    busy_note=f"detaching {entry.session}…",
                )
            return True
        if key in ("x", "d"):
            if entry is None:
                return True
            if entry.section == "machine" and entry.title == "local":
                host.note("local machine cannot be removed")
            elif (
                is_task_entry(entry)
                and entry.state in ("finished", "failed")
                and entry.hc_id
            ):
                host.run_action(
                    {"action": "rm_terminal", "hc_id": entry.hc_id},
                    ok_note=f"removed {entry.hc_id}",
                    busy_note=f"removing {entry.hc_id}…",
                )
            elif entry.section in ("machine", "session") or (
                entry.section == "pane" and entry.hc_id
            ):
                host.confirm_delete(entry)
            return True
        return False

    def submit_prompt(
        self, prompt: Prompt, snapshot: StatusSnapshot, host: Any
    ) -> None:
        if prompt.kind == "new_machine":
            try:
                parse_machine_add_spec(prompt.text)
            except ValueError as exc:
                host.fail_prompt(str(exc))
                return
            host.close_prompt()
            host.run_action(
                {"action": "machine_add", "spec": prompt.text.strip()},
                ok_note="machine added",
                busy_note="adding machine…",
            )
            return
        try:
            name = validate_session_name(prompt.text)
        except ValueError as exc:
            host.fail_prompt(str(exc))
            return
        if prompt.kind == "new_session":
            key = SessionKey(prompt.ctx, name)
            host.close_prompt()
            host.run_action(
                {"action": "open", "session": key.display},
                busy_note=f"opening {key.display}…",
            )
            return
        old_key: SessionKey = prompt.ctx
        new_key = SessionKey(old_key.machine, name)
        if new_key == old_key:
            host.cancel_mode()
            return
        if any(
            e.section == "session" and e.session == new_key.display
            for e in snapshot.entries
        ):
            host.fail_prompt(f"Session {new_key.display!r} already exists.")
            return
        host.close_prompt()
        host.run_action(
            {"action": "rename", "session": old_key.display, "new_name": new_key.name},
            ok_note=f"renamed to {new_key.display}",
            busy_note=f"renaming {old_key.display}…",
        )
