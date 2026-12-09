from __future__ import annotations

from typing import Any

from ..common import (
    HUB_VIEW_INBOX,
    INBOX_SECTIONS,
    OSC_UNSEEN_STATES,
    StatusEntry,
    StatusSnapshot,
)
from .peek import blocked_reply_text
from .ui import (
    CYAN_HI,
    DIVIDER,
    GREEN,
    ICON_CHECK,
    ICON_CMD,
    ICON_ERR,
    ICON_EYE,
    ICON_HOURGLASS,
    ICON_QUESTION,
    OV0,
    OV1,
    RED,
    RED_BG,
    SEL_BG,
    SUB0,
    SUB1,
    SURFACE1,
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
    is_needs_you,
    lr_segs,
    session_segs,
    state_color,
    state_glyph,
)

_KIND_ICONS: dict[str, tuple[str, str]] = {
    "permission": (ICON_CMD, YELLOW),
    "command": (ICON_CMD, YELLOW),
    "bash": (ICON_CMD, YELLOW),
    "tool": (ICON_CMD, YELLOW),
    "question": (ICON_QUESTION, YELLOW),
    "input": (ICON_QUESTION, YELLOW),
    "auth": (ICON_QUESTION, YELLOW),
}


def _detail_icon(entry: StatusEntry) -> tuple[str, str] | None:
    if entry.kind and (spec := _KIND_ICONS.get(entry.kind.lower())):
        return spec
    if entry.state == "error":
        return (ICON_HOURGLASS, RED)
    if entry.state == "blocked":
        return (ICON_CMD, YELLOW)
    return None


def _progress_segs(
    progress: int, color: str, *, frame: int = 0, animate: bool = False
) -> list[Seg]:
    pct = max(0, min(100, progress))
    full = round((pct / 100.0) * 6)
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
    if full < 6:
        out.append(Seg("━" * (6 - full), SURFACE1))
    out.append(Seg(" "))
    return out


class InboxView:
    name = HUB_VIEW_INBOX

    def __init__(self) -> None:
        self._show_quiet = False

    def reset_view_state(self) -> None:
        self._show_quiet = False

    def default_index(self, _rows: list[VisibleRow]) -> int:
        return 0

    def build_rows(
        self, snapshot: StatusSnapshot, filter_query: str = ""
    ) -> list[VisibleRow]:
        query = filter_query.strip()
        show_seen = self._show_quiet or bool(query)
        raw_rows: list[tuple[StatusEntry, int]] = []
        for entry in snapshot.entries:
            if entry.section not in INBOX_SECTIONS:
                continue
            if entry.seen and not show_seen:
                continue
            score = entry_filter_score(entry, query) if query else 2
            if score:
                raw_rows.append((entry, score))

        rows: list[VisibleRow] = []
        digit = 0
        for idx, (entry, score) in enumerate(raw_rows):
            is_sub = bool(entry.record_id)
            next_same = (
                idx + 1 < len(raw_rows)
                and bool(raw_rows[idx + 1][0].record_id)
                and raw_rows[idx + 1][0].hc_id == entry.hc_id
            )
            row_digit: int | None = None
            if not is_sub and digit < 9:
                digit += 1
                row_digit = digit
            rows.append(
                VisibleRow(
                    entry=entry,
                    match_score=score,
                    digit=row_digit,
                    is_last_child=is_sub and not next_same,
                )
            )
        return rows

    def quiet_count(self, snapshot: StatusSnapshot) -> int:
        if self._show_quiet:
            return 0
        return sum(
            1
            for e in snapshot.entries
            if e.section in INBOX_SECTIONS and not e.record_id and e.seen
        )

    def row_animates(self, row: VisibleRow) -> bool:
        e = row.entry
        return (
            (not e.seen) and e.state in ("working", "blocked")
            if e.section == "osc"
            else e.state == "running"
        )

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
        lines: list[BodyLine] = []
        if not rows:
            empty = (
                [Seg("  No matches", OV1)]
                if filtering
                else [Seg("  "), Seg(f"{ICON_CHECK} ", GREEN), Seg("all clear", OV1)]
            )
            lines.append(BodyLine(fit_segs(empty, width)))
        else:
            seen_urgent = False
            added_div = False
            for idx, row in enumerate(rows):
                if is_needs_you(row.entry):
                    seen_urgent = True
                elif seen_urgent and not added_div:
                    added_div = True
                    lines.append(
                        BodyLine(
                            fit_segs(
                                [Seg(" "), Seg("╌" * max(1, width - 2), DIVIDER)], width
                            )
                        )
                    )
                lines.extend(
                    self._render_row(
                        row, idx, width, selected=(idx == selected_idx), frame=frame
                    )
                )

        if not filtering and (quiet := self.quiet_count(snapshot)):
            lines.append(
                BodyLine(
                    fit_segs(
                        [Seg("   "), Seg(f"{ICON_EYE} ", OV0), Seg(str(quiet), OV0)],
                        width,
                    )
                )
            )
        return lines

    def _render_row(
        self,
        row: VisibleRow,
        row_idx: int,
        width: int,
        *,
        selected: bool,
        frame: int,
    ) -> list[BodyLine]:
        e = row.entry
        bg = SEL_BG if selected else None
        accent_col = state_color(e.state, seen=e.seen)
        accent = Seg("▎", accent_col, bold=True) if selected else Seg(" ")
        sym, sym_col = state_glyph(e.state, seen=e.seen, frame=frame)

        if e.record_id:
            segs = [
                accent,
                Seg("     "),
                Seg("╰ " if row.is_last_child else "├ ", SURFACE2),
                Seg(f"{sym} ", sym_col),
                Seg(e.record_id.rsplit("/", 1)[-1], SUB1),
            ]
            if detail := e.msg or e.title:
                segs.append(Seg(f"  {detail}", OV0))
            return [BodyLine(fit_segs(segs, width, bg=bg), row_idx=row_idx)]

        d_txt = str(row.digit) if row.digit is not None else " "
        head: list[Seg] = [
            accent,
            Seg(f"{d_txt} ", SUB1 if selected else SURFACE2),
            Seg(f"{sym} ", sym_col),
        ]
        if e.session:
            head.extend(session_segs(e.session, muted=e.seen or not e.is_open))
            if e.app:
                head.append(Seg(f"  {e.app}", OV0 if e.seen else OV1))
        else:
            head.append(
                Seg(
                    e.app or e.title or e.hc_id,
                    OV0 if e.seen else TEXT,
                    bold=not e.seen,
                )
            )

        right = (
            _progress_segs(
                e.progress, sym_col, frame=frame, animate=(e.state == "working")
            )
            if (
                not e.seen
                and e.progress is not None
                and e.state in ("working", "blocked")
            )
            else []
        )
        detail = self._entry_detail(e)

        if is_needs_you(e):
            out = [BodyLine(lr_segs(head, right, width, bg=bg), row_idx=row_idx)]
            if detail:
                sub_segs: list[Seg] = [accent, Seg("    ")]
                if kind_spec := _detail_icon(e):
                    sub_segs.append(Seg(f"{kind_spec[0]} ", kind_spec[1]))
                sub_segs.append(
                    Seg(detail, blend_hex(accent_col, 0.88, bg or "#0a0a10"))
                )
                out.append(BodyLine(fit_segs(sub_segs, width, bg=bg), row_idx=row_idx))
            return out

        if detail:
            det_fg = (
                OV0 if e.seen else (OV1 if e.state in ("done", "finished") else SUB0)
            )
            head.append(Seg(f"  {detail}", det_fg))
        if e.section == "task" and e.state == "failed" and e.exit_code is not None:
            head.extend([Seg("  "), Seg(f" {ICON_ERR} {e.exit_code} ", RED, bg=RED_BG)])
        return [BodyLine(lr_segs(head, right, width, bg=bg), row_idx=row_idx)]

    @staticmethod
    def _entry_detail(e: StatusEntry) -> str:
        if e.section == "task":
            return e.title or e.hc_id
        text = e.msg or e.title or e.tab_title
        return "" if text in (e.session, e.app) else text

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
        if key == "M":
            self._show_quiet = not self._show_quiet
            host.rebuild_and_draw()
            return True
        if row is None:
            return False
        entry = row.entry

        if (
            key in ("y", "a", "n")
            and entry.section == "osc"
            and entry.state == "blocked"
        ):
            reply = blocked_reply_text(entry, host.peek_lines_for(entry.hc_id), key)
            if reply is None or entry.window_id is None:
                self.on_activate(row, host)
                return True
            ok_icon = ICON_ERR if key == "n" else ICON_CHECK
            host.run_action(
                {"action": "send_text", "window_id": entry.window_id, "text": reply},
                ok_note=f"{ok_icon} {entry.session or entry.app}",
            )
            return True

        if key == "i":
            if entry.window_id is None:
                host.note("attach pane first to send input")
            else:
                host.open_prompt(
                    Prompt(
                        kind="send_msg",
                        label=entry.session or entry.app or entry.hc_id,
                        hint="Enter send · Esc",
                        ctx=entry.window_id,
                    )
                )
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

        if key == "m":
            if entry.section != "osc" or not entry.hc_id:
                host.note("select an agent alert")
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
                    ok_note=f"{ICON_EYE} {entry.session or entry.app}",
                    busy_note="marking seen…",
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

    def submit_prompt(
        self, prompt: Prompt, _snapshot: StatusSnapshot, host: Any
    ) -> None:
        if prompt.kind == "send_msg" and (text := prompt.text.strip()):
            host.close_prompt()
            host.run_action(
                {
                    "action": "send_text",
                    "window_id": int(prompt.ctx),
                    "text": text + "\r",
                },
                ok_note=f"sent to {prompt.label}",
            )
            return
        host.cancel_mode()
