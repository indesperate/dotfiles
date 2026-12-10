from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Literal, NamedTuple

from ..common import (
    HUB_VIEW_INBOX,
    HUB_VIEW_TREE,
    INBOX_SECTIONS,
    OSC_URGENT_STATES,
    StatusEntry,
    StatusSnapshot,
    TabInfo,
    short_cwd,
    split_session_display,
)
from . import theme as T
from .tiles import Tile, render_tabs_tiles

if TYPE_CHECKING:
    from collections.abc import Sequence

SPLIT_MIN_COLS = 64


class Mode(StrEnum):
    NORMAL = "normal"
    PROMPT = "prompt"
    CONFIRM_RM = "confirm_rm"


class LeftRow(NamedTuple):
    key: str
    pane: str  # HUB_VIEW_TREE | HUB_VIEW_INBOX
    kind: str  # "session" | "osc" | "task"
    entry: StatusEntry
    digit: int | None


@dataclass
class PromptState:
    kind: Literal["new", "rename"]
    machine: str | None
    session_key: str = ""
    text: str = ""
    error: str = ""


@dataclass
class ConfirmState:
    kind: Literal["session", "program", "pane", "tab"]
    label: str
    target_name: str
    payload: dict[str, Any]
    ok_note: str


@dataclass
class ViewState:
    snapshot: StatusSnapshot
    rows: Sequence[LeftRow]
    selected_key: str
    focused_pane: str
    detail_focus: bool
    detail_sel_idx: int
    hover_left: str = ""
    hover_detail: str = ""
    hover_btn: str = ""
    tree_scroll: int = 0
    agent_scroll: int = 0
    mode: Mode = Mode.NORMAL
    prompt: PromptState | None = None
    prompt_before: str = ""
    prompt_after: str = ""
    confirm: ConfirmState | None = None
    status_note: str = ""
    frame: int = 0


@dataclass
class HitMap:
    top_tabs: list[tuple[int, int, str]] = field(default_factory=list)
    left_rows: dict[int, int] = field(default_factory=dict)
    session_chip: tuple[int, int, int, str] | None = None
    tiles: list[Tile] = field(default_factory=list)
    buttons: list[tuple[int, int, int, str]] = field(default_factory=list)
    left_x0: int = 1
    left_x1: int = 1


@dataclass
class RenderedFrame:
    lines: list[str]
    hit_map: HitMap
    tree_scroll: int
    agent_scroll: int
    cursor_xy: tuple[int, int] | None = None


def _primary_inbox_entries(snapshot: StatusSnapshot) -> list[StatusEntry]:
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


def build_left_rows(snapshot: StatusSnapshot) -> list[LeftRow]:
    sess = [e for e in snapshot.entries if e.section == "session"]
    progs = _primary_inbox_entries(snapshot)
    return [
        *(
            LeftRow(e.key, HUB_VIEW_TREE, "session", e, i + 1 if i < 9 else None)
            for i, e in enumerate(sess)
        ),
        *(
            LeftRow(e.key, HUB_VIEW_INBOX, e.section, e, i + 1 if i < 9 else None)
            for i, e in enumerate(progs)
        ),
    ]


def find_session_entry(
    row: LeftRow | None, snapshot: StatusSnapshot
) -> StatusEntry | None:
    if row is None:
        return None
    if row.kind == "session":
        return row.entry
    return next(
        (
            e
            for e in snapshot.entries
            if e.section == "session" and e.session == row.entry.session
        ),
        None,
    )


def sub_agents_for(entry: StatusEntry, snapshot: StatusSnapshot) -> list[StatusEntry]:
    if entry.section != "osc" or not entry.hc_id:
        return []
    subs = [
        e
        for e in snapshot.entries
        if e.section == "osc" and e.hc_id == entry.hc_id and e.key != entry.key
    ]
    if (
        len(subs) == 1
        and not entry.record_id
        and "/" not in subs[0].record_id
        and (subs[0].state, subs[0].kind, subs[0].progress, subs[0].title, subs[0].msg)
        == (entry.state, entry.kind, entry.progress, entry.title, entry.msg)
    ):
        return []
    return subs


def tabs_and_panes_for_row(
    row: LeftRow | None, snapshot: StatusSnapshot
) -> tuple[list[tuple[int, TabInfo]], dict[str, StatusEntry]]:
    if row is None:
        return [], {}
    sname = row.entry.session
    panes = list(snapshot.session_panes.get(sname) or ())
    panes_by_hc = {p.hc_id: p for p in panes if p.hc_id}
    raw_tabs = list(snapshot.session_tabs.get(sname) or ())

    if row.kind == "session":
        if not raw_tabs and panes_by_hc:
            ids = tuple(panes_by_hc)
            raw_tabs = [
                TabInfo(
                    panes[0].tab_title or "main",
                    active=True,
                    panes=ids,
                    active_hc_id=ids[0],
                )
            ]
        return list(enumerate(raw_tabs)), panes_by_hc

    hc_id = row.entry.hc_id
    if not hc_id:
        return [], panes_by_hc
    if hc_id not in panes_by_hc:
        e = row.entry
        panes_by_hc[hc_id] = StatusEntry(
            f"pane:{hc_id}",
            "pane",
            e.state,
            "task" if row.kind == "task" else "terminal",
            app=e.app,
            title=e.title or e.app or hc_id,
            session=sname,
            tab_title=e.tab_title,
            cwd=e.cwd,
            window_id=e.window_id,
            hc_id=hc_id,
            exit_code=e.exit_code,
        )
    matching = [(i, tab) for i, tab in enumerate(raw_tabs) if hc_id in tab.panes]
    if not matching:
        matching = [
            (
                0,
                TabInfo(
                    row.entry.tab_title or "main",
                    active=True,
                    panes=(hc_id,),
                    active_hc_id=hc_id,
                    splits=hc_id,
                ),
            )
        ]
    return matching, panes_by_hc


def actions_for(
    row: LeftRow | None, *, detail_focus: bool, snapshot: StatusSnapshot
) -> list[T.ActionBtn]:
    if row is None:
        return [T.ActionBtn("a", T.ICON_PLUS, "new", T.GREEN, True)]
    if detail_focus:
        sess = find_session_entry(row, snapshot)
        is_open = sess is not None and sess.state == "open"
        splits = (
            [
                T.ActionBtn("|", T.ICON_SPLIT_R, "right", T.GREEN),
                T.ActionBtn("-", T.ICON_SPLIT_D, "down", T.MAUVE),
            ]
            if is_open
            else []
        )
        peek = [T.ActionBtn("p", T.ICON_TERM, "peek", T.CYAN, True)]
        if row.kind != "session":
            return [*splits, *peek]
        return [
            T.ActionBtn("t", T.ICON_TAB, "tab", T.CYAN),
            *splits,
            T.ActionBtn("x", T.ICON_TRASH, "pane", T.RED),
            T.ActionBtn("X", T.ICON_TAB, "tab", T.RED),
            *peek,
        ]
    if row.kind == "session":
        return [
            T.ActionBtn("a", T.ICON_PLUS, "new", T.GREEN, True),
            T.ActionBtn("r", T.ICON_EDIT, "rename", T.MAUVE),
            T.ActionBtn("x", T.ICON_TRASH, "delete", T.RED),
        ]
    btns = [T.ActionBtn("p", T.ICON_TERM, "peek", T.CYAN, True)]
    if row.kind == "task" and row.entry.state != "running":
        btns.append(T.ActionBtn("r", T.ICON_REFRESH, "rerun", T.GREEN))
    btns.append(T.ActionBtn("x", T.ICON_TRASH, "delete", T.RED))
    return btns


_ANIMATED_STATES = frozenset({"working", "running", "blocked"})


def snapshot_counts(snapshot: StatusSnapshot) -> tuple[int, int]:
    urgent = working = 0
    for e in _primary_inbox_entries(snapshot):
        if e.state in OSC_URGENT_STATES or (
            e.section == "task" and e.state == "failed"
        ):
            urgent += 1
        elif e.state in ("working", "running"):
            working += 1
    return urgent, working


def has_animated_entries(snapshot: StatusSnapshot) -> bool:
    if any(
        e.state in _ANIMATED_STATES
        for e in snapshot.entries
        if e.section in INBOX_SECTIONS
    ):
        return True
    return any(
        p.state in _ANIMATED_STATES
        for panes in snapshot.session_panes.values()
        for p in panes
    )


def _top_border(
    cols: int,
    *,
    focused_pane: str,
    urgent: int,
    working: int,
    frame: int,
    hit_map: HitMap,
) -> str:
    in_tree = focused_pane == HUB_VIEW_TREE
    left = [
        T.Seg("╭─ ", T.BORDER),
        T.Seg(T.ICON_BOLT, T.YELLOW if urgent else T.CYAN),
        T.Seg(" "),
    ]
    x = T.segs_width(left)
    for icon, active, view in (
        (T.ICON_SESSIONS, in_tree, HUB_VIEW_TREE),
        (T.ICON_PROGRAMS, not in_tree, HUB_VIEW_INBOX),
    ):
        left.append(T.Seg(icon, T.TEXT if active else T.SURFACE2, bold=active))
        w = T.wcswidth(icon)
        hit_map.top_tabs.append((x, x + w, view))
        left.append(T.Seg(" "))
        x += w + 1

    right = [T.Seg(" ")]
    if urgent:
        right.extend([T.Seg(T.ICON_WARN, T.YELLOW), T.Seg(f" {urgent}", T.OV1)])
        if working:
            right.append(T.Seg("  "))
    if working:
        right.extend(
            [
                T.Seg(f"{T.SPINNER_FRAMES[frame % len(T.SPINNER_FRAMES)]} ", T.CYAN),
                T.Seg(str(working), T.OV1),
            ]
        )
    if not urgent and not working:
        right.append(T.Seg(T.ICON_CHECK, T.GREEN))
    right.append(T.Seg(" ─╮", T.BORDER))
    fill = max(0, cols - T.segs_width(left) - T.segs_width(right))
    return T.fit_segs([*left, T.Seg("─" * fill, T.BORDER), *right], cols)


def _bottom_border(cols: int, *, note: str, is_error: bool) -> str:
    inner = max(0, cols - 2)
    clean = T.ensure_pua_spacing(" ".join(note.split()))
    if not clean or inner < 6:
        return T.style(f"╰{'─' * inner}╯", fg=T.BORDER)
    segs = [
        T.Seg("╰─ ", T.BORDER),
        T.Seg(
            T.truncate(clean, max(2, inner - 4)),
            T.RED if is_error else T.SUB1,
            bold=is_error,
        ),
        T.Seg(" "),
    ]
    segs.extend(
        [
            T.Seg("─" * max(0, cols - T.segs_width(segs) - 1), T.BORDER),
            T.Seg("╯", T.BORDER),
        ]
    )
    return T.fit_segs(segs, cols)


def _clamp_scroll(sel: int | None, scroll: int, total: int, cap: int) -> int:
    if total <= cap or cap <= 0:
        return 0
    scroll = max(0, min(scroll, total - cap))
    if sel is not None:
        scroll = (
            sel if sel < scroll else (sel - cap + 1 if sel >= scroll + cap else scroll)
        )
    return max(0, min(scroll, total - cap))


def _row_bg_gutter(
    row: LeftRow,
    *,
    is_sel: bool,
    is_hov: bool,
    left_active: bool,
    show_digit: bool,
    accent: str,
) -> tuple[str, list[T.Seg]]:
    bg = (
        (T.SEL_BG if left_active else T.blend_hex(T.SEL_BG, 0.45))
        if is_sel
        else (T.blend_hex(T.SEL_BG, 0.42) if is_hov else "")
    )
    if is_sel:
        return bg, [T.Seg(" ▎ ", accent if left_active else T.SURFACE2, bg, bold=True)]
    if show_digit and row.digit is not None:
        return bg, T.num_box_segs(
            row.digit, active=left_active, empty_bg=bg, seam=bg or "#000000"
        )
    return bg, [T.Seg("   ", "", bg)]


def _render_left_row(
    row: LeftRow,
    width: int,
    *,
    is_sel: bool,
    is_hov: bool,
    left_active: bool,
    in_tree: bool,
    frame: int,
) -> str:
    e = row.entry
    if row.kind == "session":
        is_open = e.state == "open"
        bg, gutter = _row_bg_gutter(
            row,
            is_sel=is_sel,
            is_hov=is_hov,
            left_active=left_active,
            show_digit=in_tree,
            accent=T.CYAN,
        )
        counts: list[T.Seg] = []
        for st, cnt in e.status_counts:
            if st != "idle" and cnt > 0:
                if counts:
                    counts.append(T.Seg(" ", "", bg))
                g, gc = T.state_glyph(st, frame)
                counts.extend(
                    [T.Seg(g, gc, bg), T.Seg(f"{T.icon_gap(g)}{cnt}", T.OV1, bg)]
                )
        if counts:
            counts.append(T.Seg(" ", "", bg))
        cw = T.segs_width(counts)
        machine, short = split_session_display(e.session)
        host_icon = f"{T.ICON_REMOTE if machine else T.ICON_LOCAL} "
        host_col = (T.MAUVE if machine else T.CYAN) if is_open else T.OV0
        prefix = [
            T.Seg(" ", "", bg),
            *gutter,
            T.Seg(" ", "", bg),
            T.Seg("● " if is_open else "○ ", T.GREEN if is_open else T.SURFACE2, bg),
            T.Seg(host_icon, host_col, bg),
        ]
        budget = max(2, width - T.segs_width(prefix) - cw - 1)
        suf = f"@{machine}" if machine else ""
        suf_w = T.wcswidth(suf)
        show_suf = bool(suf) and 1 + suf_w <= budget
        short_budget = max(1, budget - (suf_w if show_suf else 0))
        name = [
            T.Seg(
                T.truncate(short, short_budget),
                T.TEXT if is_open else T.OV1,
                bg,
                bold=is_open,
            )
        ]
        if show_suf:
            name.append(T.Seg(suf, T.OV0, bg))
        left = [*prefix, *name]
        return T.fit_segs(
            [
                *left,
                T.Seg(" " * max(0, width - T.segs_width(left) - cw), "", bg),
                *counts,
            ],
            width,
            fill_bg=bg,
        )

    bg, gutter = _row_bg_gutter(
        row,
        is_sel=is_sel,
        is_hov=is_hov,
        left_active=left_active,
        show_digit=not in_tree,
        accent=T.state_color(e.state),
    )
    g, gc = T.state_glyph(e.state, frame)
    pi, pc = T.program_icon(e.app or e.title)
    label = e.title if e.section == "task" else (e.app or e.title or e.hc_id)
    prefix = [
        T.Seg(" ", "", bg),
        *gutter,
        T.Seg(" ", "", bg),
        T.Seg(f"{g} ", gc, bg),
        T.Seg(f"{pi} ", pc, bg),
    ]
    txt = T.truncate(label, max(1, width - T.segs_width(prefix) - 1))
    return T.fit_segs(
        [*prefix, T.Seg(txt, T.TEXT if e.is_open else T.OV1, bg, bold=e.is_open)],
        width,
        fill_bg=bg,
    )


def _render_left_pane(
    st: ViewState, width: int, height: int, hit_map: HitMap
) -> tuple[list[str], int, int]:
    sess_pairs = [(i, r) for i, r in enumerate(st.rows) if r.pane == HUB_VIEW_TREE]
    prog_pairs = [(i, r) for i, r in enumerate(st.rows) if r.pane == HUB_VIEW_INBOX]
    s_need, p_need, avail = (
        max(1, len(sess_pairs)),
        max(1, len(prog_pairs)),
        max(2, height - 1),
    )
    if s_need + p_need <= avail:
        s_cap, p_cap = s_need, avail - s_need
    else:
        s_cap = min(s_need, max(min(s_need, avail // 2), avail - p_need))
        p_cap = max(1, avail - s_cap)

    sel_s = next(
        (p for p, (_, r) in enumerate(sess_pairs) if r.key == st.selected_key), None
    )
    sel_p = next(
        (p for p, (_, r) in enumerate(prog_pairs) if r.key == st.selected_key), None
    )
    t_scr = _clamp_scroll(sel_s, st.tree_scroll, len(sess_pairs), s_cap)
    a_scr = _clamp_scroll(sel_p, st.agent_scroll, len(prog_pairs), p_cap)
    in_tree, left_active = st.focused_pane == HUB_VIEW_TREE, not st.detail_focus
    lines: list[str] = []

    def _add_row(row_idx: int, r: LeftRow) -> None:
        hit_map.left_rows[1 + len(lines)] = row_idx
        is_sel = r.key == st.selected_key
        lines.append(
            _render_left_row(
                r,
                width,
                is_sel=is_sel,
                is_hov=r.key == st.hover_left and not is_sel,
                left_active=left_active,
                in_tree=in_tree,
                frame=st.frame,
            )
        )

    if not sess_pairs:
        lines.append(
            T.fit_segs(
                [T.Seg("  a", T.PEACH, bold=True), T.Seg("  new session", T.OV1)], width
            )
        )
    else:
        for row_idx, r in sess_pairs[t_scr : t_scr + s_cap]:
            _add_row(row_idx, r)
    lines.extend([" " * width] * max(0, s_cap - len(lines)))

    div = [
        T.Seg("─ ", T.DIVIDER),
        T.Seg(T.ICON_PROGRAMS, T.CYAN if not in_tree else T.OV0),
    ]
    lines.append(
        T.fit_segs(
            [*div, T.Seg("─" * max(0, width - T.segs_width(div)), T.DIVIDER)], width
        )
    )

    if not prog_pairs:
        lines.append(
            T.fit_segs(
                [T.Seg("  "), T.Seg(T.ICON_CHECK, T.GREEN), T.Seg(" all clear", T.OV1)],
                width,
            )
        )
    else:
        for row_idx, r in prog_pairs[a_scr : a_scr + p_cap]:
            if len(lines) >= height:
                break
            _add_row(row_idx, r)
    lines.extend([" " * width] * max(0, height - len(lines)))
    return lines[:height], t_scr, a_scr


def _wrap_text(text: str, max_w: int, max_lines: int = 2) -> list[str]:
    clean = T.ensure_pua_spacing(" ".join(text.split()))
    if not clean or max_w <= 0:
        return []
    if T.wcswidth(clean) <= max_w:
        return [clean]
    words, out, cur = clean.split(" "), [], ""
    for i, w in enumerate(words):
        cand = f"{cur} {w}" if cur else w
        if T.wcswidth(cand) <= max_w:
            cur = cand
        elif cur:
            out.append(cur)
            if len(out) >= max_lines - 1:
                out.append(T.truncate(" ".join(words[i:]), max_w))
                return out
            cur = T.truncate(w, max_w)
        else:
            out.append(T.truncate(w, max_w))
            if len(out) >= max_lines:
                return out
    if cur and len(out) < max_lines:
        out.append(T.truncate(cur, max_w))
    return out


def _render_right_details(
    row: LeftRow | None,
    st: ViewState,
    width: int,
    height: int,
    x_offset: int,
    hit_map: HitMap,
) -> list[str]:
    blank = " " * width
    if row is None:
        msg = [
            T.Seg("Press ", T.OV0),
            T.Seg("a", T.TEXT, bold=True),
            T.Seg(" or click ", T.OV0),
            T.Seg("new", T.GREEN, bold=True),
            T.Seg(" below to create a session", T.OV0),
        ]
        lines = [blank] * height
        lines[height // 2] = T.fit_segs(
            [T.Seg(" " * max(0, (width - T.segs_width(msg)) // 2)), *msg], width
        )
        return lines

    e, is_sess = row.entry, row.kind == "session"
    sess_entry = find_session_entry(row, st.snapshot)
    is_open = (
        e.state == "open"
        if is_sess
        else (sess_entry.state == "open" if sess_entry else e.is_open)
    )
    machine, short = split_session_display(e.session)
    host = machine or "local"
    inner_w = max(4, width - 2)

    left_chip = T.chip_segs(
        "● " if is_open else "○ ",
        T.truncate(short or "session", max(4, inner_w // 2)),
        color=T.GREEN if is_open else T.OV1,
        value=host,
        value_icon=T.ICON_LOCAL if host == "local" else T.ICON_REMOTE,
        value_icon_color=T.CYAN if host == "local" else T.MAUVE,
    )
    lw = T.segs_width(left_chip)
    if not is_sess and e.session:
        hit_map.session_chip = (1, x_offset + 1, x_offset + 1 + lw, e.session)

    cwd_raw = e.cwd or (sess_entry.cwd if sess_entry else "")
    cwd_budget = inner_w - lw - 6
    right_chip = (
        T.chip_segs(
            T.ICON_FOLDER,
            short_cwd(cwd_raw, max_len=cwd_budget, remote=bool(machine)),
            color=T.PEACH,
        )
        if cwd_raw and cwd_budget >= 3
        else []
    )
    gap = max(1, inner_w - lw - T.segs_width(right_chip))
    lines = [
        T.fit_segs(
            [T.Seg(" "), *left_chip, T.Seg(" " * gap), *right_chip, T.Seg(" ")], width
        ),
        T.style("─" * width, fg=T.PEACH if st.detail_focus else T.DIVIDER),
    ]
    body_h = max(0, height - 2)
    if body_h == 0:
        return lines[:height]

    tabs, panes_by_hc = tabs_and_panes_for_row(row, st.snapshot)
    focus_idx = st.detail_sel_idx if st.detail_focus else -1
    top: list[str] = []

    if is_sess:
        active_counts = [(s, c) for s, c in e.status_counts if s != "idle" and c > 0]
        if active_counts:
            pills: list[T.Seg] = [T.Seg(" ")]
            for i, (s, c) in enumerate(active_counts):
                if i:
                    pills.append(T.Seg(" "))
                g, _ = T.state_glyph(s, st.frame)
                pills.extend(T.chip_segs(g, f"{c} {s}", color=T.state_color(s)))
            top.extend([T.fit_segs(pills, width), blank])
        t_lines, tiles = render_tabs_tiles(
            tabs,
            panes_by_hc,
            session=e.session,
            width=inner_w,
            avail_height=max(0, body_h - len(top)),
            y_offset=3 + len(top),
            x_offset=x_offset + 1,
            detail_focus=st.detail_focus,
            focus_idx=focus_idx,
            hover_key=st.hover_detail,
            frame=st.frame,
        )
        hit_map.tiles = tiles
        lines.extend([*top, *(f" {tl} " for tl in t_lines)])
    else:
        scol = T.state_color(e.state)
        g, _ = T.state_glyph(e.state, st.frame)
        exit_v = (
            f"exit {e.exit_code}"
            if (row.kind == "task" and e.state == "failed" and e.exit_code is not None)
            else ""
        )
        st_segs = [T.Seg(" "), *T.chip_segs(g, e.state, color=scol, value=exit_v)]
        if e.kind and e.kind != "task":
            st_segs.extend(
                [T.Seg(" "), *T.chip_segs(T.ICON_CMD, e.kind, color=T.YELLOW)]
            )
        top.append(T.fit_segs(st_segs, width))

        if detail := (
            e.title
            if row.kind == "task"
            else (e.msg or (e.title if e.title != e.app else ""))
        ):
            top.append(blank)
            cbg = T.blend_hex(scol, 0.11)
            top.extend(
                T.fit_segs(
                    [
                        T.Seg(" "),
                        T.Seg("▎", scol, cbg),
                        T.Seg(f" {wl}", T.TEXT, cbg, bold=e.state == "blocked"),
                    ],
                    width - 1,
                    fill_bg=cbg,
                )
                + " "
                for wl in _wrap_text(detail, max(8, inner_w - 4))
            )

        if e.progress is not None and e.state in ("working", "blocked"):
            top.append(blank)
            pct = T.chip_segs(g, f"{e.progress}%", color=scol)
            bw = max(8, min(28, inner_w - T.segs_width(pct) - 2))
            filled = max(0, min(bw, round((e.progress / 100.0) * bw)))
            top.append(
                T.fit_segs(
                    [
                        T.Seg(" "),
                        T.Seg("━" * filled, scol),
                        T.Seg("━" * (bw - filled), T.SURFACE1),
                        T.Seg(" "),
                        *pct,
                    ],
                    width,
                )
            )

        if subs := sub_agents_for(e, st.snapshot):
            top.append(blank)
            shown = subs[:4]
            for i, sub in enumerate(shown):
                sg, _ = T.state_glyph(sub.state, st.frame)
                raw_label = (
                    sub.title or sub.record_id.rsplit("/", 1)[-1] or sub.app or "sub"
                )
                pct_v = (
                    f"{sub.progress}%"
                    if sub.progress is not None and sub.state in ("working", "blocked")
                    else ""
                )
                pct_reserve = len(pct_v) + 2 if pct_v else 0
                max_label = max(
                    8,
                    (min(24, inner_w - 16) if sub.msg else inner_w - 7) - pct_reserve,
                )
                chip = T.chip_segs(
                    sg,
                    T.truncate(raw_label, max_label),
                    color=T.state_color(sub.state),
                    value=pct_v,
                )
                mb = max(0, inner_w - 4 - T.segs_width(chip))
                segs = [
                    T.Seg(" "),
                    T.Seg("╰ " if i == len(shown) - 1 else "├ ", T.SURFACE2),
                    *chip,
                ]
                if sub.msg and mb >= 3:
                    segs.append(T.Seg(f" {T.truncate(sub.msg, mb)}", T.SUB0))
                top.append(T.fit_segs(segs, width))

        min_gap = 1 if body_h > len(top) + 2 else 0
        t_lines, raw_tiles = render_tabs_tiles(
            tabs,
            panes_by_hc,
            session=e.session,
            width=inner_w,
            avail_height=max(0, body_h - len(top) - min_gap),
            y_offset=0,
            x_offset=x_offset + 1,
            detail_focus=st.detail_focus,
            focus_idx=focus_idx,
            hover_key=st.hover_detail,
            highlight_hc_id=e.hc_id,
            frame=st.frame,
        )
        if t_lines:
            pad_r = max(min_gap, body_h - len(top) - len(t_lines))
            ty = 3 + len(top) + pad_r
            hit_map.tiles = [t._replace(y0=t.y0 + ty, y1=t.y1 + ty) for t in raw_tiles]
            lines.extend([*top, *([blank] * pad_r), *(f" {tl} " for tl in t_lines)])
        else:
            lines.extend(top)

    lines.extend([blank] * max(0, height - len(lines)))
    return lines[:height]


def _render_prompt_machine_bar(
    st: ViewState,
    pr: PromptState,
    inner_w: int,
    host_y: int,
    bg: str,
    hit_map: HitMap,
) -> str:
    hosts: list[tuple[str | None, str, str]] = [
        (None, "local", "connected"),
        *((name, name, state) for name, state in st.snapshot.machines),
    ]
    segs: list[T.Seg] = [
        T.Seg(" ", "", bg),
        T.Seg(" tab ", T.PEACH, T.blend_hex(T.PEACH, 0.14), bold=True),
    ]
    for idx, (m_key, m_label, m_state) in enumerate(hosts):
        online = m_state == "connected"
        is_sel = m_key == pr.machine
        is_local = m_key is None
        m_col = T.CYAN if is_local else T.MAUVE
        m_icon = T.ICON_LOCAL if is_local else T.ICON_REMOTE
        btn_id = f"host:{m_key or ''}"
        is_hov = st.hover_btn == btn_id
        if is_sel:
            cap_bg = T.blend_hex(m_col, 0.30)
            body_bg = T.blend_hex(m_col, 0.16)
            pill = [
                T.Seg(" ● ", T.GREEN, cap_bg, bold=True),
                T.Seg(" ", "", body_bg),
                T.Seg(m_icon, m_col, body_bg),
                T.Seg(f" {m_label} ", T.TEXT, body_bg, bold=True),
            ]
        elif online:
            tbg = T.TILE_ACTIVE_BG if is_hov else T.TILE_BG
            pill = [
                T.Seg(" ● ", T.GREEN, tbg),
                T.Seg(m_icon, m_col, tbg),
                T.Seg(f" {m_label} ", T.TEXT if is_hov else T.SUB0, tbg, bold=is_hov),
            ]
        else:
            pill = [
                T.Seg(" ○ ", T.OV0, T.TILE_BG),
                T.Seg(m_icon, T.OV0, T.TILE_BG),
                T.Seg(f" {m_label} ", T.OV0, T.TILE_BG),
            ]
        pw = T.segs_width(pill)
        reserve = 5 if idx + 1 < len(hosts) else 1
        if T.segs_width(segs) + 1 + pw + reserve > inner_w:
            if rem := len(hosts) - idx:
                segs.extend([T.Seg(" ", "", bg), T.Seg(f"+{rem}", T.OV0, bg)])
            break
        segs.append(T.Seg(" ", "", bg))
        hx = 1 + T.segs_width(segs)
        hit_map.buttons.append((host_y, hx, hx + pw, btn_id))
        segs.extend(pill)
    return T.fit_segs(segs, inner_w, fill_bg=bg)


def _render_bottom_bar(
    st: ViewState,
    cur: LeftRow | None,
    inner_w: int,
    bar_y: int,
    left_w: int,
    right_w: int,
    hit_map: HitMap,
    *,
    show_machines: bool = False,
) -> tuple[str, list[str], tuple[int, int] | None]:
    if st.mode == Mode.PROMPT and (pr := st.prompt) is not None:
        is_new = pr.kind == "new"
        accent = T.GREEN if is_new else T.MAUVE
        ring = T.RED if pr.error else accent
        bg = T.blend_hex(ring, 0.05)
        bars: list[str] = []
        input_y = bar_y
        if show_machines and is_new and st.snapshot.machines:
            bars.append(_render_prompt_machine_bar(st, pr, inner_w, bar_y, bg, hit_map))
            input_y = bar_y + 1

        pill = T.chip_segs(
            T.ICON_PLUS if is_new else T.ICON_EDIT,
            "new" if is_new else "rename",
            color=accent,
            value=pr.machine or "local",
            value_icon=T.ICON_REMOTE if pr.machine else T.ICON_LOCAL,
            value_icon_color=T.MAUVE if pr.machine else T.CYAN,
        )
        if is_new and st.snapshot.machines:
            hit_map.buttons.append((input_y, 2, 2 + T.segs_width(pill), "host:cycle"))
        b_ok = T.ActionBtn(
            "↵", T.ICON_CHECK, "create" if is_new else "save", accent, True
        )
        b_no = T.ActionBtn("esc", T.ICON_CLOSE, "cancel", T.OV1)
        left = [T.Seg(" ", "", bg), *pill, T.Seg(" ", "", bg)]
        ok_s, no_s = (
            T.button_segs(b_ok, hovered=st.hover_btn == "↵"),
            T.button_segs(b_no, hovered=st.hover_btn == "esc"),
        )
        if T.segs_width(left) + 13 + T.segs_width(ok_s) + T.segs_width(no_s) > inner_w:
            ok_s = T.button_segs(b_ok, hovered=st.hover_btn == "↵", compact=True)
            no_s = T.button_segs(b_no, hovered=st.hover_btn == "esc", compact=True)
        ok_w, no_w = T.segs_width(ok_s), T.segs_width(no_s)
        field_w = max(4, inner_w - T.segs_width(left) - (3 + ok_w + no_w))

        err_s: list[T.Seg] = []
        if pr.error and field_w >= 12:
            err_max = max(4, min(field_w - 8, field_w // 2))
            err_s = [
                T.Seg(" ", "", T.TILE_BG),
                T.Seg(T.ICON_ERR, T.RED, T.TILE_BG),
                T.Seg(
                    f" {T.truncate(pr.error, err_max)} ",
                    T.RED,
                    T.TILE_BG,
                    bold=True,
                ),
            ]
        tb = max(1, field_w - 2 - T.segs_width(err_s))
        full = st.prompt_before + st.prompt_after
        field = [T.Seg(" ", "", T.TILE_BG)]
        cur_off = 0
        if not full:
            ph = (
                (
                    "blank = random name (Tab switches host)"
                    if st.snapshot.machines
                    else "blank = random name"
                )
                if is_new
                else "session name"
            )
            field.append(T.Seg(T.truncate(ph, tb), T.OV0, T.TILE_BG))
        else:
            scroll = max(0, T.wcswidth(st.prompt_before) - max(1, tb - 1))
            vis, acc = "", 0
            for idx, ch in enumerate(full):
                cw = T.wcswidth(ch)
                if acc + cw <= scroll:
                    acc += cw
                    continue
                if T.wcswidth(vis) + cw > tb:
                    break
                if idx < len(st.prompt_before):
                    cur_off += cw
                vis += ch
            field.append(T.Seg(vis, T.TEXT, T.TILE_BG, bold=True))

        pad_f = max(0, field_w - T.segs_width(field) - T.segs_width(err_s) - 1)
        if pad_f:
            field.append(T.Seg(" " * pad_f, "", T.TILE_BG))
        field.extend([*err_s, T.Seg(" ", "", T.TILE_BG)])

        ok_x = 1 + T.segs_width(left) + field_w + 1
        hit_map.buttons.extend(
            [
                (input_y, ok_x, ok_x + ok_w, "↵"),
                (input_y, ok_x + ok_w + 1, ok_x + ok_w + 1 + no_w, "esc"),
            ]
        )
        cxy = (min(inner_w, 2 + T.segs_width(left) + cur_off), input_y)
        bars.append(
            T.fit_segs(
                [
                    *left,
                    *field,
                    T.Seg(" ", "", bg),
                    *ok_s,
                    T.Seg(" ", "", bg),
                    *no_s,
                    T.Seg(" ", "", bg),
                ],
                inner_w,
                fill_bg=bg,
            )
        )
        return T.style(f"├{'─' * inner_w}┤", fg=T.blend_hex(ring, 0.55)), bars, cxy

    if st.mode == Mode.CONFIRM_RM and (cf := st.confirm) is not None:
        bg = T.blend_hex(T.RED, 0.06)
        b_y = T.ActionBtn("y", T.ICON_TRASH, "confirm", T.RED, True)
        b_n = T.ActionBtn("n", T.ICON_CLOSE, "cancel", T.OV1)
        ys = T.button_segs(b_y, hovered=st.hover_btn == "y")
        ns = T.button_segs(b_n, hovered=st.hover_btn == "n")
        if T.segs_width(ys) + T.segs_width(ns) + T.wcswidth(cf.label) + 14 > inner_w:
            ys = T.button_segs(b_y, hovered=st.hover_btn == "y", compact=True)
            ns = T.button_segs(b_n, hovered=st.hover_btn == "n", compact=True)
        yw, nw = T.segs_width(ys), T.segs_width(ns)
        rw = yw + nw + 2
        pill = T.chip_segs(
            T.ICON_WARN,
            cf.label,
            color=T.RED,
            value=T.truncate(
                cf.target_name, max(4, inner_w - rw - T.wcswidth(cf.label) - 10)
            ),
        )
        left = [T.Seg(" ", "", bg), *pill]
        gap = max(1, inner_w - T.segs_width(left) - rw)
        yx = 1 + T.segs_width(left) + gap
        hit_map.buttons.extend(
            [(bar_y, yx, yx + yw, "y"), (bar_y, yx + yw + 1, yx + yw + 1 + nw, "n")]
        )
        bar = T.fit_segs(
            [
                *left,
                T.Seg(" " * gap, "", bg),
                *ys,
                T.Seg(" ", "", bg),
                *ns,
                T.Seg(" ", "", bg),
            ],
            inner_w,
            fill_bg=bg,
        )
        return T.style(f"├{'─' * inner_w}┤", fg=T.blend_hex(T.RED, 0.55)), [bar], None

    actions = actions_for(cur, detail_focus=st.detail_focus, snapshot=st.snapshot)
    if st.detail_focus and hit_map.tiles:
        pos_txt = (
            f"{min(st.detail_sel_idx + 1, len(hit_map.tiles))}/{len(hit_map.tiles)}"
        )
    else:
        p_rows = [r for r in st.rows if r.pane == st.focused_pane]
        pos_txt = (
            f"{next((i + 1 for i, r in enumerate(p_rows) if r.key == st.selected_key), 1)}/{len(p_rows)}"
            if p_rows
            else ""
        )
    pos_s = [T.Seg(f" {pos_txt} ", T.OV0)] if pos_txt else [T.Seg(" ")]
    pw = T.segs_width(pos_s)
    compact = sum(T.segs_width(T.button_segs(b)) for b in actions) + max(
        0, len(actions) - 1
    ) > max(1, inner_w - pw - 1)
    segs, x = [T.Seg(" ")], 2
    for i, btn in enumerate(actions):
        bs = T.button_segs(btn, hovered=st.hover_btn == btn.key, compact=compact)
        bw = T.segs_width(bs)
        if T.segs_width(segs) + (1 if i else 0) + bw > inner_w - pw:
            break
        if i:
            segs.append(T.Seg(" "))
            x += 1
        hit_map.buttons.append((bar_y, x, x + bw, btn.key))
        segs.extend(bs)
        x += bw
    bar = T.fit_segs(
        [*segs, T.Seg(" " * max(0, inner_w - T.segs_width(segs) - pw)), *pos_s], inner_w
    )
    sep = (
        T.render_segs(
            [
                T.Seg("├", T.BORDER),
                T.Seg("─" * left_w, T.BORDER),
                T.Seg("┴", T.DIVIDER),
                T.Seg("─" * right_w, T.BORDER),
                T.Seg("┤", T.BORDER),
            ]
        )
        if right_w > 0
        else T.style(f"├{'─' * inner_w}┤", fg=T.BORDER)
    )
    return sep, [bar], None


def _boxed_line(ln: str, cols: int) -> str:
    vbar = T.style("│", fg=T.BORDER)
    return f"{vbar}{ln}\x1b[{cols}G{vbar}\x1b[K"


def render_loading_frame(
    cols: int, rows: int, *, focused_pane: str, frame: int
) -> RenderedFrame:
    hit_map = HitMap()
    inner = max(1, cols - 2)
    top = _top_border(
        cols,
        focused_pane=focused_pane,
        urgent=0,
        working=0,
        frame=frame,
        hit_map=hit_map,
    )
    sp = f"{T.SPINNER_FRAMES[frame % len(T.SPINNER_FRAMES)]} "
    body = [
        T.fit_segs([T.Seg(" "), T.Seg(sp, T.CYAN)], inner),
        *(" " * inner for _ in range(max(0, rows - 3))),
    ]
    lines = [
        top,
        *(_boxed_line(ln, cols) for ln in body),
        _bottom_border(cols, note="", is_error=False),
    ]
    return RenderedFrame(lines[:rows], hit_map, 0, 0)


def render_frame(st: ViewState, cols: int, term_rows: int) -> RenderedFrame:
    hit_map = HitMap()
    inner = max(1, cols - 2)
    show_machines = (
        st.mode == Mode.PROMPT
        and st.prompt is not None
        and st.prompt.kind == "new"
        and bool(st.snapshot.machines)
        and term_rows >= 6
    )
    tray_h = 2 if show_machines else 1
    body_h = max(1, term_rows - 3 - tray_h)
    urgent, working = snapshot_counts(st.snapshot)
    top = _top_border(
        cols,
        focused_pane=st.focused_pane,
        urgent=urgent,
        working=working,
        frame=st.frame,
        hit_map=hit_map,
    )

    show_split = cols >= SPLIT_MIN_COLS
    left_w = max(24, min(46, (inner * 36) // 100)) if show_split else inner
    right_w = (inner - left_w - 1) if show_split else 0
    hit_map.left_x0, hit_map.left_x1 = 1, 1 + left_w

    left_lines, t_scr, a_scr = _render_left_pane(st, left_w, body_h, hit_map)
    cur = next((r for r in st.rows if r.key == st.selected_key), None)
    if show_split and right_w > 0:
        right_lines = _render_right_details(
            cur, st, right_w, body_h, 2 + left_w, hit_map
        )
        sep_v = T.style("│", fg=T.DIVIDER)
        body = [f"{left_lines[i]}{sep_v}{right_lines[i]}" for i in range(body_h)]
    else:
        body = left_lines

    sep, bars, cxy = _render_bottom_bar(
        st,
        cur,
        inner,
        1 + body_h + 1,
        left_w,
        right_w,
        hit_map,
        show_machines=show_machines,
    )
    bottom = _bottom_border(
        cols, note=st.snapshot.error or st.status_note, is_error=bool(st.snapshot.error)
    )
    return RenderedFrame(
        [
            top,
            *(_boxed_line(ln, cols) for ln in body),
            sep,
            *(_boxed_line(b, cols) for b in bars),
            bottom,
        ][:term_rows],
        hit_map,
        t_scr,
        a_scr,
        cxy,
    )
