from __future__ import annotations

from typing import Any

from ..common import (
    HUB_VIEW_INBOX,
    HUB_VIEW_TREE,
    INBOX_SECTIONS,
    StatusEntry,
    StatusSnapshot,
    split_session_display,
    validate_session_name,
)
from .ui import (
    CYAN,
    CYAN_HI,
    DIVIDER,
    GREEN,
    ICON_CHECK,
    ICON_DOT,
    ICON_ERR,
    ICON_INBOX,
    ICON_LAN_OFF,
    ICON_LOCAL,
    ICON_REMOTE,
    ICON_RING,
    OV0,
    OV1,
    RED,
    RED_BG,
    SEL_BG,
    SURFACE1,
    SURFACE2,
    TEXT,
    BodyLine,
    Prompt,
    Seg,
    VisibleRow,
    action_for_entry,
    entry_filter_score,
    fit_segs,
    lr_segs,
    segs_width,
    session_segs,
    state_color,
    state_glyph,
)

_ACTIVE_STATES = frozenset({"blocked", "error", "working", "done"})
_GUTTER_WIDTH = 3


def _mini_progress_segs(
    progress: int, color: str, *, frame: int = 0, animate: bool = False
) -> list[Seg]:
    pct = max(0, min(100, progress))
    full = round((pct / 100.0) * 5)
    out: list[Seg] = [Seg(" ")]
    if full > 0:
        if animate and 0 < pct < 100:
            hi = (frame // 2) % full
            if hi:
                out.append(Seg("━" * hi, color))
            out.append(Seg("━", CYAN_HI, bold=True))
            if hi + 1 < full:
                out.append(Seg("━" * (full - hi - 1), color))
        else:
            out.append(Seg("━" * full, color))
    if full < 5:
        out.append(Seg("━" * (5 - full), SURFACE1))
    out.append(Seg(" "))
    return out


class HubView:
    """Unified split Hub view: upper Tree (machines & sessions), lower compact Agents."""

    def __init__(self) -> None:
        self._collapsed_machines: set[str] = set()

    def reset_view_state(self) -> None:
        self._collapsed_machines.clear()

    def default_index(self, rows: list[VisibleRow], pane: str) -> int:
        if (
            pane == HUB_VIEW_INBOX
            and (
                idx := next(
                    (i for i, r in enumerate(rows) if r.pane == HUB_VIEW_INBOX), None
                )
            )
            is not None
        ):
            return idx
        if (
            idx := next(
                (i for i, r in enumerate(rows) if r.entry.section == "session"), None
            )
        ) is not None:
            return idx
        return 0

    def pane_indices(self, rows: list[VisibleRow], pane: str) -> list[int]:
        return [i for i, r in enumerate(rows) if r.pane == pane]

    @staticmethod
    def _machine_row(
        entry: StatusEntry, count: int, *, collapsed: bool, score: int = 2
    ) -> VisibleRow:
        return VisibleRow(
            entry=entry,
            pane=HUB_VIEW_TREE,
            match_score=score,
            collapsed=collapsed,
            has_children=count > 0,
            child_count=count,
            chevron_cols=(_GUTTER_WIDTH, _GUTTER_WIDTH + 1),
        )

    def build_rows(
        self, snapshot: StatusSnapshot, filter_query: str = ""
    ) -> list[VisibleRow]:
        return [
            *self._build_tree_rows(snapshot, filter_query),
            *self._build_agent_rows(snapshot, filter_query),
        ]

    def _build_tree_rows(
        self, snapshot: StatusSnapshot, filter_query: str
    ) -> list[VisibleRow]:
        query = filter_query.strip()
        machines = [e for e in snapshot.entries if e.section == "machine"]
        sessions = [e for e in snapshot.entries if e.section == "session"]

        by_machine: dict[str, list[StatusEntry]] = {}
        for sess in sessions:
            m_name = split_session_display(sess.session)[0] or "local"
            by_machine.setdefault(m_name, []).append(sess)

        ordered_machines: list[StatusEntry] = list(machines)
        seen_machines = {m.title for m in machines}
        for m_name in by_machine:
            if m_name not in seen_machines:
                ordered_machines.append(
                    StatusEntry(
                        f"machine:{m_name}", "machine", "connected", title=m_name
                    )
                )
        if not ordered_machines and not query:
            ordered_machines.append(
                StatusEntry("machine:local", "machine", "connected", title="local")
            )

        rows: list[VisibleRow] = []
        sess_digit = 0
        for mach in ordered_machines:
            m_name = mach.title or "local"
            m_sessions = by_machine.get(m_name, [])
            if not query:
                collapsed = mach.key in self._collapsed_machines and bool(m_sessions)
                rows.append(
                    self._machine_row(mach, len(m_sessions), collapsed=collapsed)
                )
                if collapsed:
                    continue
                for sess in m_sessions:
                    sess_digit += 1
                    rows.append(
                        VisibleRow(
                            entry=sess,
                            pane=HUB_VIEW_TREE,
                            parent_key=mach.key,
                            digit=sess_digit if sess_digit <= 9 else None,
                        )
                    )
                continue

            m_score = entry_filter_score(mach, query, machine_name=m_name)
            matched_sessions: list[tuple[StatusEntry, int]] = []
            for sess in m_sessions:
                s_score = entry_filter_score(sess, query, machine_name=m_name)
                if not s_score:
                    panes = snapshot.session_panes.get(sess.session) or []
                    s_score = max(
                        (
                            entry_filter_score(p, query, machine_name=m_name)
                            for p in panes
                        ),
                        default=0,
                    )
                if s_score or m_score:
                    matched_sessions.append((sess, max(s_score, m_score)))
            if not m_score and not matched_sessions:
                continue
            rows.append(
                self._machine_row(
                    mach, len(m_sessions), collapsed=False, score=max(m_score, 1)
                )
            )
            for sess, s_score in matched_sessions:
                sess_digit += 1
                rows.append(
                    VisibleRow(
                        entry=sess,
                        pane=HUB_VIEW_TREE,
                        match_score=s_score,
                        parent_key=mach.key,
                        digit=sess_digit if sess_digit <= 9 else None,
                    )
                )
        return rows

    def _build_agent_rows(
        self, snapshot: StatusSnapshot, filter_query: str
    ) -> list[VisibleRow]:
        query = filter_query.strip()
        subs_by_hc: dict[str, list[StatusEntry]] = {}
        for entry in snapshot.entries:
            if entry.section == "osc" and entry.record_id and entry.hc_id:
                subs_by_hc.setdefault(entry.hc_id, []).append(entry)

        rows: list[VisibleRow] = []
        digit = 0
        for entry in snapshot.entries:
            if entry.section not in INBOX_SECTIONS or entry.record_id:
                continue
            subs = subs_by_hc.get(entry.hc_id, ())
            if query:
                score = entry_filter_score(entry, query)
                if not score and subs:
                    score = max((entry_filter_score(s, query) for s in subs), default=0)
                if not score:
                    continue
            else:
                score = 2
            digit += 1
            rows.append(
                VisibleRow(
                    entry=entry,
                    pane=HUB_VIEW_INBOX,
                    match_score=score,
                    digit=digit if digit <= 9 else None,
                    sub_count=len(subs),
                )
            )
        return rows

    def row_animates(self, row: VisibleRow) -> bool:
        e = row.entry
        if e.section == "machine":
            return e.state == "connecting"
        if e.section == "session":
            return any(st == "working" for st, _ in e.status_counts)
        if e.section == "osc":
            return e.state in ("working", "blocked")
        return e.state == "running"

    def render_split_body(
        self,
        rows: list[VisibleRow],
        width: int,
        max_body: int,
        *,
        selected_idx: int,
        focused_pane: str,
        tree_scroll: int,
        agent_scroll: int,
        filtering: bool,
        frame: int = 0,
    ) -> tuple[list[BodyLine], int, int]:
        tree_lines: list[BodyLine] = []
        agent_lines: list[BodyLine] = []
        sel_tree_line: int | None = None
        sel_agent_line: int | None = None

        for idx, row in enumerate(rows):
            is_sel = idx == selected_idx
            if row.pane == HUB_VIEW_TREE:
                if is_sel:
                    sel_tree_line = len(tree_lines)
                tree_lines.append(
                    BodyLine(
                        self._render_tree_row(
                            row,
                            width,
                            selected=is_sel,
                            pane_focused=(focused_pane == HUB_VIEW_TREE),
                            frame=frame,
                        ),
                        row_idx=idx,
                    )
                )
            else:
                if is_sel:
                    sel_agent_line = len(agent_lines)
                agent_lines.append(
                    BodyLine(
                        self._render_agent_row(
                            row,
                            width,
                            selected=is_sel,
                            pane_focused=(focused_pane == HUB_VIEW_INBOX),
                            frame=frame,
                        ),
                        row_idx=idx,
                    )
                )

        if not tree_lines:
            msg = "  No matches" if filtering else "  a  new session"
            tree_lines.append(
                BodyLine(fit_segs([Seg(msg, OV1)], width), section_click=HUB_VIEW_TREE)
            )
        if not agent_lines:
            empty = (
                [Seg("  No matches", OV1)]
                if filtering
                else [Seg("  "), Seg(f"{ICON_CHECK} ", GREEN), Seg("all clear", OV1)]
            )
            agent_lines.append(
                BodyLine(fit_segs(empty, width), section_click=HUB_VIEW_INBOX)
            )

        avail = max(2, max_body - 1)
        t_total, a_total = len(tree_lines), len(agent_lines)
        if t_total + a_total <= avail or t_total <= avail // 2:
            tree_h = t_total
            agent_h = avail - tree_h
        elif a_total <= avail - avail // 2:
            agent_h = a_total
            tree_h = avail - agent_h
        else:
            tree_h = max(2, avail // 2)
            agent_h = avail - tree_h

        new_tree_scroll = self._clamp_scroll(
            tree_scroll, t_total, tree_h, sel_tree_line
        )
        new_agent_scroll = self._clamp_scroll(
            agent_scroll, a_total, agent_h, sel_agent_line
        )

        agents_focused = focused_pane == HUB_VIEW_INBOX
        div_prefix: list[Seg] = [
            Seg(" ─", DIVIDER),
            Seg(
                f" {ICON_INBOX} ", CYAN if agents_focused else OV0, bold=agents_focused
            ),
        ]
        div_fill = max(0, width - segs_width(div_prefix) - 1)
        div_line = BodyLine(
            fit_segs([*div_prefix, Seg("─" * div_fill, DIVIDER)], width),
            section_click=HUB_VIEW_INBOX,
        )

        blank = BodyLine(fit_segs([], width))
        t_page = tree_lines[new_tree_scroll : new_tree_scroll + tree_h]
        a_page = agent_lines[new_agent_scroll : new_agent_scroll + agent_h]
        combined = [*t_page, div_line, *a_page]
        while len(combined) < max_body:
            combined.append(blank)
        return combined[:max_body], new_tree_scroll, new_agent_scroll

    @staticmethod
    def _clamp_scroll(
        scroll: int, total: int, height: int, sel_line: int | None
    ) -> int:
        max_scroll = max(0, total - height)
        scroll = max(0, min(scroll, max_scroll))
        if sel_line is not None:
            if sel_line < scroll:
                scroll = sel_line
            elif sel_line >= scroll + height:
                scroll = min(max_scroll, sel_line - height + 1)
        return scroll

    @staticmethod
    def _gutter_seg(
        *, selected: bool, accent_col: str, digit: int | None, show_digit: bool
    ) -> Seg:
        if selected:
            return Seg(" ▎ ", accent_col, bold=True)
        if show_digit and digit is not None:
            return Seg(f" {digit} ", SURFACE2)
        return Seg("   ")

    def _render_tree_row(
        self,
        row: VisibleRow,
        width: int,
        *,
        selected: bool,
        pane_focused: bool,
        frame: int,
    ) -> str:
        e = row.entry
        bg = SEL_BG if selected else None

        if e.section == "machine":
            bad = e.state in ("unreachable", "needs_login")
            col = state_color(e.state) if e.state != "connected" else OV1
            gutter = self._gutter_seg(
                selected=selected,
                accent_col=col if bad else CYAN,
                digit=None,
                show_digit=False,
            )
            icon = (
                ICON_LAN_OFF
                if e.state == "unreachable"
                else ICON_LOCAL
                if e.title == "local"
                else ICON_REMOTE
            )
            chev = "▸ " if row.collapsed else ("▾ " if row.has_children else "  ")
            left: list[Seg] = [
                gutter,
                Seg(chev, col if bad else (CYAN if selected else OV0)),
                Seg(f"{icon} ", col if bad else OV1),
                Seg(e.title or "local", col if bad else TEXT, bold=True),
            ]
            right: list[Seg] = []
            if bad and e.msg:
                right = [Seg(f" {e.msg} ", RED)]
            elif bad:
                right = [Seg(f" {e.state} ", col)]
            elif row.collapsed and row.child_count:
                right = [Seg(f" {row.child_count} ", OV0)]
            return lr_segs(left, right, width, bg=bg)

        is_open = e.state == "open"
        gutter = self._gutter_seg(
            selected=selected,
            accent_col=CYAN,
            digit=row.digit,
            show_digit=pane_focused,
        )
        short = split_session_display(e.session)[1]
        left = [
            gutter,
            Seg("  "),
            Seg(
                f"{ICON_DOT if is_open else ICON_RING} ", GREEN if is_open else SURFACE2
            ),
            Seg(short, TEXT if is_open else OV1, bold=is_open),
        ]
        right = []
        for st, cnt in e.status_counts:
            if st in _ACTIVE_STATES and cnt > 0:
                sym, scol = state_glyph(st, frame=frame)
                right.extend([Seg(f"{sym} ", scol), Seg(f"{cnt}  ", OV1)])
        return lr_segs(left, right, width, bg=bg)

    def _render_agent_row(
        self,
        row: VisibleRow,
        width: int,
        *,
        selected: bool,
        pane_focused: bool,
        frame: int,
    ) -> str:
        e = row.entry
        bg = SEL_BG if selected else None
        accent_col = state_color(e.state)
        sym, sym_col = state_glyph(e.state, frame=frame)
        gutter = self._gutter_seg(
            selected=selected,
            accent_col=accent_col,
            digit=row.digit,
            show_digit=pane_focused,
        )

        head: list[Seg] = [gutter, Seg(f"{sym} ", sym_col)]
        if e.section == "task":
            if e.session:
                head.extend(session_segs(e.session, muted=not e.is_open))
                if label := e.title or e.hc_id:
                    head.append(Seg(f"  {label}", OV1))
            else:
                head.append(Seg(e.title or e.hc_id, TEXT, bold=True))
        elif e.session:
            head.extend(session_segs(e.session, muted=not e.is_open))
            if e.app:
                head.append(Seg(f"  {e.app}", OV1))
        else:
            head.append(Seg(e.app or e.title or e.hc_id, TEXT, bold=True))

        right: list[Seg] = []
        if e.progress is not None and e.state in ("working", "blocked"):
            right = _mini_progress_segs(
                e.progress, sym_col, frame=frame, animate=(e.state == "working")
            )
        elif e.section == "task" and e.state == "failed" and e.exit_code is not None:
            right = [Seg(f" {ICON_ERR} {e.exit_code} ", RED, bg=RED_BG)]
        elif row.sub_count:
            right = [Seg(f" +{row.sub_count} ", OV0)]
        return lr_segs(head, right, width, bg=bg)

    @staticmethod
    def _machine_for_row(row: VisibleRow | None) -> str | None:
        if row is None:
            return None
        e = row.entry
        if e.section == "machine":
            return None if e.title in ("", "local") else e.title
        if e.section == "session":
            return split_session_display(e.session)[0]
        return None

    def _toggle_machine(self, key: str, host: Any) -> None:
        if key in self._collapsed_machines:
            self._collapsed_machines.discard(key)
        else:
            self._collapsed_machines.add(key)
        host.rebuild_and_draw()

    @staticmethod
    def _open_peek(entry: StatusEntry, host: Any) -> None:
        if not entry.hc_id:
            host.note("no terminal to peek")
            return
        title = (
            f"{entry.session} · {entry.app or entry.title}"
            if entry.session
            else (entry.app or entry.title or entry.hc_id)
        )
        host.run_action(
            {
                "action": "peek_float",
                "hc_id": entry.hc_id,
                "is_task": entry.section == "task",
                "state": entry.state,
                "cwd": entry.cwd,
                "title": title,
            },
            busy_note=f"peeking {entry.session or entry.hc_id}…",
        )

    def on_chevron_click(self, row: VisibleRow, host: Any) -> bool:
        if row.entry.section == "machine" and row.has_children:
            self._toggle_machine(row.entry.key, host)
            return True
        return False

    def on_activate(self, row: VisibleRow, host: Any) -> None:
        e = row.entry
        if e.section == "machine":
            if e.state in ("unreachable", "needs_login") and e.title:
                host.run_action(
                    {"action": "machine_connect", "machine": e.title},
                    ok_note=f"reconnecting {e.title}",
                    busy_note=f"connecting {e.title}…",
                )
            elif row.has_children:
                self._toggle_machine(e.key, host)
            return
        if (action := action_for_entry(e)) is None:
            host.note("no action for item")
            return
        busy = f"attaching {e.hc_id}…" if action["action"] == "attach" else ""
        host.run_action(action, busy_note=busy)

    def on_second_select(self, row: VisibleRow, host: Any) -> None:
        if row.pane == HUB_VIEW_INBOX:
            self._open_peek(row.entry, host)
        else:
            self.on_activate(row, host)

    def on_key(
        self, key: str, row: VisibleRow | None, _snapshot: StatusSnapshot, host: Any
    ) -> bool:
        if row is not None and row.pane == HUB_VIEW_INBOX:
            return self._on_agent_key(key, row, host)
        return self._on_tree_key(key, row, host)

    def _on_agent_key(self, key: str, row: VisibleRow, host: Any) -> bool:
        entry = row.entry
        if key in ("space", "p"):
            self._open_peek(entry, host)
            return True

        if (
            key == "r"
            and entry.section == "task"
            and entry.state in ("failed", "finished")
        ):
            if not entry.title:
                host.note("no command to rerun")
            else:
                host.run_action(
                    {
                        "action": "rerun_task",
                        "hc_id": entry.hc_id,
                        "line": entry.title,
                        "session": entry.session,
                        "cwd": entry.cwd,
                    },
                    ok_note=f"reran {entry.title}",
                    busy_note="rerunning…",
                )
            return True

        if key == "c":
            if not entry.hc_id:
                host.note("select a task or agent")
            elif entry.section == "task" and entry.state in ("finished", "failed"):
                host.note("already finished")
            else:
                host.run_action(
                    {"action": "interrupt", "hc_id": entry.hc_id},
                    ok_note=f"stopped {entry.session or entry.hc_id}",
                    busy_note="stopping…",
                )
            return True

        if key in ("x", "d"):
            if not entry.hc_id:
                return True
            if entry.section == "task" and entry.state in ("finished", "failed"):
                host.run_action(
                    {"action": "rm_terminal", "hc_id": entry.hc_id},
                    ok_note=f"removed {entry.hc_id}",
                    busy_note="removing…",
                )
            else:
                host.confirm_delete(entry)
            return True

        return False

    def _on_tree_key(self, key: str, row: VisibleRow | None, host: Any) -> bool:
        if key == "a":
            machine = self._machine_for_row(row)
            host.open_prompt(
                Prompt(
                    kind="new_session",
                    label=f"New ({machine})" if machine else "New",
                    hint="blank = random · Esc",
                    ctx=machine,
                )
            )
            return True

        if row is None:
            return False
        e = row.entry

        if key == "space":
            if e.section == "machine" and row.has_children:
                self._toggle_machine(e.key, host)
            return True

        if key == "left":
            if e.section == "machine" and row.has_children and not row.collapsed:
                self._toggle_machine(e.key, host)
            elif row.parent_key:
                host.select_key(row.parent_key)
            return True

        if key == "right":
            if e.section == "machine" and row.has_children and row.collapsed:
                self._toggle_machine(e.key, host)
            return True

        if key == "t":
            if e.section == "session" and e.session:
                host.run_action(
                    {"action": "new_pane", "session": e.session, "location": "tab"},
                    busy_note=f"opening tab in {e.session}…",
                )
            else:
                host.note("select a session")
            return True

        if key == "r":
            if e.section == "session" and e.session:
                machine, short = split_session_display(e.session)
                host.open_prompt(
                    Prompt(
                        kind="rename",
                        label="Rename",
                        hint="Enter save · Esc",
                        text=short,
                        ctx=(e.session, machine),
                    )
                )
            elif e.section == "machine" and e.title and e.state != "connected":
                host.run_action(
                    {"action": "machine_connect", "machine": e.title},
                    ok_note=f"reconnecting {e.title}",
                    busy_note=f"connecting {e.title}…",
                )
            else:
                host.note("select a session to rename")
            return True

        if key in ("x", "d"):
            if e.section == "session":
                host.confirm_delete(e)
            return True

        return False

    def submit_prompt(
        self, prompt: Prompt, snapshot: StatusSnapshot, host: Any
    ) -> None:
        raw = prompt.text.strip()
        if prompt.kind == "new_session":
            if not raw:
                spec = (
                    f"{prompt.ctx}:{host.random_name()}"
                    if prompt.ctx
                    else host.random_name()
                )
            else:
                try:
                    name = validate_session_name(raw)
                except ValueError as exc:
                    prompt.error = str(exc)
                    host.draw()
                    return
                spec = f"{prompt.ctx}:{name}" if prompt.ctx else name
            host.close_prompt()
            host.run_action({"action": "open", "session": spec})
            return

        if prompt.kind == "rename":
            old_session, machine = prompt.ctx
            try:
                new_name = validate_session_name(raw)
            except ValueError as exc:
                prompt.error = str(exc)
                host.draw()
                return
            full = f"{machine}:{new_name}" if machine else new_name
            if full == old_session:
                host.cancel_mode()
                return
            existing = {e.session for e in snapshot.entries if e.section == "session"}
            if full in existing:
                prompt.error = f"{full} already exists"
                host.draw()
                return
            host.close_prompt()
            host.run_action(
                {"action": "rename", "session": old_session, "new_name": new_name},
                ok_note=f"renamed to {full}",
                busy_note="renaming…",
            )
            return

        host.cancel_mode()
