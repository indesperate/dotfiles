from __future__ import annotations

import textwrap
from typing import TYPE_CHECKING, Any

from ..common import StatusEntry, StatusSnapshot, TabInfo, short_cwd
from .ui import (
    BLUE,
    CYAN,
    CYAN_HI,
    DIVIDER,
    GREEN,
    ICON_CMD,
    ICON_DOT,
    ICON_EDIT,
    ICON_ERR,
    ICON_FOLDER,
    ICON_HOURGLASS,
    ICON_JUMP,
    ICON_LAN_OFF,
    ICON_LOCAL,
    ICON_PLUS,
    ICON_QUESTION,
    ICON_REFRESH,
    ICON_REMOTE,
    ICON_RING,
    ICON_STOP,
    ICON_TAB,
    ICON_TERM,
    ICON_TRASH,
    MAUVE,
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
    ActionBtn,
    DetailHit,
    Seg,
    blend_hex,
    fit_segs,
    lr_segs,
    program_icon,
    segs_width,
    session_segs,
    state_color,
    state_glyph,
    style,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

_BTN_BASE = "#11111b"
_ACTIVE_STATES = frozenset({"blocked", "error", "working", "running", "done", "failed"})
_KIND_ICONS: dict[str, tuple[str, str]] = {
    "permission": (ICON_CMD, YELLOW),
    "command": (ICON_CMD, YELLOW),
    "bash": (ICON_CMD, YELLOW),
    "tool": (ICON_CMD, YELLOW),
    "question": (ICON_QUESTION, YELLOW),
    "input": (ICON_QUESTION, YELLOW),
    "auth": (ICON_QUESTION, YELLOW),
}

_UP, _RIGHT, _DOWN, _LEFT = 1, 2, 4, 8
_BOX_GLYPHS: dict[int, str] = {
    _LEFT | _RIGHT: "─",
    _UP | _DOWN: "│",
    _RIGHT | _DOWN: "┌",
    _LEFT | _DOWN: "┐",
    _RIGHT | _UP: "└",
    _LEFT | _UP: "┘",
    _LEFT | _RIGHT | _DOWN: "┬",
    _LEFT | _RIGHT | _UP: "┴",
    _UP | _DOWN | _RIGHT: "├",
    _UP | _DOWN | _LEFT: "┤",
    _UP | _DOWN | _LEFT | _RIGHT: "┼",
    _RIGHT: "─",
    _LEFT: "─",
    _UP: "│",
    _DOWN: "│",
}

_BTN_PEEK = ActionBtn("p", ICON_TERM, "peek", CYAN, primary=True)
_BTN_JUMP = ActionBtn("↵", ICON_JUMP, "jump", BLUE)
_BTN_STOP = ActionBtn("c", ICON_STOP, "stop", RED)
_BTN_KILL = ActionBtn("x", ICON_TRASH, "kill", RED)
_BTN_REMOVE = ActionBtn("x", ICON_TRASH, "remove", RED)


def actions_for_entry(entry: StatusEntry | None) -> list[ActionBtn]:
    if entry is None:
        return []
    if entry.section == "machine":
        if entry.state in ("unreachable", "needs_login"):
            return [ActionBtn("r", ICON_REFRESH, "retry", CYAN, primary=True)]
        return (
            [ActionBtn("a", ICON_PLUS, "new", GREEN, primary=True)]
            if entry.state == "connected"
            else []
        )

    if entry.section == "session":
        if entry.state == "open":
            return [
                ActionBtn("↵", ICON_JUMP, "open", BLUE, primary=True),
                ActionBtn("t", ICON_TAB, "tab", CYAN),
                ActionBtn("r", ICON_EDIT, "rename", MAUVE),
                ActionBtn("x", ICON_TRASH, "delete", RED),
            ]
        return [
            ActionBtn("↵", ICON_JUMP, "reopen", BLUE, primary=True),
            ActionBtn("x", ICON_TRASH, "delete", RED),
        ]

    if entry.section == "task":
        if entry.state == "running":
            return [_BTN_PEEK, _BTN_JUMP, _BTN_STOP]
        return [
            _BTN_PEEK,
            _BTN_JUMP,
            ActionBtn("r", ICON_REFRESH, "rerun", GREEN),
            _BTN_REMOVE,
        ]

    if entry.state in ("blocked", "error", "working"):
        return [_BTN_PEEK, _BTN_JUMP, _BTN_STOP]
    return [_BTN_PEEK, _BTN_JUMP, _BTN_KILL]


def _button_segs(btn: ActionBtn, *, hovered: bool, pad_icon: str) -> list[Seg]:
    if hovered:
        key_fg, key_bg = _BTN_BASE, btn.color
        body_bg = blend_hex(btn.color, 0.42, _BTN_BASE)
        ic_fg, lbl_fg, lbl_bold = TEXT, TEXT, True
    elif btn.primary:
        key_fg, key_bg = btn.color, blend_hex(btn.color, 0.36, _BTN_BASE)
        body_bg = blend_hex(btn.color, 0.22, _BTN_BASE)
        ic_fg, lbl_fg, lbl_bold = btn.color, TEXT, True
    else:
        key_fg, key_bg = btn.color, blend_hex(btn.color, 0.25, _BTN_BASE)
        body_bg = blend_hex(btn.color, 0.14, _BTN_BASE)
        ic_fg, lbl_fg, lbl_bold = btn.color, TEXT, False
    return [
        Seg(f" {btn.key} ", key_fg, bg=key_bg, bold=True),
        Seg(f"{pad_icon}{btn.icon} ", ic_fg, bg=body_bg, bold=hovered),
        Seg(f"{btn.label} ", lbl_fg, bg=body_bg, bold=lbl_bold),
    ]


def render_action_bar(
    actions: Sequence[ActionBtn], width: int, *, hovered_key: str = ""
) -> tuple[str, list[tuple[int, int, str]]]:
    if not actions:
        return fit_segs([], width), []
    full_w = (
        1
        + sum(
            segs_width(_button_segs(b, hovered=False, pad_icon=" ")) + 1
            for b in actions
        )
        - 1
    )
    pad_icon = " " if full_w <= width else ""

    segs: list[Seg] = [Seg(" ")]
    hits: list[tuple[int, int, str]] = []
    col = 1
    for idx, btn in enumerate(actions):
        is_hov = bool(hovered_key) and btn.key == hovered_key
        btn_segs = _button_segs(btn, hovered=is_hov, pad_icon=pad_icon)
        btn_w = segs_width(btn_segs)
        if col + btn_w > width:
            break
        hits.append((col, col + btn_w - 1, btn.key))
        segs.extend(btn_segs)
        col += btn_w
        if idx + 1 < len(actions) and col + 1 < width:
            segs.append(Seg(" "))
            col += 1
    return fit_segs(segs, width), hits


def _synth_split_tree(panes: Sequence[str]) -> Any:
    if not panes:
        return None
    if len(panes) == 1:
        return panes[0]
    if len(panes) == 2:
        return {"h": True, "bias": 0.5, "one": panes[0], "two": panes[1]}
    mid = len(panes) // 2
    return {
        "h": True,
        "bias": 0.5,
        "one": _synth_split_tree(panes[:mid]),
        "two": _synth_split_tree(panes[mid:]),
    }


def _tree_min_height(node: Any) -> int:
    if isinstance(node, str):
        return 3
    if not isinstance(node, dict):
        return 3
    h1, h2 = _tree_min_height(node.get("one")), _tree_min_height(node.get("two"))
    return max(h1, h2) if node.get("h", True) else h1 + h2 - 1


def _collect_rects(
    node: Any,
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    out: list[tuple[int, int, int, int, str]],
) -> None:
    if isinstance(node, str):
        out.append((x0, y0, x1, y1, node))
        return
    if not isinstance(node, dict):
        return
    one, two = node.get("one"), node.get("two")
    if one is None or two is None:
        _collect_rects(one if one is not None else two, x0, y0, x1, y1, out)
        return
    bias = max(0.25, min(0.75, float(node.get("bias", 0.5))))
    if node.get("h", True):
        if x1 - x0 < 6:
            _collect_rects(one, x0, y0, x1, y1, out)
            return
        mid = max(x0 + 3, min(x1 - 3, x0 + round((x1 - x0) * bias)))
        _collect_rects(one, x0, y0, mid, y1, out)
        _collect_rects(two, mid, y0, x1, y1, out)
    else:
        if y1 - y0 < 4:
            _collect_rects(one, x0, y0, x1, y1, out)
            return
        mid = max(y0 + 2, min(y1 - 2, y0 + round((y1 - y0) * bias)))
        _collect_rects(one, x0, y0, x1, mid, out)
        _collect_rects(two, x0, mid, x1, y1, out)


def _tab_name(tab: TabInfo, index: int, panes_by_hc: dict[str, StatusEntry]) -> str:
    if tab.title:
        return tab.title
    if tab.active_hc_id and (p := panes_by_hc.get(tab.active_hc_id)):
        return p.app or p.title or f"tab {index + 1}"
    return f"tab {index + 1}"


def _pane_label_segs(
    hc_id: str,
    pane: StatusEntry | None,
    *,
    is_active: bool,
    hovered: bool = False,
    frame: int,
) -> list[Seg]:
    hi = hovered or is_active
    if pane is None:
        return [Seg(" "), Seg(hc_id, TEXT if hi else SUB0, bold=hi)]
    ic, ic_col = program_icon(pane.app, pane.title)
    segs = [
        Seg(" "),
        Seg(f"{ic} ", ic_col),
        Seg(pane.title or pane.app or hc_id, TEXT if hi else SUB0, bold=hi),
    ]
    if pane.state in _ACTIVE_STATES:
        sym, scol = state_glyph(pane.state, frame=frame)
        segs.append(Seg(f" {sym} ", scol))
    return segs


def render_tab_minimap(
    tab: TabInfo,
    index: int,
    panes_by_hc: dict[str, StatusEntry],
    width: int,
    *,
    base_y: int = 0,
    max_box_rows: int = 7,
    frame: int = 0,
    hover_key: str = "",
) -> tuple[list[str], list[DetailHit]]:
    if width < 8:
        return [], []
    header = fit_segs(
        [
            Seg(" "),
            Seg(f"{ICON_TAB} ", CYAN if tab.active else OV0),
            Seg(
                _tab_name(tab, index, panes_by_hc),
                TEXT if tab.active else SUB0,
                bold=tab.active,
            ),
        ],
        width,
    )
    box_w = max(6, width - 2)
    tree = tab.splits if tab.splits is not None else _synth_split_tree(tab.panes)
    if tree is None:
        return [header], []
    height = max(3, min(max_box_rows, _tree_min_height(tree)))
    rects: list[tuple[int, int, int, int, str]] = []
    _collect_rects(tree, 0, 0, box_w - 1, height - 1, rects)
    if not rects:
        return [header], []

    mask = [[0] * box_w for _ in range(height)]
    hi = [[False] * box_w for _ in range(height)]
    labels: dict[int, dict[int, tuple[int, str]]] = {}
    hits: list[DetailHit] = []
    hover_bg = blend_hex(CYAN, 0.18, _BTN_BASE)
    for x0, y0, x1, y1, hc_id in rects:
        for x in range(x0, x1):
            mask[y0][x] |= _RIGHT
            mask[y0][x + 1] |= _LEFT
            mask[y1][x] |= _RIGHT
            mask[y1][x + 1] |= _LEFT
        for y in range(y0, y1):
            mask[y][x0] |= _DOWN
            mask[y + 1][x0] |= _UP
            mask[y][x1] |= _DOWN
            mask[y + 1][x1] |= _UP
        pane = panes_by_hc.get(hc_id)
        is_hov = pane is not None and bool(hover_key) and pane.key == hover_key
        if pane is not None:
            hits.append(
                DetailHit(1 + x0, base_y + 1 + y0, 1 + x1, base_y + 1 + y1, pane)
            )
        if is_hov:
            for x in range(x0, x1 + 1):
                hi[y0][x] = True
                hi[y1][x] = True
            for y in range(y0, y1 + 1):
                hi[y][x0] = True
                hi[y][x1] = True
        inner_w = x1 - x0 - 1
        if inner_w > 0 and y0 + 1 < y1:
            segs = _pane_label_segs(
                hc_id,
                pane,
                is_active=(hc_id == tab.active_hc_id),
                hovered=is_hov,
                frame=frame,
            )
            bg = hover_bg if is_hov else None
            labels.setdefault(y0 + 1, {})[x0 + 1] = (
                inner_w,
                fit_segs(segs, inner_w, bg=bg),
            )
            if is_hov:
                blank_inner = fit_segs([], inner_w, bg=hover_bg)
                for ry in range(y0 + 2, y1):
                    labels.setdefault(ry, {})[x0 + 1] = (inner_w, blank_inner)

    rows = [header]
    for y in range(height):
        row_labels = labels.get(y, {})
        parts: list[str] = []
        x = 0
        while x < box_w:
            if (span := row_labels.get(x)) is not None:
                parts.append(span[1])
                x += span[0]
            else:
                m = mask[y][x]
                if m:
                    fg = CYAN if hi[y][x] else DIVIDER
                    parts.append(style(_BOX_GLYPHS.get(m, "─"), fg=fg, bold=hi[y][x]))
                else:
                    parts.append(" ")
                x += 1
        rows.append(f" {''.join(parts)} ")
    return rows, hits


def _render_tab_compact(
    tab: TabInfo,
    index: int,
    panes_by_hc: dict[str, StatusEntry],
    width: int,
    *,
    row_y: int = 0,
    frame: int = 0,
    hover_key: str = "",
) -> tuple[str, list[DetailHit]]:
    segs: list[Seg] = [
        Seg(" "),
        Seg(f"{ICON_TAB} ", CYAN if tab.active else OV0),
        Seg(
            f"{_tab_name(tab, index, panes_by_hc):<8}",
            TEXT if tab.active else SUB0,
            bold=tab.active,
        ),
    ]
    col = segs_width(segs)
    hits: list[DetailHit] = []
    chip_hov_bg = blend_hex(CYAN, 0.24, _BTN_BASE)
    for hc_id in tab.panes:
        if (pane := panes_by_hc.get(hc_id)) is None:
            continue
        ic, ic_col = program_icon(pane.app, pane.title)
        is_hov = bool(hover_key) and pane.key == hover_key
        bg = chip_hov_bg if is_hov else ""
        chip: list[Seg] = [
            Seg(f" {ic} ", TEXT if is_hov else ic_col, bg=bg, bold=is_hov)
        ]
        if pane.state in _ACTIVE_STATES:
            sym, scol = state_glyph(pane.state, frame=frame)
            chip.append(Seg(f"{sym} ", TEXT if is_hov else scol, bg=bg, bold=is_hov))
        cw = segs_width(chip)
        if col + cw <= width:
            hits.append(DetailHit(col, row_y, col + cw - 1, row_y, pane))
        segs.extend(chip)
        col += cw
    return fit_segs(segs, width), hits


def _details_header(
    icon: str,
    icon_color: str,
    title_segs: Sequence[Seg],
    width: int,
    *,
    right_top: Sequence[Seg] = (),
) -> list[str]:
    return [
        lr_segs([Seg(" "), Seg(f"{icon} ", icon_color), *title_segs], right_top, width),
        fit_segs([Seg("─" * width, DIVIDER)], width),
    ]


def _pad_to_height(
    lines: list[str],
    height: int,
    width: int,
    action_line: str,
    *,
    has_actions: bool = True,
) -> list[str]:
    show_div = has_actions and height >= 3
    body_h = max(0, height - (2 if show_div else 1))
    lines = lines[:body_h]
    blank = fit_segs([], width)
    while len(lines) < body_h:
        lines.append(blank)
    if show_div:
        lines.append(fit_segs([Seg("─" * width, DIVIDER)], width))
    lines.append(action_line)
    return lines


def _synth_tabs_from_panes(panes: Sequence[StatusEntry]) -> list[TabInfo]:
    by_tab: dict[str, list[StatusEntry]] = {}
    for p in panes:
        by_tab.setdefault(p.tab_title or "", []).append(p)
    tabs: list[TabInfo] = []
    for idx, (title, group) in enumerate(by_tab.items()):
        if hc_ids := tuple(p.hc_id for p in group if p.hc_id):
            tabs.append(
                TabInfo(
                    title=title,
                    layout="splits",
                    active=(idx == 0),
                    panes=hc_ids,
                    active_hc_id=hc_ids[0],
                )
            )
    return tabs


def _detail_icon(entry: StatusEntry) -> tuple[str, str] | None:
    if entry.kind and (spec := _KIND_ICONS.get(entry.kind.lower())):
        return spec
    if entry.state in ("error", "failed"):
        return (ICON_HOURGLASS, RED)
    if entry.state == "blocked":
        return (ICON_CMD, YELLOW)
    return None


def _wide_progress_segs(
    progress: int, color: str, width: int, *, frame: int = 0, animate: bool = False
) -> list[Seg]:
    pct = max(0, min(100, progress))
    bar_w = max(8, min(28, width - 10))
    full = round((pct / 100.0) * bar_w)
    segs: list[Seg] = [Seg(" ")]
    if full > 0:
        if animate and 0 < pct < 100:
            hi = (frame // 2) % full
            if hi:
                segs.append(Seg("━" * hi, color))
            segs.append(Seg("━", CYAN_HI, bold=True))
            if hi + 1 < full:
                segs.append(Seg("━" * (full - hi - 1), color))
        else:
            segs.append(Seg("━" * full, color))
    if full < bar_w:
        segs.append(Seg("━" * (bar_w - full), SURFACE1))
    segs.append(Seg(f"  {pct}%", color, bold=True))
    return segs


def _render_agent_details(
    entry: StatusEntry,
    snapshot: StatusSnapshot,
    width: int,
    height: int,
    *,
    frame: int,
    hovered_btn: str = "",
) -> tuple[list[str], list[tuple[int, int, str]], list[DetailHit]]:
    ic, ic_col = program_icon(entry.app, entry.title)
    title: list[Seg] = []
    if entry.app:
        title.append(Seg(entry.app, TEXT, bold=True))
        if entry.session:
            title.append(Seg(" › ", SURFACE2))
            title.extend(session_segs(entry.session, bold=False))
    elif entry.session:
        title = session_segs(entry.session)
    else:
        title = [Seg(entry.title or entry.hc_id, TEXT, bold=True)]

    sym, scol = state_glyph(entry.state, frame=frame)
    pill_bg = blend_hex(scol, 0.16, "#0d0d16")
    pill_label = (
        f"{entry.state} {entry.exit_code}"
        if entry.section == "task"
        and entry.state == "failed"
        and entry.exit_code is not None
        else entry.state
    )
    right_top = [
        Seg(f" {sym} ", scol, bg=pill_bg),
        Seg(f"{pill_label} ", scol, bg=pill_bg, bold=True),
    ]
    lines = _details_header(ic, ic_col, title, width, right_top=right_top)
    blank = fit_segs([], width)

    detail = (
        entry.title or entry.hc_id
        if entry.section == "task"
        else entry.msg or entry.title or entry.tab_title
    )
    if detail and detail not in (entry.session, entry.app):
        lines.append(blank)
        accent_col = state_color(entry.state)
        kind_spec = _detail_icon(entry)
        msg_fg = (
            blend_hex(accent_col, 0.88, "#0a0a10")
            if entry.state in ("blocked", "error", "failed")
            else TEXT
        )
        wrap_w = max(12, width - (7 if kind_spec else 4))
        wrapped = textwrap.wrap(
            detail, width=wrap_w, break_long_words=True, break_on_hyphens=False
        ) or [detail]
        for idx, chunk in enumerate(wrapped[:4]):
            row_segs: list[Seg] = [Seg(" ▎ ", accent_col, bold=True)]
            if kind_spec is not None:
                row_segs.append(
                    Seg(f"{kind_spec[0]} ", kind_spec[1]) if idx == 0 else Seg("   ")
                )
            row_segs.append(
                Seg(chunk, msg_fg, bold=(idx == 0 and entry.state == "blocked"))
            )
            lines.append(fit_segs(row_segs, width))

    if (
        entry.section == "task"
        and entry.state == "failed"
        and entry.exit_code is not None
    ):
        lines.append(blank)
        lines.append(
            fit_segs(
                [Seg(" "), Seg(f" {ICON_ERR} exit {entry.exit_code} ", RED, bg=RED_BG)],
                width,
            )
        )

    if entry.progress is not None and entry.state in ("working", "blocked"):
        lines.append(blank)
        lines.append(
            fit_segs(
                _wide_progress_segs(
                    entry.progress,
                    scol,
                    width,
                    frame=frame,
                    animate=(entry.state == "working"),
                ),
                width,
            )
        )

    sub_entries = [
        e
        for e in snapshot.entries
        if e.section == "osc" and e.hc_id == entry.hc_id and e.record_id
    ]
    if sub_entries:
        lines.append(blank)
        for idx, sub in enumerate(sub_entries):
            branch = "╰ " if idx == len(sub_entries) - 1 else "├ "
            sub_sym, sub_col = state_glyph(sub.state, frame=frame)
            sub_segs: list[Seg] = [
                Seg(" "),
                Seg(branch, SURFACE2),
                Seg(f"{sub_sym} ", sub_col),
                Seg(sub.record_id.rsplit("/", 1)[-1], SUB1, bold=True),
            ]
            if sub_detail := sub.msg or sub.title:
                sub_segs.append(Seg(f"  {sub_detail}", OV1))
            lines.append(fit_segs(sub_segs, width))

    meta_segs: list[Seg] = []
    if entry.tab_title:
        meta_segs.extend([Seg(f"{ICON_TAB} ", OV0), Seg(entry.tab_title, SUB0)])
    if cwd := short_cwd(entry.cwd, max_len=max(16, width - 16)):
        if meta_segs:
            meta_segs.append(Seg("   "))
        meta_segs.extend([Seg(f"{ICON_FOLDER} ", OV0), Seg(cwd, OV1)])
    if meta_segs:
        lines.append(blank)
        lines.append(fit_segs([Seg(" "), *meta_segs], width))

    actions = actions_for_entry(entry)
    action_line, hits = render_action_bar(actions, width, hovered_key=hovered_btn)
    return (
        _pad_to_height(lines, height, width, action_line, has_actions=bool(actions)),
        hits,
        [],
    )


def _render_session_details(
    entry: StatusEntry,
    snapshot: StatusSnapshot,
    width: int,
    height: int,
    *,
    frame: int,
    hovered_btn: str = "",
    hovered_detail: str = "",
) -> tuple[list[str], list[tuple[int, int, str]], list[DetailHit]]:
    is_open = entry.state == "open"
    dot_ic, dot_col = (ICON_DOT, GREEN) if is_open else (ICON_RING, SURFACE2)
    right_top = (
        [Seg(f"{ICON_FOLDER} ", OV0), Seg(f"{cwd} ", OV1)]
        if (cwd := short_cwd(entry.cwd, max_len=max(12, width // 2)))
        else []
    )
    lines = _details_header(
        dot_ic,
        dot_col,
        session_segs(entry.session, muted=not is_open),
        width,
        right_top=right_top,
    )
    actions = actions_for_entry(entry)
    footer_h = 2 if (actions and height >= 3) else 1
    avail = max(0, height - footer_h - len(lines))
    panes = snapshot.session_panes.get(entry.session) or []
    panes_by_hc = {p.hc_id: p for p in panes if p.hc_id}
    tabs = snapshot.session_tabs.get(entry.session) or _synth_tabs_from_panes(panes)
    detail_hits: list[DetailHit] = []

    if tabs and avail >= 4:
        used = 0
        for idx, tab in enumerate(tabs):
            remaining = avail - used
            if remaining <= 0:
                break
            rem_tabs = len(tabs) - idx - 1
            if remaining - rem_tabs >= 4:
                max_box = min(7, remaining - rem_tabs - 1)
                block, block_hits = render_tab_minimap(
                    tab,
                    idx,
                    panes_by_hc,
                    width,
                    base_y=len(lines),
                    max_box_rows=max_box,
                    frame=frame,
                    hover_key=hovered_detail,
                )
                if used + len(block) <= avail:
                    lines.extend(block)
                    detail_hits.extend(block_hits)
                    used += len(block)
                    continue
            compact_line, compact_hits = _render_tab_compact(
                tab,
                idx,
                panes_by_hc,
                width,
                row_y=len(lines),
                frame=frame,
                hover_key=hovered_detail,
            )
            lines.append(compact_line)
            detail_hits.extend(compact_hits)
            used += 1
    elif not panes:
        lines.append(fit_segs([Seg("  empty session", OV0)], width))

    action_line, hits = render_action_bar(actions, width, hovered_key=hovered_btn)
    return (
        _pad_to_height(lines, height, width, action_line, has_actions=bool(actions)),
        hits,
        detail_hits,
    )


def _render_machine_details(
    entry: StatusEntry,
    snapshot: StatusSnapshot,
    width: int,
    height: int,
    *,
    hovered_btn: str = "",
    hovered_detail: str = "",
) -> tuple[list[str], list[tuple[int, int, str]], list[DetailHit]]:
    name = entry.title or "local"
    bad = entry.state in ("unreachable", "needs_login")
    scol = state_color(entry.state)
    ic = ICON_LAN_OFF if bad else (ICON_LOCAL if name == "local" else ICON_REMOTE)
    lines = _details_header(
        ic,
        scol if bad else OV1,
        [Seg(name, RED if bad else TEXT, bold=True)],
        width,
        right_top=[Seg(f"{entry.state} ", scol)],
    )
    actions = actions_for_entry(entry)
    footer_h = 2 if (actions and height >= 3) else 1
    max_body = max(0, height - footer_h)
    if entry.msg and len(lines) < max_body:
        lines.append(fit_segs([Seg(f" {entry.msg}", RED if bad else OV1)], width))
    detail_hits: list[DetailHit] = []
    for sess in snapshot.entries:
        if len(lines) >= max_body:
            break
        if sess.section != "session":
            continue
        m_name = sess.session.split(":", 1)[0] if ":" in sess.session else "local"
        if m_name != name:
            continue
        is_open = sess.state == "open"
        is_hov = bool(hovered_detail) and sess.key == hovered_detail
        short = sess.session.split(":", 1)[1] if ":" in sess.session else sess.session
        left = [
            Seg("▎", CYAN, bold=True) if is_hov else Seg(" "),
            Seg(
                f"{ICON_DOT if is_open else ICON_RING} ", GREEN if is_open else SURFACE2
            ),
            Seg(short, TEXT if (is_open or is_hov) else OV1, bold=is_open or is_hov),
        ]
        right = [Seg(f"{sess.live_count} ", OV0)] if sess.live_count else []
        row_y = len(lines)
        lines.append(lr_segs(left, right, width, bg=SEL_BG if is_hov else None))
        detail_hits.append(DetailHit(0, row_y, max(0, width - 1), row_y, sess))
    action_line, hits = render_action_bar(actions, width, hovered_key=hovered_btn)
    return (
        _pad_to_height(lines, height, width, action_line, has_actions=bool(actions)),
        hits,
        detail_hits,
    )


def render_details(
    entry: StatusEntry | None,
    snapshot: StatusSnapshot,
    width: int,
    height: int,
    *,
    frame: int = 0,
    hovered_btn: str = "",
    hovered_detail: str = "",
) -> tuple[list[str], list[tuple[int, int, str]], list[DetailHit]]:
    if width <= 0 or height <= 0:
        return [], [], []
    if entry is None:
        return [fit_segs([], width) for _ in range(height)], [], []
    if entry.section == "machine":
        return _render_machine_details(
            entry,
            snapshot,
            width,
            height,
            hovered_btn=hovered_btn,
            hovered_detail=hovered_detail,
        )
    if entry.section == "session":
        return _render_session_details(
            entry,
            snapshot,
            width,
            height,
            frame=frame,
            hovered_btn=hovered_btn,
            hovered_detail=hovered_detail,
        )
    return _render_agent_details(
        entry, snapshot, width, height, frame=frame, hovered_btn=hovered_btn
    )
