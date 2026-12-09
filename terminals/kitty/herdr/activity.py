from __future__ import annotations

from typing import Any

from .common import (
    ACTIVITY_SECTIONS,
    HUB_VIEW_ACTIVITY,
    OSC_UNSEEN_STATES,
    StatusSnapshot,
)
from .tui import (
    ICON_ACTIVITY,
    ICON_LOCAL,
    ICON_REMOTE,
    Prompt,
    Seg,
    VisibleRow,
    action_for_entry,
    entry_filter_score,
    is_task_entry,
    osc_style,
    pulse_bright,
    render_row_aligned,
    render_top_border,
    styled,
    task_style,
    wcswidth,
)


def _session_pill(session: str, *, is_open: bool) -> Seg | None:
    if not session:
        return None
    icon = ICON_REMOTE if ":" in session else ICON_LOCAL
    return Seg(f"{icon} {session}", "cyan" if is_open else "gray", dim=not is_open)


def _progress_segs(
    progress: int, color: str, *, frame: int = 0, animate: bool = False
) -> list[Seg]:
    pct = max(0, min(100, progress))
    scaled = (pct / 100.0) * 5
    full = int(scaled)
    has_half = full < 5 and (scaled - full) >= 0.25
    on = "━" * full + ("╺" if has_half else "")
    off = "─" * max(0, 5 - full - int(has_half))
    out: list[Seg] = [Seg("  ")]
    if on and animate and 0 < pct < 100:
        hi = (frame // 2) % len(on)
        if hi:
            out.append(Seg(on[:hi], color))
        out.append(Seg(on[hi], color, bold=True))
        if hi + 1 < len(on):
            out.append(Seg(on[hi + 1 :], color))
    elif on:
        out.append(Seg(on, color))
    if off:
        out.append(Seg(off, "gray", dim=True))
    out.append(Seg(f" {pct}%", color))
    return out


class ActivityView:
    name = HUB_VIEW_ACTIVITY
    hint_text = "Enter focus · / filter · m seen · c interrupt · x kill · Esc hide"

    def reset_view_state(self) -> None:
        return None

    def empty_message(self, *, filtering: bool) -> str:
        return "  No matches" if filtering else "  No active agents or tasks"

    @staticmethod
    def _counts(snapshot: StatusSnapshot) -> tuple[int, bool]:
        act = [e for e in snapshot.entries if e.section in ACTIVITY_SECTIONS]
        urgent = any(e.group == "NEEDS ATTENTION" and not e.seen for e in act)
        return len(act), urgent

    def border_animates(self, snapshot: StatusSnapshot) -> bool:
        return self._counts(snapshot)[1]

    def top_border(
        self, snapshot: StatusSnapshot, *, inner_cols: int, frame: int = 0
    ) -> str:
        count, urgent = self._counts(snapshot)
        text = f"activity · {count}" if count else "activity"
        if not urgent or wcswidth(f" {ICON_ACTIVITY} {text} ") > max(1, inner_cols - 2):
            return render_top_border(
                inner_cols=inner_cols,
                label=f"{ICON_ACTIVITY} {text}",
                color="yellow" if urgent else "cyan",
            )
        avail = max(0, inner_cols - wcswidth(f" {ICON_ACTIVITY} {text} "))
        left_fill = avail // 2
        bright = pulse_bright(frame)
        return (
            styled(f"╭{'─' * left_fill}", dim=True)
            + styled(f" {ICON_ACTIVITY}", fg="yellow", bold=bright, dim=not bright)
            + styled(f" {text} ", fg="yellow", bold=True)
            + styled(f"{'─' * (avail - left_fill)}╮", dim=True)
        )

    def default_index(self, _rows: list[VisibleRow]) -> int:
        return 0

    def build_rows(
        self, snapshot: StatusSnapshot, filter_query: str = ""
    ) -> list[VisibleRow]:
        query = filter_query.strip()
        return [
            VisibleRow(entry=e, match_score=sc)
            for e in snapshot.entries
            if e.section in ACTIVITY_SECTIONS
            and (sc := entry_filter_score(e, query) if query else 2)
        ]

    def row_animates(self, row: VisibleRow) -> bool:
        e = row.entry
        return (
            (not e.seen) and e.state in ("working", "blocked")
            if e.section == "osc"
            else e.state == "running"
        )

    def render_row(
        self, row: VisibleRow, cols: int, *, selected: bool, frame: int = 0
    ) -> str:
        e = row.entry
        if e.section != "osc":
            sym, color, bold = task_style(e.state, frame=frame)
            left = [Seg(" "), Seg(f"{sym} ", color, bold=bold), Seg(e.title or e.hc_id)]
            right: list[Seg] = []
            if e.state == "failed":
                right.append(Seg(f"exit {e.exit_code}", "red", bold=True))
            if pill := _session_pill(e.session, is_open=e.is_open):
                if right:
                    right.append(Seg("  "))
                right.append(pill)
            return render_row_aligned(left, right, cols=cols, selected=selected)

        sym, color, bold = (
            osc_style("seen") if e.seen else osc_style(e.state, frame=frame)
        )
        indent = "  " * (e.record_id.count("/") + 1) + "└ " if e.record_id else ""
        left = [Seg(" " + indent, "gray", dim=True), Seg(f"{sym} ", color, bold=bold)]
        if e.record_id:
            primary, detail = e.record_id.rsplit("/", 1)[-1], e.msg or e.title
        elif e.app:
            primary, detail = e.app, e.msg or e.title or e.tab_title
        else:
            primary, detail = e.title or e.tab_title or e.hc_id, e.msg

        if primary:
            left.append(
                Seg(
                    primary,
                    "gray" if e.seen else "",
                    bold=not e.seen and not e.record_id,
                    dim=e.seen,
                )
            )
        if not e.seen:
            if e.state == "blocked" and e.kind:
                left.append(Seg(f"  ({e.kind})", "yellow", bold=True))
            elif e.state in ("working", "blocked") and e.progress is not None:
                left.extend(
                    _progress_segs(
                        e.progress, color, frame=frame, animate=(e.state == "working")
                    )
                )
        if detail and detail != primary:
            left.append(Seg("  " + detail, "gray", dim=e.seen))

        pill = None if e.record_id else _session_pill(e.session, is_open=e.is_open)
        return render_row_aligned(
            left, [pill] if pill else [], cols=cols, selected=selected
        )

    def on_chevron_click(self, _row: VisibleRow, _host: Any) -> bool:
        return False

    def on_activate(self, row: VisibleRow, host: Any) -> None:
        if (action := action_for_entry(row.entry)) is None:
            host.note("no action for item")
            return
        busy = f"attaching {row.entry.hc_id}…" if action["action"] == "attach" else ""
        host.run_action(action, busy_note=busy)

    def on_key(
        self, key: str, row: VisibleRow | None, _snapshot: StatusSnapshot, host: Any
    ) -> bool:
        entry = row.entry if row is not None else None
        if key == "m":
            if entry is None or entry.section != "osc" or not entry.hc_id:
                host.note("select an agent alert to mark seen")
            elif entry.seen:
                host.note("already seen")
            elif entry.state not in OSC_UNSEEN_STATES:
                host.note("only done/error alerts can be marked seen")
            else:
                host.run_action(
                    {
                        "action": "mark_seen",
                        "hc_id": entry.hc_id,
                        "window_id": entry.window_id,
                    },
                    ok_note="marked seen",
                    busy_note="marking seen…",
                )
            return True
        if key == "c":
            if entry is None or not entry.hc_id:
                host.note("select a task or agent")
            elif is_task_entry(entry) and entry.state in ("finished", "failed"):
                host.note(f"{entry.hc_id} already finished")
            else:
                host.run_action(
                    {"action": "interrupt", "hc_id": entry.hc_id},
                    ok_note=f"interrupted {entry.hc_id}",
                    busy_note=f"interrupting {entry.hc_id}…",
                )
            return True
        if key in ("x", "d"):
            if entry is None or not entry.hc_id:
                return True
            if is_task_entry(entry) and entry.state in ("finished", "failed"):
                host.run_action(
                    {"action": "rm_terminal", "hc_id": entry.hc_id},
                    ok_note=f"removed {entry.hc_id}",
                    busy_note=f"removing {entry.hc_id}…",
                )
            else:
                host.confirm_delete(entry)
            return True
        return False

    def submit_prompt(
        self, _prompt: Prompt, _snapshot: StatusSnapshot, host: Any
    ) -> None:
        host.cancel_mode()
