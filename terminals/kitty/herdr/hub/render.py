from __future__ import annotations

from typing import TYPE_CHECKING

from ..common import HUB_VIEW_INBOX, HUB_VIEW_TREE, split_session_display
from ..snapshot import highest_status, snapshot_counts
from . import theme as T
from .model import (
    MACHINE_LOCAL,
    RAIL_MIN_COLS,
    SPLIT_MIN_COLS,
    FocusCol,
    FrameColors,
    HitMap,
    LeftRow,
    MachineItem,
    Mode,
    RenderedFrame,
    ViewState,
    build_machine_items,
    frame_colors,
    host_visual,
)
from .panels import render_bottom_bar, render_right_details

if TYPE_CHECKING:
    from collections.abc import Sequence


def _global_status_segs(
    errors: int, blocked: int, working: int, done: int, frame: int
) -> list[T.Seg]:
    items: list[list[T.Seg]] = []
    if errors:
        items.append([T.Seg(T.ICON_ERR, T.RED), T.Seg(f" {errors}", T.SUB1)])
    if blocked:
        items.append([T.Seg(T.ICON_WARN, T.YELLOW), T.Seg(f" {blocked}", T.SUB1)])
    if working:
        items.append(
            [T.Seg(T.spinner_glyph(frame), T.CYAN), T.Seg(str(working), T.SUB1)]
        )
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
    offline = m.state not in ("connected", "connecting")
    m_icon, m_col = host_visual(m.key == MACHINE_LOCAL, offline=offline)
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
    fc: FrameColors | None = None,
    machine_badge: MachineItem | None = None,
) -> str:
    if fc is None:
        fc = frame_colors(
            FocusCol.MIDDLE,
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


def _card_layout(cap: int, *, allow_half: bool) -> tuple[int, int]:
    """Return (card_h, visible_items) for ▄/▀ half-block cards (3 rows) or 1-row fallback."""
    if allow_half and cap >= 3:
        return 3, cap // 3
    return 1, max(1, cap)


def _wrap_surface_card(
    inner_segs: Sequence[T.Seg], width: int, *, bg: str, card_h: int
) -> list[str]:
    if width <= 2:
        return [T.fit_segs(inner_segs, width, fill_bg=bg)] * card_h
    inner_w = width - 2
    mid = f" {T.fit_segs(inner_segs, inner_w, fill_bg=bg)} "
    if card_h >= 3:
        top = f" {T.style('▄' * inner_w, fg=bg)} "
        bot = f" {T.style('▀' * inner_w, fg=bg)} "
        return [top, mid, bot]
    return [mid]


def _compose_card_row(
    prefix: Sequence[T.Seg],
    label: str,
    *,
    label_fg: str,
    label_bold: bool,
    badge: Sequence[T.Seg],
    width: int,
    bg: str,
    card_h: int,
    seam: str,
    min_budget: int = 1,
) -> list[str]:
    inner_w = max(4, width - 2)
    bw = T.segs_width(badge)
    budget = max(min_budget, inner_w - T.segs_width(prefix) - bw - 1)
    left = [
        *prefix,
        T.Seg(
            T.truncate(label, budget),
            label_fg,
            bg,
            bold=label_bold,
            ul_color=seam,
        ),
    ]
    pad = max(0, inner_w - T.segs_width(left) - bw) if badge else 0
    inner = [
        *left,
        *([T.Seg(" " * pad, "", bg, ul_color=seam)] if pad else []),
        *badge,
    ]
    return _wrap_surface_card(inner, width, bg=bg, card_h=card_h)


def _summary_icon_seg(
    status: str, *, bg: str, frame: int, ul_color: str = ""
) -> T.Seg | None:
    if status == "error":
        return T.Seg(f" {T.ICON_BELL}", T.RED, bg, bold=True, ul_color=ul_color)
    if status == "blocked":
        return T.Seg(
            f" {T.ICON_BELL}", T.pulse_yellow(frame), bg, bold=True, ul_color=ul_color
        )
    if status == "working":
        return T.Seg(f" {T.spinner_glyph(frame)}", T.CYAN, bg, ul_color=ul_color)
    if status == "done":
        return T.Seg(f" {T.ICON_CHECK}", T.GREEN, bg, ul_color=ul_color)
    return None


def _render_machine_card(
    m: MachineItem,
    digit: int | None,
    width: int,
    *,
    is_sel: bool,
    is_hov: bool,
    rail_focus: bool,
    frame: int,
    card_h: int,
) -> list[str]:
    offline = m.state not in ("connected", "connecting")
    icon, icon_col = host_visual(m.key == MACHINE_LOCAL, offline=offline)
    bg = T.surface_bg(
        is_sel=is_sel,
        col_focused=rail_focus,
        is_hov=is_hov,
        is_offline=offline,
    )
    seam = "#000000" if card_h == 1 else ""
    gutter = T.box_gutter(
        digit,
        is_sel=is_sel,
        is_hov=is_hov,
        col_focused=rail_focus,
        bg=bg,
        seam=seam,
    )
    if m.state == "connecting":
        badge = [
            T.Seg(f" {T.spinner_glyph(frame)}", T.YELLOW, bg, ul_color=seam),
            T.Seg(" ", "", bg, ul_color=seam),
        ]
    elif not offline and (
        st_seg := _summary_icon_seg(m.status, bg=bg, frame=frame, ul_color=seam)
    ):
        badge = [st_seg, T.Seg(" ", "", bg, ul_color=seam)]
    else:
        badge = []

    prefix = [
        T.Seg(" ", "", bg, ul_color=seam),
        *gutter,
        T.Seg(" ", "", bg, ul_color=seam),
        T.Seg(f"{icon}{T.icon_gap(icon)}", icon_col, bg, ul_color=seam),
    ]
    return _compose_card_row(
        prefix,
        m.label,
        label_fg=T.TEXT if is_sel else (T.OV1 if offline else T.SUB1),
        label_bold=is_sel,
        badge=badge,
        width=width,
        bg=bg,
        card_h=card_h,
        seam=seam,
    )


def _render_machine_rail(
    machines: Sequence[MachineItem],
    st: ViewState,
    width: int,
    height: int,
    hit_map: HitMap,
) -> tuple[list[str], int]:
    sel_idx = next((i for i, m in enumerate(machines) if m.key == st.active_machine), 0)
    card_h, vis_cap = _card_layout(height, allow_half=height >= 4)
    r_scr = _clamp_scroll(sel_idx, st.rail_scroll, len(machines), vis_cap)
    blank = " " * width
    rail_focus = st.focus_col == FocusCol.RAIL
    lines: list[str] = []
    for pos, m in enumerate(machines[r_scr : r_scr + vis_cap]):
        idx = r_scr + pos
        digit = idx + 1 if idx < 9 else None
        is_sel = m.key == st.active_machine
        for cl in _render_machine_card(
            m,
            digit,
            width,
            is_sel=is_sel,
            is_hov=m.key == st.hover_rail and not is_sel,
            rail_focus=rail_focus,
            frame=st.frame,
            card_h=card_h,
        ):
            if len(lines) >= height:
                break
            hit_map.rail_rows[1 + len(lines)] = m.key
            lines.append(cl)
    lines.extend([blank] * max(0, height - len(lines)))
    return lines[:height], r_scr


def _render_left_card(
    row: LeftRow,
    width: int,
    *,
    is_sel: bool,
    is_hov: bool,
    left_active: bool,
    in_tree: bool,
    frame: int,
    card_h: int,
) -> list[str]:
    e = row.entry
    seam = "#000000" if card_h == 1 else ""
    if row.kind == "session":
        is_open = e.state == "open"
        bg = T.surface_bg(
            is_sel=is_sel,
            col_focused=left_active,
            is_hov=is_hov,
            is_active=is_open,
        )
        gutter = T.box_gutter(
            row.digit,
            is_sel=is_sel,
            is_hov=is_hov,
            col_focused=left_active and in_tree,
            bg=bg,
            seam=seam,
        )
        sess_st = highest_status(st for st, cnt in e.status_counts if cnt > 0)
        badge_seg = _summary_icon_seg(sess_st, bg=bg, frame=frame, ul_color=seam)
        counts = (
            [badge_seg, T.Seg(" ", "", bg, ul_color=seam)]
            if badge_seg is not None
            else []
        )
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
        return _compose_card_row(
            prefix,
            short,
            label_fg=T.TEXT if (is_open or is_sel) else T.OV1,
            label_bold=is_open or is_sel,
            badge=counts,
            width=width,
            bg=bg,
            card_h=card_h,
            seam=seam,
            min_budget=2,
        )

    bg = T.surface_bg(
        is_sel=is_sel,
        col_focused=left_active,
        is_hov=is_hov,
        is_active=e.is_open,
    )
    gutter = T.box_gutter(
        row.digit,
        is_sel=is_sel,
        is_hov=is_hov,
        col_focused=left_active and not in_tree,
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
    return _compose_card_row(
        prefix,
        label,
        label_fg=T.TEXT if (e.is_open or is_sel) else T.OV1,
        label_bold=e.is_open or is_sel,
        badge=(),
        width=width,
        bg=bg,
        card_h=card_h,
        seam=seam,
    )


def _render_left_pane(
    st: ViewState, width: int, height: int, hit_map: HitMap
) -> tuple[list[str], int, int]:
    sess_pairs = [(i, r) for i, r in enumerate(st.rows) if r.pane == HUB_VIEW_TREE]
    prog_pairs = [(i, r) for i, r in enumerate(st.rows) if r.pane == HUB_VIEW_INBOX]
    avail = max(2, height - 1)
    use_half = avail >= 6
    if use_half:
        s_want = (len(sess_pairs) * 3) if sess_pairs else 3
        p_want = (len(prog_pairs) * 3) if prog_pairs else 2
    else:
        s_want = max(1, len(sess_pairs))
        p_want = max(1, len(prog_pairs))

    if s_want + p_want <= avail:
        s_cap, p_cap = s_want, avail - s_want
    else:
        s_cap = min(s_want, max(min(s_want, avail // 2), avail - p_want))
        p_cap = max(1, avail - s_cap)

    s_card_h, s_vis = _card_layout(s_cap, allow_half=use_half)
    p_card_h, p_vis = _card_layout(p_cap, allow_half=use_half)

    sel_s = next(
        (p for p, (_, r) in enumerate(sess_pairs) if r.key == st.selected_key), None
    )
    sel_p = next(
        (p for p, (_, r) in enumerate(prog_pairs) if r.key == st.selected_key), None
    )
    t_scr = _clamp_scroll(sel_s, st.tree_scroll, len(sess_pairs), s_vis)
    a_scr = _clamp_scroll(sel_p, st.agent_scroll, len(prog_pairs), p_vis)
    in_tree = st.focused_pane == HUB_VIEW_TREE
    left_active = st.focus_col == FocusCol.MIDDLE
    blank = " " * width
    lines: list[str] = []

    def _add_card(row_idx: int, r: LeftRow, *, card_h: int, limit: int) -> None:
        is_sel = r.key == st.selected_key
        for cl in _render_left_card(
            r,
            width,
            is_sel=is_sel,
            is_hov=r.key == st.hover_left and not is_sel,
            left_active=left_active,
            in_tree=in_tree,
            frame=st.frame,
            card_h=card_h,
        ):
            if len(lines) >= limit:
                break
            hit_map.left_rows[1 + len(lines)] = row_idx
            lines.append(cl)

    if not sess_pairs:
        if use_half and s_cap >= 2:
            lines.append(blank)
        if len(lines) < s_cap:
            lines.append(
                T.fit_segs(
                    [T.Seg("  a", T.PEACH, bold=True), T.Seg("  new session", T.OV1)],
                    width,
                )
            )
    else:
        for row_idx, r in sess_pairs[t_scr : t_scr + s_vis]:
            _add_card(row_idx, r, card_h=s_card_h, limit=s_cap)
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

    if not prog_pairs:
        if use_half and len(lines) + 2 <= height:
            lines.append(blank)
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
        for row_idx, r in prog_pairs[a_scr : a_scr + p_vis]:
            if len(lines) >= height:
                break
            _add_card(row_idx, r, card_h=p_card_h, limit=height)
    lines.extend([blank] * max(0, height - len(lines)))
    return lines[:height], t_scr, a_scr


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
    body = [
        T.fit_segs([T.Seg(" "), T.Seg(T.spinner_glyph(frame), T.CYAN)], inner),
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
    machines = st.machines or build_machine_items(st.snapshot)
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
        FocusCol.RAIL
        if (st.focus_col == FocusCol.RAIL and show_rail)
        else (
            FocusCol.RIGHT
            if (st.focus_col == FocusCol.RIGHT and right_w > 0)
            else FocusCol.MIDDLE
        )
    )
    fc = frame_colors(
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
        right_lines = render_right_details(cur, st, right_w, body_h, right_x0, hit_map)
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

    sep, bar, cxy = render_bottom_bar(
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
            _boxed_line(bar, cols),
            bottom,
        ][:term_rows],
        hit_map,
        t_scr,
        a_scr,
        cxy,
        rail_scroll=r_scr,
    )
