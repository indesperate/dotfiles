from __future__ import annotations

from typing import TYPE_CHECKING

from ..common import short_cwd, split_session_display
from . import theme as T
from .model import (
    ConfirmState,
    FocusCol,
    FrameColors,
    HitMap,
    LeftRow,
    MachineItem,
    Mode,
    PromptState,
    ViewState,
    actions_for,
    find_session_entry,
    host_visual,
    sub_agents_for,
    tabs_and_panes_for_row,
)
from .tiles import render_tabs_tiles

if TYPE_CHECKING:
    from collections.abc import Sequence


def _wrap_text(text: str, max_w: int) -> list[str]:
    clean = T.ensure_pua_spacing(" ".join(text.split()))
    if not clean or max_w <= 0:
        return []
    if T.wcswidth(clean) <= max_w:
        return [clean]
    words, cur = clean.split(" "), ""
    for i, w in enumerate(words):
        cand = f"{cur} {w}" if cur else w
        if T.wcswidth(cand) <= max_w:
            cur = cand
            continue
        if cur:
            return [cur, T.truncate(" ".join(words[i:]), max_w)]
        rest = " ".join(words[i + 1 :])
        return (
            [T.truncate(w, max_w), T.truncate(rest, max_w)]
            if rest
            else [T.truncate(w, max_w)]
        )
    return [cur] if cur else []


def _render_status_block(
    row: LeftRow, st: ViewState, *, width: int, inner_w: int, blank: str
) -> list[str]:
    e = row.entry
    status_lines: list[str] = []
    if row.kind == "session":
        active_counts = [(s, c) for s, c in e.status_counts if s != "idle" and c > 0]
        if active_counts:
            pills: list[T.Seg] = [T.Seg(" ")]
            for i, (s, c) in enumerate(active_counts):
                if i:
                    pills.append(T.Seg(" "))
                g, _ = T.state_glyph(s, st.frame)
                pills.extend(T.chip_segs(g, f"{c} {s}", color=T.state_color(s)))
            status_lines.append(T.fit_segs(pills, width))
        return status_lines

    scol = T.state_color(e.state)
    g, _ = T.state_glyph(e.state, st.frame)
    exit_v = (
        f"exit {e.exit_code}"
        if (row.kind == "task" and e.state == "failed" and e.exit_code is not None)
        else ""
    )
    st_segs = [T.Seg(" "), *T.chip_segs(g, e.state, color=scol, value=exit_v)]
    if e.kind and e.kind != "task":
        st_segs.extend([T.Seg(" "), *T.chip_segs(T.ICON_CMD, e.kind, color=T.YELLOW)])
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

    return status_lines


def render_right_details(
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
    host_icon, host_col = host_visual(machine is None)
    inner_w = max(4, width - 2)

    sess_chip = T.chip_segs(
        "● " if is_open else "○ ",
        T.truncate(short or "session", max(4, inner_w // 2)),
        color=T.GREEN if is_open else T.OV1,
        value=host,
        value_icon=host_icon,
        value_icon_color=host_col,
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

    status_lines = _render_status_block(
        row, st, width=width, inner_w=inner_w, blank=blank
    )
    tabs, panes_by_hc = tabs_and_panes_for_row(row, st.snapshot)
    detail_focus = st.focus_col == FocusCol.RIGHT
    focus_idx = st.detail_sel_idx if detail_focus else -1
    divider = T.style("─" * width, fg=T.DIVIDER)
    footer_block = [divider, footer_line]

    tiles_min = 2 if (tabs and height >= 5) else 0
    want_status = (1 + len(status_lines)) if status_lines else 0
    tiles_avail = max(
        0,
        min(
            height - len(footer_block),
            max(tiles_min, height - len(footer_block) - want_status),
        ),
    )
    t_lines, tiles = render_tabs_tiles(
        tabs,
        panes_by_hc,
        session=e.session,
        width=inner_w,
        avail_height=tiles_avail,
        y_offset=1,
        x_offset=x_offset + 1,
        detail_focus=detail_focus,
        focus_idx=focus_idx,
        hover_key=st.hover_detail,
        highlight_hc_id="" if is_sess else e.hc_id,
        frame=st.frame,
    )
    hit_map.tiles = tiles
    tile_rows = [f" {tl} " for tl in t_lines]

    rem = max(0, height - len(tile_rows) - len(footer_block))
    if status_lines and rem >= 2:
        status_block = [divider, *status_lines[: rem - 1]]
    elif status_lines and rem == 1:
        status_block = status_lines[:1]
    else:
        status_block = []

    mid_gap = max(0, height - len(tile_rows) - len(status_block) - len(footer_block))
    lines = [*tile_rows, *status_block, *([blank] * mid_gap), *footer_block][:height]
    if not is_sess and e.session:
        sx0 = x_offset + 1 + cw + gap
        hit_map.session_chip = (height, sx0, sx0 + sw, e.session)
    return lines


def _render_prompt_bar(
    st: ViewState,
    pr: PromptState,
    *,
    inner_w: int,
    bar_y: int,
    hit_map: HitMap,
) -> tuple[str, str, tuple[int, int] | None]:
    if pr.kind in ("new", "rename"):
        is_new = pr.kind == "new"
        accent = T.GREEN if is_new else T.MAUVE
        icon = T.ICON_PLUS if is_new else T.ICON_EDIT
        lbl = "new" if is_new else "rename"
        ok_lbl = "create" if is_new else "save"
        val = pr.machine or "local"
        val_icon, val_col = host_visual(pr.machine is None)
        ph = "blank = random name" if is_new else "session name"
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
    ok_s = T.button_segs(b_ok, hovered=st.hover_btn == "↵")
    no_s = T.button_segs(b_no, hovered=st.hover_btn == "esc")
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
            T.Seg(f" {T.truncate(pr.error, err_max)} ", T.RED, T.TILE_BG, bold=True),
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
    return T.style(f"├{'─' * inner_w}┤", fg=T.blend_hex(ring, 0.55)), bar, cxy


def _render_confirm_bar(
    st: ViewState,
    cf: ConfirmState,
    *,
    inner_w: int,
    bar_y: int,
    hit_map: HitMap,
) -> tuple[str, str, tuple[int, int] | None]:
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
    return T.style(f"├{'─' * inner_w}┤", fg=T.blend_hex(T.RED, 0.55)), bar, None


def _bottom_sep(
    inner_w: int, rail_w: int, left_w: int, right_w: int, fc: FrameColors
) -> str:
    if rail_w > 0 and right_w > 0:
        return T.render_segs(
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
    if right_w > 0:
        return T.render_segs(
            [
                T.Seg("├", fc.outer_l),
                T.Seg("─" * left_w, fc.h_mid),
                T.Seg("┴", fc.sep_v),
                T.Seg("─" * right_w, fc.h_right),
                T.Seg("┤", fc.outer_r),
            ]
        )
    return T.render_segs(
        [
            T.Seg("├", fc.outer_l),
            T.Seg("─" * inner_w, fc.h_mid),
            T.Seg("┤", fc.outer_r),
        ]
    )


def _render_action_bar(
    st: ViewState,
    cur: LeftRow | None,
    machines: Sequence[MachineItem],
    *,
    inner_w: int,
    bar_y: int,
    rail_w: int,
    left_w: int,
    right_w: int,
    fc: FrameColors,
    hit_map: HitMap,
) -> tuple[str, str, tuple[int, int] | None]:
    actions = actions_for(
        cur,
        focus_col=st.focus_col,
        snapshot=st.snapshot,
        active_machine=st.active_machine,
    )
    if st.focus_col == FocusCol.RAIL and machines:
        pos_txt = (
            f"{next((i + 1 for i, m in enumerate(machines) if m.key == st.active_machine), 1)}"
            f"/{len(machines)}"
        )
    elif st.focus_col == FocusCol.RIGHT and hit_map.tiles:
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
    return _bottom_sep(inner_w, rail_w, left_w, right_w, fc), bar, None


def render_bottom_bar(
    st: ViewState,
    cur: LeftRow | None,
    machines: Sequence[MachineItem],
    inner_w: int,
    bar_y: int,
    rail_w: int,
    left_w: int,
    right_w: int,
    fc: FrameColors,
    hit_map: HitMap,
) -> tuple[str, str, tuple[int, int] | None]:
    if st.mode == Mode.PROMPT and (pr := st.prompt) is not None:
        return _render_prompt_bar(st, pr, inner_w=inner_w, bar_y=bar_y, hit_map=hit_map)
    if st.mode == Mode.CONFIRM_RM and (cf := st.confirm) is not None:
        return _render_confirm_bar(
            st, cf, inner_w=inner_w, bar_y=bar_y, hit_map=hit_map
        )
    return _render_action_bar(
        st,
        cur,
        machines,
        inner_w=inner_w,
        bar_y=bar_y,
        rail_w=rail_w,
        left_w=left_w,
        right_w=right_w,
        fc=fc,
        hit_map=hit_map,
    )
