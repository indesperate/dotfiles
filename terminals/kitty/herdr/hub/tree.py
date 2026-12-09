from __future__ import annotations

from contextlib import suppress
from typing import Any

from ..common import (
    HUB_VIEW_TREE,
    SessionKey,
    StatusEntry,
    StatusSnapshot,
    parse_session_spec,
    random_session_name,
    split_session_display,
    validate_session_name,
)
from .ui import (
    CYAN,
    GREEN,
    ICON_DOT,
    ICON_LAN_OFF,
    ICON_LOCAL,
    ICON_REMOTE,
    ICON_RING,
    ICON_TAB,
    OV0,
    OV1,
    RED,
    SEL_BG,
    SUB1,
    SURFACE2,
    TEXT,
    YELLOW,
    BodyLine,
    Prompt,
    Seg,
    VisibleRow,
    action_for_entry,
    blend_hex,
    entry_filter_score,
    fit_segs,
    lr_segs,
    spinner,
    state_color,
    state_glyph,
)

_ACTIVE_STATES = frozenset({"blocked", "error", "working", "done"})


class TreeView:
    name = HUB_VIEW_TREE

    def __init__(self) -> None:
        self._collapsed_machines: set[str] = set()

    def reset_view_state(self) -> None:
        self._collapsed_machines.clear()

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
        *,
        parent_key: str,
        digit: int | None = None,
        score: int = 2,
    ) -> VisibleRow:
        return VisibleRow(
            entry=entry, match_score=score, parent_key=parent_key, digit=digit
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

        seen_machines = {m.title for m in machines}
        for m_name in by_machine:
            if m_name not in seen_machines:
                machines.append(
                    StatusEntry(
                        f"machine:{m_name}", "machine", "connected", title=m_name
                    )
                )

        rows: list[VisibleRow] = []
        digit = 0

        def _next_digit() -> int | None:
            nonlocal digit
            if digit >= 9:
                return None
            digit += 1
            return digit

        for m_entry in machines:
            m_sessions = by_machine.get(m_entry.title) or []
            if not query:
                m_col = bool(m_sessions) and (m_entry.key in self._collapsed_machines)
                rows.append(
                    self._machine_row(m_entry, len(m_sessions), collapsed=m_col)
                )
                if not m_col:
                    rows.extend(
                        self._session_row(
                            s_entry, parent_key=m_entry.key, digit=_next_digit()
                        )
                        for s_entry in m_sessions
                    )
                continue

            m_score = entry_filter_score(m_entry, query, machine_name=m_entry.title)
            matched: list[VisibleRow] = []
            for s_entry in m_sessions:
                panes = snapshot.session_panes.get(s_entry.session) or ()
                score = max(
                    (
                        entry_filter_score(s_entry, query, machine_name=m_entry.title),
                        *(
                            entry_filter_score(p, query, machine_name=m_entry.title)
                            for p in panes
                        ),
                    )
                )
                if score:
                    matched.append(
                        self._session_row(
                            s_entry,
                            parent_key=m_entry.key,
                            digit=_next_digit(),
                            score=score,
                        )
                    )

            if matched or m_score:
                rows.append(
                    self._machine_row(
                        m_entry, len(m_sessions), collapsed=False, score=m_score
                    )
                )
                if matched:
                    rows.extend(matched)
                else:
                    rows.extend(
                        self._session_row(
                            s_entry,
                            parent_key=m_entry.key,
                            digit=_next_digit(),
                            score=0,
                        )
                        for s_entry in m_sessions
                    )
        return rows

    def row_animates(self, row: VisibleRow) -> bool:
        e = row.entry
        if e.section == "machine":
            return e.state == "connecting"
        return any(st in ("working", "blocked") for st, _ in e.status_counts)

    def render_body(
        self,
        rows: list[VisibleRow],
        snapshot: StatusSnapshot,
        width: int,
        *,
        selected_idx: int,
        filtering: bool,
        frame: int = 0,
    ) -> list[BodyLine]:
        if not rows:
            msg = (
                "  No matches" if filtering else "  No sessions — press a to create one"
            )
            return [BodyLine(fit_segs([Seg(msg, OV1)], width))]
        return [
            BodyLine(
                self._render_row(
                    row, snapshot, width, selected=(idx == selected_idx), frame=frame
                ),
                row_idx=idx,
            )
            for idx, row in enumerate(rows)
        ]

    def _render_row(
        self,
        row: VisibleRow,
        snapshot: StatusSnapshot,
        width: int,
        *,
        selected: bool,
        frame: int,
    ) -> str:
        e = row.entry
        bg = SEL_BG if selected else None

        if e.section == "machine":
            bad = e.state in ("unreachable", "needs_login")
            col = state_color(e.state) if e.state != "connected" else OV1
            accent = Seg("▎", col if bad else CYAN, bold=True) if selected else Seg(" ")
            icon = (
                ICON_LAN_OFF
                if e.state == "unreachable"
                else ICON_LOCAL
                if e.title == "local"
                else ICON_REMOTE
            )
            chev = ("▸ " if row.collapsed else "▾ ") if row.has_children else "  "
            left: list[Seg] = [
                accent,
                Seg(chev, OV0),
                Seg(f"{icon} ", col),
                Seg(e.title, col if bad else (TEXT if selected else OV1), bold=True),
            ]
            if e.msg and e.state != "connecting":
                msg_fg = (
                    blend_hex(RED, 0.8, bg or "#0a0a10")
                    if e.state == "unreachable"
                    else YELLOW
                )
                left.append(Seg(f"  {e.msg}", msg_fg))
            right: list[Seg] = []
            if e.state == "connecting":
                right.append(Seg(f"{spinner(frame)} ", CYAN))
            elif row.collapsed and row.child_count > 0:
                right.append(Seg(f"{row.child_count} ", OV0))
            return lr_segs(left, right, width, bg=bg)

        is_open = e.state == "open"
        _, sname = split_session_display(e.session)
        accent = Seg("▎", CYAN, bold=True) if selected else Seg(" ")
        d_txt = str(row.digit) if row.digit is not None else " "
        left = [
            accent,
            Seg("  "),
            Seg(f"{d_txt} ", SUB1 if selected else SURFACE2),
            Seg(f"{ICON_DOT if is_open else ICON_RING} ", GREEN if is_open else OV0),
            Seg(sname, TEXT if is_open else OV1, bold=is_open),
        ]
        if active := [(st, c) for st, c in e.status_counts if st in _ACTIVE_STATES]:
            left.append(Seg("  "))
            for idx, (st, cnt) in enumerate(active):
                sym, fg = state_glyph(st, frame=frame)
                left.append(
                    Seg(f"{' ' if idx else ''}{sym}{f' {cnt}' if cnt > 1 else ' '}", fg)
                )
        tabs = snapshot.session_tabs.get(e.session) or ()
        tab_count = len(tabs) if tabs else (1 if e.live_count else 0)
        right = (
            [Seg(f"{ICON_TAB} ", OV0), Seg(f"{tab_count} ", OV0)]
            if tab_count > 0
            else []
        )
        return lr_segs(left, right, width, bg=bg)

    def _set_collapsed(self, row: VisibleRow, *, collapse: bool, host: Any) -> bool:
        e = row.entry
        if e.section != "machine" or not row.has_children:
            return False
        (
            self._collapsed_machines.add
            if collapse
            else self._collapsed_machines.discard
        )(e.key)
        host.rebuild_and_draw(preserve_key=e.key)
        return True

    def on_chevron_click(self, row: VisibleRow, host: Any) -> bool:
        return self._set_collapsed(row, collapse=not row.collapsed, host=host)

    def _prompt_new_session(self, machine: str | None, host: Any) -> None:
        host.open_prompt(
            Prompt(
                kind="new_session",
                label=f"New ({machine or 'local'})",
                hint="Enter create · Esc",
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
            else ""
        )
        host.run_action(action, busy_note=busy)

    def on_key(
        self, key: str, row: VisibleRow | None, snapshot: StatusSnapshot, host: Any
    ) -> bool:
        entry = row.entry if row is not None else None
        if key == "space":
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
        if key == "t":
            if entry is None or not entry.session:
                host.note("select a session for new tab")
            else:
                host.run_action(
                    {"action": "new_pane", "session": entry.session, "location": "tab"},
                    busy_note=f"new tab in {entry.session}…",
                )
            return True
        if key == "r":
            if entry is not None and entry.section == "machine":
                if entry.state != "connected":
                    host.run_action(
                        {"action": "machine_connect", "machine": entry.title},
                        ok_note=f"{entry.title}: connecting",
                        busy_note=f"connecting {entry.title}…",
                    )
                return True
            if entry is not None and entry.session:
                with suppress(ValueError):
                    k = parse_session_spec(entry.session)
                    host.open_prompt(
                        Prompt(
                            "rename_session",
                            "Rename session",
                            "Enter save · Esc",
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
            if entry is not None and entry.section == "session":
                host.confirm_delete(entry)
            return True
        return False

    def submit_prompt(
        self, prompt: Prompt, snapshot: StatusSnapshot, host: Any
    ) -> None:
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
