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
    top_tabs: list[tuple[int, int, int, str]] = field(default_factory=list)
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


class _FrameColors(NamedTuple):
    outer_l: str
    sep_r: str
    sep_v: str
    outer_r: str
    h_rail: str
    h_mid: str
    h_right: str
    f_rail: bool
    f_mid: bool
    f_right: bool


def _frame_colors(
    active_col: str, *, show_rail: bool, show_right: bool, in_normal: bool
) -> _FrameColors:
    f_rail = in_normal and show_rail and active_col == "rail"
    f_mid = in_normal and active_col == "middle"
    f_right = in_normal and show_right and active_col == "right"
    fc, bc = T.CYAN, T.BORDER
    return _FrameColors(
        outer_l=fc if (f_rail if show_rail else f_mid) else bc,
        sep_r=fc if (f_rail or f_mid) else bc,
        sep_v=fc if (f_mid or f_right) else bc,
        outer_r=fc if (f_right if show_right else f_mid) else bc,
        h_rail=fc if f_rail else bc,
        h_mid=fc if f_mid else bc,
        h_right=fc if f_right else bc,
        f_rail=f_rail,
        f_mid=f_mid,
        f_right=f_right,
    )


def _global_status_segs(
    errors: int, blocked: int, working: int, done: int, frame: int
) -> list[T.Seg]:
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
    out: list[T.Seg] = []
    if items:
        for i, item in enumerate(items):
            if i:
                out.append(T.Seg("  "))
            out.extend(item)
    else:
        out.append(T.Seg(T.ICON_CHECK, T.GREEN))
    return out


def _machine_badge_segs(m: MachineItem, max_lbl: int) -> list[T.Seg]:
    is_local = m.key == MACHINE_LOCAL
    offline = m.state not in ("connected", "connecting")
    m_icon = (
        T.ICON_LOCAL if is_local else (T.ICON_OFFLINE if offline else T.ICON_REMOTE)
    )
    m_col = T.RED if offline else (T.CYAN if is_local else T.MAUVE)
    return [
        T.Seg(m_icon, m_col),
        T.Seg(
            f"{T.icon_gap(m_icon)}{T.truncate(m.label, max(1, max_lbl))} ",
            T.OV1 if offline else T.SUB1,
            bold=not offline,
        ),
    ]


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
    rail_w: int = 0,
    left_w: int = 0,
    right_w: int = 0,
    fc: _FrameColors | None = None,
    machine_badge: MachineItem | None = None,
) -> str:
    if fc is None:
        fc = _frame_colors(
            "middle",
            show_rail=rail_w > 0,
            show_right=right_w > 0,
            in_normal=False,
        )
    in_tree = focused_pane == HUB_VIEW_TREE
    mach_col = T.CYAN if fc.f_rail else T.SUB1
    sess_col = T.CYAN if (fc.f_mid and in_tree) else (T.TEXT if in_tree else T.SURFACE2)
    status = _global_status_segs(errors, blocked, working, done, frame)

    def _icon_rule(
        width: int,
        *,
        x0: int,
        icon: str,
        icon_col: str,
        icon_bold: bool,
        rule_col: str,
        target: str,
        extra: Sequence[T.Seg] = (),
    ) -> str:
        iw = T.wcswidth(icon)
        if width < 3 + iw:
            return T.style("─" * max(0, width), fg=rule_col)
        hit_map.top_tabs.append((0, x0 + 2, x0 + 2 + iw, target))
        segs = [
            T.Seg("─ ", rule_col),
            T.Seg(icon, icon_col, bold=icon_bold),
            T.Seg(" "),
            *extra,
        ]
        fill = max(0, width - T.segs_width(segs))
        return T.fit_segs([*segs, T.Seg("─" * fill, rule_col)], width)

    def _status_rule(width: int, *, rule_col: str) -> str:
        if width <= 0:
            return ""
        tail = [T.Seg(" "), *status, T.Seg(" ─", rule_col)]
        tw = T.segs_width(tail)
        if tw <= width:
            return T.fit_segs([T.Seg("─" * (width - tw), rule_col), *tail], width)
        return T.fit_segs(tail, width)

    if rail_w > 0 and right_w > 0:
        seg_r = _icon_rule(
            rail_w,
            x0=1,
            icon=T.ICON_REMOTE,
            icon_col=mach_col,
            icon_bold=fc.f_rail,
            rule_col=fc.h_rail,
            target="rail",
        )
        seg_m = _icon_rule(
            left_w,
            x0=2 + rail_w,
            icon=T.ICON_SESSIONS,
            icon_col=sess_col,
            icon_bold=in_tree,
            rule_col=fc.h_mid,
            target=HUB_VIEW_TREE,
        )
        seg_d = _status_rule(right_w, rule_col=fc.h_right)
        return (
            f"{T.style('╭', fg=fc.outer_l)}{seg_r}"
            f"{T.style('┬', fg=fc.sep_r)}{seg_m}"
            f"{T.style('┬', fg=fc.sep_v)}{seg_d}"
            f"{T.style('╮', fg=fc.outer_r)}"
        )

    if right_w > 0:
        extra = (
            _machine_badge_segs(machine_badge, max(3, left_w - 10))
            if machine_badge is not None and left_w >= 14
            else []
        )
        seg_m = _icon_rule(
            left_w,
            x0=1,
            icon=T.ICON_SESSIONS,
            icon_col=sess_col,
            icon_bold=in_tree,
            rule_col=fc.h_mid,
            target=HUB_VIEW_TREE,
            extra=extra,
        )
        seg_d = _status_rule(right_w, rule_col=fc.h_right)
        return (
            f"{T.style('╭', fg=fc.outer_l)}{seg_m}"
            f"{T.style('┬', fg=fc.sep_v)}{seg_d}"
            f"{T.style('╮', fg=fc.outer_r)}"
        )

    inner = max(0, cols - 2)
    left: list[T.Seg] = [T.Seg("─ ", fc.h_mid)]
    iw = T.wcswidth(T.ICON_SESSIONS)
    if inner >= 3 + iw:
        hit_map.top_tabs.append((0, 3, 3 + iw, HUB_VIEW_TREE))
        left.extend([T.Seg(T.ICON_SESSIONS, sess_col, bold=in_tree), T.Seg(" ")])
    if machine_badge is not None and inner >= 18:
        left.extend(_machine_badge_segs(machine_badge, 10))
    right = [T.Seg(" "), *status, T.Seg(" ─", fc.h_mid)]
    fill = max(0, inner - T.segs_width(left) - T.segs_width(right))
    mid = T.fit_segs([*left, T.Seg("─" * fill, fc.h_mid), *right], inner)
    return f"{T.style('╭', fg=fc.outer_l)}{mid}{T.style('╮', fg=fc.outer_r)}"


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


def _box_layout(
    cap: int, *, top_pad_pref: bool, bot_pad_pref: bool, allow_3row: bool
) -> tuple[int, int, int]:
    """Return (box_h, visible_items, top_pad) fitting within `cap` rows."""
    if not allow_3row or cap < 3:
        return 1, max(1, cap), 0
    tp = 1 if top_pad_pref else 0
    bp = 1 if bot_pad_pref else 0
    if (vis := (cap - tp - bp + 1) // 4) >= 1:
        return 3, vis, tp
    return 3, 1, 0


def _surface_bg(
    *,
    is_sel: bool,
    col_focused: bool,
    is_hov: bool,
    is_active: bool = False,
    is_offline: bool = False,
) -> str:
    if is_sel:
        return T.blend_hex(T.CYAN, 0.22 if col_focused else 0.10)
    if is_hov:
        return T.blend_hex(T.CYAN, 0.13)
    if is_offline:
        return T.blend_hex(T.RED, 0.08)
    return T.TILE_ACTIVE_BG if is_active else T.TILE_BG


def _wrap_surface_box(
    inner_segs: Sequence[T.Seg], width: int, *, bg: str, box_h: int
) -> list[str]:
    if width <= 2:
        return [T.fit_segs(inner_segs, width, fill_bg=bg)] * box_h
    inner_w = width - 2
    mid = f" {T.fit_segs(inner_segs, inner_w, fill_bg=bg)} "
    if box_h >= 3:
        pad = f" {T.style(' ' * inner_w, bg=bg)} "
        return [pad, mid, pad]
    return [mid]


def _box_gutter(
    digit: int | None,
    *,
    is_sel: bool,
    is_hov: bool,
    col_focused: bool,
    show_digit: bool,
    bg: str,
    seam: str = "",
) -> list[T.Seg]:
    if is_sel:
        return [
            T.Seg(
                " ▎ ",
                T.CYAN if col_focused else T.SURFACE2,
                bg,
                bold=True,
                ul_color=seam,
            )
        ]
    if show_digit and digit is not None:
        return T.num_box_segs(
            digit, active=col_focused, lifted=is_hov, empty_bg=bg, seam=seam
        )
    return [T.Seg("   ", "", bg, ul_color=seam)]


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


def _render_machine_box(
    m: MachineItem,
    digit: int | None,
    width: int,
    *,
    is_sel: bool,
    is_hov: bool,
    rail_focus: bool,
    frame: int,
    box_h: int,
) -> list[str]:
    is_local = m.key == MACHINE_LOCAL
    offline = m.state not in ("connected", "connecting")
    icon = T.ICON_LOCAL if is_local else (T.ICON_OFFLINE if offline else T.ICON_REMOTE)
    icon_col = T.RED if offline else (T.CYAN if is_local else T.MAUVE)
    bg = _surface_bg(
        is_sel=is_sel,
        col_focused=rail_focus,
        is_hov=is_hov,
        is_offline=offline,
    )
    seam = "#000000" if box_h == 1 else ""
    gutter = _box_gutter(
        digit,
        is_sel=is_sel,
        is_hov=is_hov,
        col_focused=rail_focus,
        show_digit=True,
        bg=bg,
        seam=seam,
    )
    if m.state == "connecting":
        sp = f"{T.SPINNER_FRAMES[frame % len(T.SPINNER_FRAMES)]} "
        badge = [
            T.Seg(f" {sp}", T.YELLOW, bg, ul_color=seam),
            T.Seg(" ", "", bg, ul_color=seam),
        ]
    elif not offline and (
        st_seg := _summary_icon_seg(m.status, bg=bg, frame=frame, ul_color=seam)
    ):
        badge = [st_seg, T.Seg(" ", "", bg, ul_color=seam)]
    else:
        badge = []

    inner_w = max(4, width - 2)
    prefix = [
        T.Seg(" ", "", bg, ul_color=seam),
        *gutter,
        T.Seg(" ", "", bg, ul_color=seam),
        T.Seg(f"{icon}{T.icon_gap(icon)}", icon_col, bg, ul_color=seam),
    ]
    bw = T.segs_width(badge)
    lbl = T.truncate(m.label, max(1, inner_w - T.segs_width(prefix) - bw - 1))
    left = [
        *prefix,
        T.Seg(
            lbl,
            T.TEXT if is_sel else (T.OV1 if offline else T.SUB1),
            bg,
            bold=is_sel,
            ul_color=seam,
        ),
    ]
    pad = max(0, inner_w - T.segs_width(left) - bw)
    inner = [
        *left,
        *([T.Seg(" " * pad, "", bg, ul_color=seam)] if pad else []),
        *badge,
    ]
    return _wrap_surface_box(inner, width, bg=bg, box_h=box_h)


def _render_machine_rail(
    machines: Sequence[MachineItem],
    st: ViewState,
    width: int,
    height: int,
    hit_map: HitMap,
) -> tuple[list[str], int]:
    sel_idx = next((i for i, m in enumerate(machines) if m.key == st.active_machine), 0)
    box_h, vis_cap, top_pad = _box_layout(
        height, top_pad_pref=True, bot_pad_pref=False, allow_3row=height >= 5
    )
    r_scr = _clamp_scroll(sel_idx, st.rail_scroll, len(machines), vis_cap)
    blank = " " * width
    lines: list[str] = [blank] * top_pad
    for pos, m in enumerate(machines[r_scr : r_scr + vis_cap]):
        if pos > 0 and box_h >= 3 and len(lines) < height:
            lines.append(blank)
        idx = r_scr + pos
        digit = idx + 1 if idx < 9 else None
        is_sel = m.key == st.active_machine
        for bl in _render_machine_box(
            m,
            digit,
            width,
            is_sel=is_sel,
            is_hov=m.key == st.hover_rail and not is_sel,
            rail_focus=st.rail_focus,
            frame=st.frame,
            box_h=box_h,
        ):
            if len(lines) >= height:
                break
            hit_map.rail_rows[1 + len(lines)] = m.key
            lines.append(bl)
    lines.extend([blank] * max(0, height - len(lines)))
    return lines[:height], r_scr


def _render_left_box(
    row: LeftRow,
    width: int,
    *,
    is_sel: bool,
    is_hov: bool,
    left_active: bool,
    in_tree: bool,
    frame: int,
    box_h: int,
) -> list[str]:
    e = row.entry
    seam = "#000000" if box_h == 1 else ""
    inner_w = max(4, width - 2)
    if row.kind == "session":
        is_open = e.state == "open"
        bg = _surface_bg(
            is_sel=is_sel,
            col_focused=left_active,
            is_hov=is_hov,
            is_active=is_open,
        )
        gutter = _box_gutter(
            row.digit,
            is_sel=is_sel,
            is_hov=is_hov,
            col_focused=left_active and in_tree,
            show_digit=True,
            bg=bg,
            seam=seam,
        )
        sess_st = _highest_status(st for st, cnt in e.status_counts if cnt > 0)
        badge_seg = _summary_icon_seg(sess_st, bg=bg, frame=frame, ul_color=seam)
        counts = (
            [badge_seg, T.Seg(" ", "", bg, ul_color=seam)]
            if badge_seg is not None
            else []
        )
        cw = T.segs_width(counts)
        _, short = split_session_display(e.session)
        prefix = [
            T.Seg(" ", "", bg, ul_color=seam),
            *gutter,
            T.Seg(" ", "", bg, ul_color=seam),
            T.Seg(
                "● " if is_open else "○ ",
                T.GREEN if is_open else T.SURFACE2,
                bg,
                ul_color=seam,
            ),
        ]
        budget = max(2, inner_w - T.segs_width(prefix) - cw - 1)
        left = [
            *prefix,
            T.Seg(
                T.truncate(short, budget),
                T.TEXT if (is_open or is_sel) else T.OV1,
                bg,
                bold=is_open or is_sel,
                ul_color=seam,
            ),
        ]
        pad = max(0, inner_w - T.segs_width(left) - cw)
        inner = [
            *left,
            *([T.Seg(" " * pad, "", bg, ul_color=seam)] if pad else []),
            *counts,
        ]
        return _wrap_surface_box(inner, width, bg=bg, box_h=box_h)

    bg = _surface_bg(
        is_sel=is_sel,
        col_focused=left_active,
        is_hov=is_hov,
        is_active=e.is_open,
    )
    gutter = _box_gutter(
        row.digit,
        is_sel=is_sel,
        is_hov=is_hov,
        col_focused=left_active and not in_tree,
        show_digit=True,
        bg=bg,
        seam=seam,
    )
    g, gc = T.state_glyph(e.state, frame)
    pi, pc = T.program_icon(e.app or e.title)
    label = e.title if e.section == "task" else (e.app or e.title or e.hc_id)
    prefix = [
        T.Seg(" ", "", bg, ul_color=seam),
        *gutter,
        T.Seg(" ", "", bg, ul_color=seam),
        T.Seg(f"{g} ", gc, bg, ul_color=seam),
        T.Seg(f"{pi}{T.icon_gap(pi)}", pc, bg, ul_color=seam),
    ]
    txt = T.truncate(label, max(1, inner_w - T.segs_width(prefix) - 1))
    inner = [
        *prefix,
        T.Seg(
            txt,
            T.TEXT if (e.is_open or is_sel) else T.OV1,
            bg,
            bold=e.is_open or is_sel,
            ul_color=seam,
        ),
    ]
    return _wrap_surface_box(inner, width, bg=bg, box_h=box_h)


def _render_left_pane(
    st: ViewState, width: int, height: int, hit_map: HitMap
) -> tuple[list[str], int, int]:
    sess_pairs = [(i, r) for i, r in enumerate(st.rows) if r.pane == HUB_VIEW_TREE]
    prog_pairs = [(i, r) for i, r in enumerate(st.rows) if r.pane == HUB_VIEW_INBOX]
    avail = max(2, height - 1)
    use_3row = avail >= 8
    if use_3row:
        s_want = (1 + len(sess_pairs) * 4) if sess_pairs else 3
        p_want = (len(prog_pairs) * 4) if prog_pairs else 2
    else:
        s_want = max(1, len(sess_pairs))
        p_want = max(1, len(prog_pairs))

    if s_want + p_want <= avail:
        s_cap, p_cap = s_want, avail - s_want
    else:
        s_cap = min(s_want, max(min(s_want, avail // 2), avail - p_want))
        p_cap = max(1, avail - s_cap)

    s_box_h, s_vis, s_tp = _box_layout(
        s_cap, top_pad_pref=True, bot_pad_pref=True, allow_3row=use_3row
    )
    p_box_h, p_vis, p_tp = _box_layout(
        p_cap, top_pad_pref=True, bot_pad_pref=False, allow_3row=use_3row
    )

    sel_s = next(
        (p for p, (_, r) in enumerate(sess_pairs) if r.key == st.selected_key), None
    )
    sel_p = next(
        (p for p, (_, r) in enumerate(prog_pairs) if r.key == st.selected_key), None
    )
    t_scr = _clamp_scroll(sel_s, st.tree_scroll, len(sess_pairs), s_vis)
    a_scr = _clamp_scroll(sel_p, st.agent_scroll, len(prog_pairs), p_vis)
    in_tree = st.focused_pane == HUB_VIEW_TREE
    left_active = not st.detail_focus and not st.rail_focus
    blank = " " * width
    lines: list[str] = []

    def _add_box(row_idx: int, r: LeftRow, *, box_h: int, limit: int) -> None:
        is_sel = r.key == st.selected_key
        for bl in _render_left_box(
            r,
            width,
            is_sel=is_sel,
            is_hov=r.key == st.hover_left and not is_sel,
            left_active=left_active,
            in_tree=in_tree,
            frame=st.frame,
            box_h=box_h,
        ):
            if len(lines) >= limit:
                break
            hit_map.left_rows[1 + len(lines)] = row_idx
            lines.append(bl)

    lines.extend([blank] * min(s_tp, s_cap))
    if not sess_pairs:
        if len(lines) < s_cap:
            lines.append(
                T.fit_segs(
                    [T.Seg("  a", T.PEACH, bold=True), T.Seg("  new session", T.OV1)],
                    width,
                )
            )
    else:
        for pos, (row_idx, r) in enumerate(sess_pairs[t_scr : t_scr + s_vis]):
            if pos > 0 and s_box_h >= 3 and len(lines) < s_cap:
                lines.append(blank)
            _add_box(row_idx, r, box_h=s_box_h, limit=s_cap)
    lines.extend([blank] * max(0, s_cap - len(lines)))

    prog_col = (
        T.CYAN
        if (left_active and not in_tree)
        else (T.TEXT if not in_tree else T.SURFACE2)
    )
    div_y = 1 + len(lines)
    hit_map.top_tabs.append(
        (
            div_y,
            hit_map.left_x0 + 2,
            hit_map.left_x0 + 2 + T.wcswidth(T.ICON_PROGRAMS),
            HUB_VIEW_INBOX,
        )
    )
    div = [
        T.Seg("─ ", T.DIVIDER),
        T.Seg(T.ICON_PROGRAMS, prog_col, bold=not in_tree),
        T.Seg(" "),
    ]
    lines.append(
        T.fit_segs(
            [*div, T.Seg("─" * max(0, width - T.segs_width(div)), T.DIVIDER)], width
        )
    )

    lines.extend([blank] * min(p_tp, max(0, height - len(lines))))
    if not prog_pairs:
        if len(lines) < height:
            lines.append(
                T.fit_segs(
                    [
                        T.Seg("  "),
                        T.Seg(T.ICON_CHECK, T.GREEN),
                        T.Seg(" all clear", T.OV1),
                    ],
                    width,
                )
            )
    else:
        for pos, (row_idx, r) in enumerate(prog_pairs[a_scr : a_scr + p_vis]):
            if pos > 0 and p_box_h >= 3 and len(lines) < height:
                lines.append(blank)
            if len(lines) >= height:
                break
            _add_box(row_idx, r, box_h=p_box_h, limit=height)
    lines.extend([blank] * max(0, height - len(lines)))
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
    footer_line = T.fit_segs(
        [T.Seg(" "), *cwd_chip, T.Seg(" " * gap), *sess_chip, T.Seg(" ")], width
    )
    if height <= 1:
        if not is_sess and e.session:
            sx0 = x_offset + 1 + cw + gap
            hit_map.session_chip = (1, sx0, sx0 + sw, e.session)
        return [footer_line]

    status_lines: list[str] = []
    if is_sess:
        active_counts = [(s, c) for s, c in e.status_counts if s != "idle" and c > 0]
        if active_counts:
            pills: list[T.Seg] = [T.Seg(" ")]
            for i, (s, c) in enumerate(active_counts):
                if i:
                    pills.append(T.Seg(" "))
                g, _ = T.state_glyph(s, st.frame)
                pills.extend(T.chip_segs(g, f"{c} {s}", color=T.state_color(s)))
            status_lines.append(T.fit_segs(pills, width))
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
        status_lines.append(T.fit_segs(st_segs, width))

        if detail := (
            e.title
            if row.kind == "task"
            else (e.msg or (e.title if e.title != e.app else ""))
        ):
            status_lines.append(blank)
            cbg = T.blend_hex(scol, 0.11)
            status_lines.extend(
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
            status_lines.append(blank)
            pct = T.chip_segs(g, f"{e.progress}%", color=scol)
            bw = max(8, min(28, inner_w - T.segs_width(pct) - 2))
            filled = max(0, min(bw, round((e.progress / 100.0) * bw)))
            status_lines.append(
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
            status_lines.append(blank)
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
                status_lines.append(T.fit_segs(segs, width))

    tabs, panes_by_hc = tabs_and_panes_for_row(row, st.snapshot)
    focus_idx = st.detail_sel_idx if st.detail_focus else -1
    divider = T.style("─" * width, fg=T.DIVIDER)

    tiles_min = 2 if (tabs and height >= 5) else 0
    if height == 2:
        bottom_block = [divider, footer_line]
    else:
        need_blank = (
            1 if (status_lines and height >= len(status_lines) + tiles_min + 4) else 0
        )
        max_status = max(0, height - tiles_min - 2 - need_blank)
        trimmed = status_lines[:max_status]
        if trimmed and need_blank:
            bottom_block = [divider, *trimmed, blank, footer_line]
        elif trimmed:
            bottom_block = [divider, *trimmed, footer_line]
        else:
            bottom_block = [divider, footer_line]

    min_gap = 1 if height > len(bottom_block) + 2 else 0
    tiles_avail = max(0, height - len(bottom_block) - min_gap)
    t_lines, tiles = render_tabs_tiles(
        tabs,
        panes_by_hc,
        session=e.session,
        width=inner_w,
        avail_height=tiles_avail,
        y_offset=1,
        x_offset=x_offset + 1,
        detail_focus=st.detail_focus,
        focus_idx=focus_idx,
        hover_key=st.hover_detail,
        highlight_hc_id="" if is_sess else e.hc_id,
        frame=st.frame,
    )
    hit_map.tiles = tiles
    tile_rows = [f" {tl} " for tl in t_lines]
    mid_gap = max(0, height - len(tile_rows) - len(bottom_block))
    lines = [*tile_rows, *([blank] * mid_gap), *bottom_block][:height]
    if not is_sess and e.session:
        sx0 = x_offset + 1 + cw + gap
        hit_map.session_chip = (height, sx0, sx0 + sw, e.session)
    return lines


def _render_bottom_bar(
    st: ViewState,
    cur: LeftRow | None,
    machines: Sequence[MachineItem],
    inner_w: int,
    bar_y: int,
    rail_w: int,
    left_w: int,
    right_w: int,
    fc: _FrameColors,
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
                T.Seg("├", fc.outer_l),
                T.Seg("─" * rail_w, fc.h_rail),
                T.Seg("┴", fc.sep_r),
                T.Seg("─" * left_w, fc.h_mid),
                T.Seg("┴", fc.sep_v),
                T.Seg("─" * right_w, fc.h_right),
                T.Seg("┤", fc.outer_r),
            ]
        )
    elif right_w > 0:
        sep = T.render_segs(
            [
                T.Seg("├", fc.outer_l),
                T.Seg("─" * left_w, fc.h_mid),
                T.Seg("┴", fc.sep_v),
                T.Seg("─" * right_w, fc.h_right),
                T.Seg("┤", fc.outer_r),
            ]
        )
    else:
        sep = T.render_segs(
            [
                T.Seg("├", fc.outer_l),
                T.Seg("─" * inner_w, fc.h_mid),
                T.Seg("┤", fc.outer_r),
            ]
        )
    return sep, [bar], None


def _boxed_line(
    ln: str, cols: int, *, left_col: str = T.BORDER, right_col: str = T.BORDER
) -> str:
    vl = T.style("│", fg=left_col)
    vr = T.style("│", fg=right_col)
    return f"{vl}{ln}\x1b[{cols}G{vr}\x1b[K"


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

    if show_rail:
        rail_w = max(20, min(24, (inner * 20) // 100))
        rem = inner - rail_w - 1
        left_w = max(20, min(40, (rem * 36) // 100))
        right_w = rem - left_w - 1
        hit_map.rail_x0, hit_map.rail_x1 = 1, 1 + rail_w
        hit_map.left_x0, hit_map.left_x1 = 2 + rail_w, 2 + rail_w + left_w
        right_x0 = 3 + rail_w + left_w
    else:
        rail_w = 0
        show_split = cols >= SPLIT_MIN_COLS
        left_w = max(24, min(46, (inner * 36) // 100)) if show_split else inner
        right_w = (inner - left_w - 1) if show_split else 0
        hit_map.left_x0, hit_map.left_x1 = 1, 1 + left_w
        right_x0 = 2 + left_w

    active_col = (
        "rail"
        if (st.rail_focus and show_rail)
        else ("right" if (st.detail_focus and right_w > 0) else "middle")
    )
    fc = _frame_colors(
        active_col,
        show_rail=show_rail,
        show_right=right_w > 0,
        in_normal=st.mode == Mode.NORMAL,
    )
    top = _top_border(
        cols,
        focused_pane=st.focused_pane,
        errors=errors,
        blocked=blocked,
        working=working,
        done=done,
        frame=st.frame,
        hit_map=hit_map,
        rail_w=rail_w,
        left_w=left_w,
        right_w=right_w,
        fc=fc,
        machine_badge=active_m if (not show_rail and len(machines) > 1) else None,
    )

    if show_rail:
        rail_lines, r_scr = _render_machine_rail(machines, st, rail_w, body_h, hit_map)
    else:
        r_scr = 0
        rail_lines = []

    left_lines, t_scr, a_scr = _render_left_pane(st, left_w, body_h, hit_map)
    cur = next((r for r in st.rows if r.key == st.selected_key), None)
    if right_w > 0:
        right_lines = _render_right_details(cur, st, right_w, body_h, right_x0, hit_map)
        sep_v = T.style("│", fg=fc.sep_v)
        if show_rail:
            sep_r = T.style("│", fg=fc.sep_r)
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
        fc,
        hit_map,
    )
    bottom = _bottom_border(
        cols, note=st.snapshot.error or st.status_note, is_error=bool(st.snapshot.error)
    )
    return RenderedFrame(
        [
            top,
            *(
                _boxed_line(ln, cols, left_col=fc.outer_l, right_col=fc.outer_r)
                for ln in body
            ),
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
