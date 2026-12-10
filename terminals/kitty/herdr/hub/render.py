from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Literal, NamedTuple

from ..common import (
    HUB_VIEW_INBOX,
    HUB_VIEW_TREE,
    INBOX_SECTIONS,
    StatusEntry,
    StatusSnapshot,
    TabInfo,
    addr_machine,
    short_cwd,
    split_session_display,
)
from . import theme as T
from .tiles import Tile, render_tabs_tiles

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

SPLIT_MIN_COLS = 64
RAIL_MIN_COLS = 76
MACHINE_LOCAL = ""


class Mode(StrEnum):
    NORMAL = "normal"
    PROMPT = "prompt"
    CONFIRM_RM = "confirm_rm"


class MachineItem(NamedTuple):
    key: str  # "" = local, else remote machine name
    label: str
    state: str  # "connected" | "connecting" | "unreachable" | ...
    status: str = ""  # "error" | "blocked" | "working" | "done" | ""


class LeftRow(NamedTuple):
    key: str
    pane: str  # HUB_VIEW_TREE | HUB_VIEW_INBOX
    kind: str  # "session" | "osc" | "task"
    entry: StatusEntry
    digit: int | None


@dataclass
class PromptState:
    kind: Literal["new", "rename", "add_machine", "rename_machine"]
    machine: str | None
    session_key: str = ""
    text: str = ""
    error: str = ""


@dataclass
class ConfirmState:
    kind: Literal["session", "program", "pane", "tab", "machine"]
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
    active_machine: str = MACHINE_LOCAL
    rail_focus: bool = False
    hover_rail: str | None = None
    rail_scroll: int = 0


@dataclass
class HitMap:
    top_tabs: list[tuple[int, int, str]] = field(default_factory=list)
    rail_rows: dict[int, str] = field(default_factory=dict)
    left_rows: dict[int, int] = field(default_factory=dict)
    session_chip: tuple[int, int, int, str] | None = None
    tiles: list[Tile] = field(default_factory=list)
    buttons: list[tuple[int, int, int, str]] = field(default_factory=list)
    rail_x0: int = 0
    rail_x1: int = 0
    left_x0: int = 1
    left_x1: int = 1


@dataclass
class RenderedFrame:
    lines: list[str]
    hit_map: HitMap
    tree_scroll: int
    agent_scroll: int
    cursor_xy: tuple[int, int] | None = None
    rail_scroll: int = 0


def entry_machine(entry: StatusEntry) -> str:
    if entry.session:
        return split_session_display(entry.session)[0] or MACHINE_LOCAL
    if entry.hc_id:
        return addr_machine(entry.hc_id) or MACHINE_LOCAL
    return MACHINE_LOCAL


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


_SUMMARY_RANK: dict[str, tuple[int, str]] = {
    "error": (4, "error"),
    "failed": (4, "error"),
    "blocked": (3, "blocked"),
    "working": (2, "working"),
    "running": (2, "working"),
    "done": (1, "done"),
    "finished": (1, "done"),
}


def _highest_status(states: Iterable[str]) -> str:
    best_rank, best_state = 0, ""
    for st in states:
        if (spec := _SUMMARY_RANK.get(st)) is not None and spec[0] > best_rank:
            best_rank, best_state = spec
    return best_state


def build_machine_items(snapshot: StatusSnapshot) -> list[MachineItem]:
    by_machine: dict[str, list[str]] = {}
    for e in _primary_inbox_entries(snapshot):
        by_machine.setdefault(entry_machine(e), []).append(e.state)
    remote_states: dict[str, str] = {
        name: state for name, state in snapshot.machines if name
    }
    for e in snapshot.entries:
        if (m := entry_machine(e)) and m not in remote_states:
            remote_states[m] = "connected"
    return [
        MachineItem(
            MACHINE_LOCAL,
            "local",
            "connected",
            _highest_status(by_machine.get(MACHINE_LOCAL, ())),
        ),
        *(
            MachineItem(
                name,
                name,
                state,
                ""
                if state not in ("connected", "connecting")
                else _highest_status(by_machine.get(name, ())),
            )
            for name, state in remote_states.items()
        ),
    ]


def build_left_rows(
    snapshot: StatusSnapshot, *, machine: str = MACHINE_LOCAL
) -> list[LeftRow]:
    sess = [
        e
        for e in snapshot.entries
        if e.section == "session" and entry_machine(e) == machine
    ]
    progs = [e for e in _primary_inbox_entries(snapshot) if entry_machine(e) == machine]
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
    row: LeftRow | None,
    *,
    detail_focus: bool,
    snapshot: StatusSnapshot,
    rail_focus: bool = False,
    active_machine: str = MACHINE_LOCAL,
) -> list[T.ActionBtn]:
    if rail_focus:
        btns = [T.ActionBtn("a", T.ICON_PLUS, "add", T.GREEN, True)]
        if active_machine != MACHINE_LOCAL:
            btns.extend(
                [
                    T.ActionBtn("r", T.ICON_EDIT, "rename", T.MAUVE),
                    T.ActionBtn("x", T.ICON_TRASH, "delete", T.RED),
                ]
            )
        return btns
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


def snapshot_counts(snapshot: StatusSnapshot) -> tuple[int, int, int, int]:
    errors = blocked = working = done = 0
    for e in _primary_inbox_entries(snapshot):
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


def has_animated_entries(snapshot: StatusSnapshot) -> bool:
    if any(state == "connecting" for _, state in snapshot.machines):
        return True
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
    errors: int,
    blocked: int,
    working: int,
    done: int,
    frame: int,
    hit_map: HitMap,
    machine_badge: MachineItem | None = None,
) -> str:
    in_tree = focused_pane == HUB_VIEW_TREE
    bolt_col = T.RED if errors else (T.YELLOW if blocked else T.CYAN)
    left = [
        T.Seg("╭─ ", T.BORDER),
        T.Seg(T.ICON_BOLT, bolt_col),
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

    if machine_badge is not None:
        is_local = machine_badge.key == MACHINE_LOCAL
        offline = machine_badge.state not in ("connected", "connecting")
        m_icon = (
            T.ICON_LOCAL if is_local else (T.ICON_OFFLINE if offline else T.ICON_REMOTE)
        )
        m_col = T.RED if offline else (T.CYAN if is_local else T.MAUVE)
        left.extend(
            [
                T.Seg(" "),
                T.Seg(m_icon, m_col),
                T.Seg(
                    f"{T.icon_gap(m_icon)}{T.truncate(machine_badge.label, 12)} ",
                    T.OV1 if offline else T.SUB1,
                    bold=not offline,
                ),
            ]
        )

    sp = f"{T.SPINNER_FRAMES[frame % len(T.SPINNER_FRAMES)]} "
    items: list[list[T.Seg]] = []
    if errors:
        items.append([T.Seg(T.ICON_ERR, T.RED), T.Seg(f" {errors}", T.SUB1)])
    if blocked:
        items.append([T.Seg(T.ICON_WARN, T.YELLOW), T.Seg(f" {blocked}", T.SUB1)])
    if working:
        items.append([T.Seg(sp, T.CYAN), T.Seg(str(working), T.SUB1)])
    if done:
        items.append([T.Seg(T.ICON_CHECK, T.GREEN), T.Seg(f" {done}", T.SUB1)])

    right = [T.Seg(" ")]
    if items:
        for i, item in enumerate(items):
            if i:
                right.append(T.Seg("  "))
            right.extend(item)
    else:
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


def _summary_icon_seg(
    status: str, *, bg: str, frame: int, ul_color: str = ""
) -> T.Seg | None:
    if status == "error":
        return T.Seg(f" {T.ICON_BELL}", T.RED, bg, bold=True, ul_color=ul_color)
    if status == "blocked":
        col = T.YELLOW if (frame % 12) < 9 else T.blend_hex(T.YELLOW, 0.55)
        return T.Seg(f" {T.ICON_BELL}", col, bg, bold=True, ul_color=ul_color)
    if status == "working":
        sp = f"{T.SPINNER_FRAMES[frame % len(T.SPINNER_FRAMES)]} "
        return T.Seg(f" {sp}", T.CYAN, bg, ul_color=ul_color)
    if status == "done":
        return T.Seg(f" {T.ICON_CHECK}", T.GREEN, bg, ul_color=ul_color)
    return None


def _render_machine_pill(
    m: MachineItem,
    width: int,
    *,
    is_sel: bool,
    is_hov: bool,
    rail_focus: bool,
    frame: int,
) -> str:
    is_local = m.key == MACHINE_LOCAL
    offline = m.state not in ("connected", "connecting")
    icon = T.ICON_LOCAL if is_local else (T.ICON_OFFLINE if offline else T.ICON_REMOTE)
    accent = T.RED if offline else (T.CYAN if is_local else T.MAUVE)
    seam = "#000000"

    if is_sel:
        cap_fg, cap_bg = T.BASE, accent
        body_bg = T.blend_hex(accent, 0.26 if rail_focus else 0.16)
        label_fg, label_bold = T.TEXT, True
    elif is_hov:
        cap_fg, cap_bg = accent, T.blend_hex(accent, 0.30)
        body_bg = T.TILE_ACTIVE_BG
        label_fg, label_bold = T.TEXT, False
    else:
        cap_fg = accent if not offline else T.blend_hex(T.RED, 0.78)
        cap_bg = T.blend_hex(accent, 0.16)
        body_bg = T.blend_hex(T.RED, 0.08) if offline else T.TILE_BG
        label_fg, label_bold = (T.OV1 if offline else T.SUB1), False

    cap = [T.Seg(f" {icon}", cap_fg, cap_bg, bold=is_sel, ul_color=seam)]
    if m.state == "connecting":
        sp = f"{T.SPINNER_FRAMES[frame % len(T.SPINNER_FRAMES)]} "
        badge = [T.Seg(f" {sp}", T.YELLOW, body_bg, ul_color=seam)]
    elif not offline and (
        st_seg := _summary_icon_seg(m.status, bg=body_bg, frame=frame, ul_color=seam)
    ):
        badge = [st_seg]
    else:
        badge = [T.Seg(" ", "", body_bg, ul_color=seam)]

    inner_w = max(4, width - 2)
    cap_w, badge_w = T.segs_width(cap), T.segs_width(badge)
    lbl = T.truncate(m.label, max(1, inner_w - cap_w - 1 - badge_w))
    body_left = [
        T.Seg(" ", "", body_bg, ul_color=seam),
        T.Seg(lbl, label_fg, body_bg, bold=label_bold, ul_color=seam),
    ]
    pad_w = max(0, inner_w - cap_w - T.segs_width(body_left) - badge_w)
    pill = [
        *cap,
        *body_left,
        *([T.Seg(" " * pad_w, "", body_bg, ul_color=seam)] if pad_w else []),
        *badge,
    ]
    return T.fit_segs([T.Seg(" "), *pill, T.Seg(" ")], width)


def _render_machine_rail(
    machines: Sequence[MachineItem],
    st: ViewState,
    width: int,
    height: int,
    hit_map: HitMap,
) -> tuple[list[str], int]:
    sel_idx = next((i for i, m in enumerate(machines) if m.key == st.active_machine), 0)
    r_scr = _clamp_scroll(sel_idx, st.rail_scroll, len(machines), height)
    lines: list[str] = []
    for m in machines[r_scr : r_scr + height]:
        hit_map.rail_rows[1 + len(lines)] = m.key
        is_sel = m.key == st.active_machine
        lines.append(
            _render_machine_pill(
                m,
                width,
                is_sel=is_sel,
                is_hov=m.key == st.hover_rail and not is_sel,
                rail_focus=st.rail_focus,
                frame=st.frame,
            )
        )
    lines.extend([" " * width] * max(0, height - len(lines)))
    return lines[:height], r_scr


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
        sess_st = _highest_status(st for st, cnt in e.status_counts if cnt > 0)
        badge_seg = _summary_icon_seg(sess_st, bg=bg, frame=frame)
        counts = [badge_seg, T.Seg(" ", "", bg)] if badge_seg is not None else []
        cw = T.segs_width(counts)
        _, short = split_session_display(e.session)
        prefix = [
            T.Seg(" ", "", bg),
            *gutter,
            T.Seg(" ", "", bg),
            T.Seg("● " if is_open else "○ ", T.GREEN if is_open else T.SURFACE2, bg),
        ]
        budget = max(2, width - T.segs_width(prefix) - cw - 1)
        left = [
            *prefix,
            T.Seg(
                T.truncate(short, budget),
                T.TEXT if is_open else T.OV1,
                bg,
                bold=is_open,
            ),
        ]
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
    in_tree = st.focused_pane == HUB_VIEW_TREE
    left_active = not st.detail_focus and not st.rail_focus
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

    sess_chip = T.chip_segs(
        "● " if is_open else "○ ",
        T.truncate(short or "session", max(4, inner_w // 2)),
        color=T.GREEN if is_open else T.OV1,
        value=host,
        value_icon=T.ICON_LOCAL if host == "local" else T.ICON_REMOTE,
        value_icon_color=T.CYAN if host == "local" else T.MAUVE,
    )
    sw = T.segs_width(sess_chip)
    cwd_raw = e.cwd or (sess_entry.cwd if sess_entry else "")
    cwd_budget = inner_w - sw - 6
    cwd_chip = (
        T.chip_segs(
            T.ICON_FOLDER,
            short_cwd(cwd_raw, max_len=cwd_budget, remote=bool(machine)),
            color=T.PEACH,
        )
        if cwd_raw and cwd_budget >= 3
        else []
    )
    cw = T.segs_width(cwd_chip)
    gap = max(1 if cw else 0, inner_w - cw - sw)
    if not is_sess and e.session:
        sx0 = x_offset + 1 + cw + gap
        hit_map.session_chip = (1, sx0, sx0 + sw, e.session)
    lines = [
        T.fit_segs(
            [T.Seg(" "), *cwd_chip, T.Seg(" " * gap), *sess_chip, T.Seg(" ")], width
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


def _render_bottom_bar(
    st: ViewState,
    cur: LeftRow | None,
    machines: Sequence[MachineItem],
    inner_w: int,
    bar_y: int,
    rail_w: int,
    left_w: int,
    right_w: int,
    hit_map: HitMap,
) -> tuple[str, list[str], tuple[int, int] | None]:
    if st.mode == Mode.PROMPT and (pr := st.prompt) is not None:
        if pr.kind == "new":
            accent, icon, lbl, ok_lbl = T.GREEN, T.ICON_PLUS, "new", "create"
            val = pr.machine or "local"
            val_icon = T.ICON_REMOTE if pr.machine else T.ICON_LOCAL
            val_col = T.MAUVE if pr.machine else T.CYAN
            ph = "blank = random name"
        elif pr.kind == "rename":
            accent, icon, lbl, ok_lbl = T.MAUVE, T.ICON_EDIT, "rename", "save"
            val = pr.machine or "local"
            val_icon = T.ICON_REMOTE if pr.machine else T.ICON_LOCAL
            val_col = T.MAUVE if pr.machine else T.CYAN
            ph = "session name"
        elif pr.kind == "add_machine":
            accent, icon, lbl, ok_lbl = T.GREEN, T.ICON_PLUS, "add", "add"
            val, val_icon, val_col = "machine", T.ICON_REMOTE, T.MAUVE
            ph = "ssh target [name] (e.g. vps or user@host)"
        else:
            accent, icon, lbl, ok_lbl = T.MAUVE, T.ICON_EDIT, "rename", "save"
            val, val_icon, val_col = pr.machine or "", T.ICON_REMOTE, T.MAUVE
            ph = "machine name"

        ring = T.RED if pr.error else accent
        bg = T.blend_hex(ring, 0.05)
        pill = T.chip_segs(
            icon,
            lbl,
            color=accent,
            value=val,
            value_icon=val_icon,
            value_icon_color=val_col,
        )
        b_ok = T.ActionBtn("↵", T.ICON_CHECK, ok_lbl, accent, True)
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
                (bar_y, ok_x, ok_x + ok_w, "↵"),
                (bar_y, ok_x + ok_w + 1, ok_x + ok_w + 1 + no_w, "esc"),
            ]
        )
        cxy = (min(inner_w, 2 + T.segs_width(left) + cur_off), bar_y)
        bar = T.fit_segs(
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
        return T.style(f"├{'─' * inner_w}┤", fg=T.blend_hex(ring, 0.55)), [bar], cxy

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

    actions = actions_for(
        cur,
        detail_focus=st.detail_focus,
        snapshot=st.snapshot,
        rail_focus=st.rail_focus,
        active_machine=st.active_machine,
    )
    if st.rail_focus and machines:
        pos_txt = (
            f"{next((i + 1 for i, m in enumerate(machines) if m.key == st.active_machine), 1)}"
            f"/{len(machines)}"
        )
    elif st.detail_focus and hit_map.tiles:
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
    if rail_w > 0 and right_w > 0:
        sep = T.render_segs(
            [
                T.Seg("├", T.BORDER),
                T.Seg("─" * rail_w, T.BORDER),
                T.Seg("┴", T.PEACH if st.rail_focus else T.DIVIDER),
                T.Seg("─" * left_w, T.BORDER),
                T.Seg("┴", T.DIVIDER),
                T.Seg("─" * right_w, T.BORDER),
                T.Seg("┤", T.BORDER),
            ]
        )
    elif right_w > 0:
        sep = T.render_segs(
            [
                T.Seg("├", T.BORDER),
                T.Seg("─" * left_w, T.BORDER),
                T.Seg("┴", T.DIVIDER),
                T.Seg("─" * right_w, T.BORDER),
                T.Seg("┤", T.BORDER),
            ]
        )
    else:
        sep = T.style(f"├{'─' * inner_w}┤", fg=T.BORDER)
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
        errors=0,
        blocked=0,
        working=0,
        done=0,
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
    body_h = max(1, term_rows - 4)
    machines = build_machine_items(st.snapshot)
    show_rail = cols >= RAIL_MIN_COLS
    active_m = next((m for m in machines if m.key == st.active_machine), machines[0])
    errors, blocked, working, done = snapshot_counts(st.snapshot)
    top = _top_border(
        cols,
        focused_pane=st.focused_pane,
        errors=errors,
        blocked=blocked,
        working=working,
        done=done,
        frame=st.frame,
        hit_map=hit_map,
        machine_badge=active_m if (not show_rail and len(machines) > 1) else None,
    )

    if show_rail:
        rail_w = max(16, min(21, (inner * 17) // 100))
        rem = inner - rail_w - 1
        left_w = max(20, min(40, (rem * 36) // 100))
        right_w = rem - left_w - 1
        hit_map.rail_x0, hit_map.rail_x1 = 1, 1 + rail_w
        hit_map.left_x0, hit_map.left_x1 = 2 + rail_w, 2 + rail_w + left_w
        right_x0 = 3 + rail_w + left_w
        rail_lines, r_scr = _render_machine_rail(machines, st, rail_w, body_h, hit_map)
    else:
        rail_w = r_scr = 0
        rail_lines = []
        show_split = cols >= SPLIT_MIN_COLS
        left_w = max(24, min(46, (inner * 36) // 100)) if show_split else inner
        right_w = (inner - left_w - 1) if show_split else 0
        hit_map.left_x0, hit_map.left_x1 = 1, 1 + left_w
        right_x0 = 2 + left_w

    left_lines, t_scr, a_scr = _render_left_pane(st, left_w, body_h, hit_map)
    cur = next((r for r in st.rows if r.key == st.selected_key), None)
    if right_w > 0:
        right_lines = _render_right_details(cur, st, right_w, body_h, right_x0, hit_map)
        sep_v = T.style("│", fg=T.DIVIDER)
        if show_rail:
            sep_r = T.style("│", fg=T.PEACH if st.rail_focus else T.DIVIDER)
            body = [
                f"{rail_lines[i]}{sep_r}{left_lines[i]}{sep_v}{right_lines[i]}"
                for i in range(body_h)
            ]
        else:
            body = [f"{left_lines[i]}{sep_v}{right_lines[i]}" for i in range(body_h)]
    else:
        body = left_lines

    sep, bars, cxy = _render_bottom_bar(
        st,
        cur,
        machines,
        inner,
        1 + body_h + 1,
        rail_w,
        left_w,
        right_w,
        hit_map,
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
        rail_scroll=r_scr,
    )
