from __future__ import annotations

from typing import Any, NamedTuple

from ..common import split_session_display
from ..hub import theme as T

_INACTIVE_CAP_BG = T.blend_hex(T.PEACH, 0.08)
_INACTIVE_CAP_FG = T.blend_hex(T.PEACH, 0.50)
_HOVER_CAP_BG = T.blend_hex(T.PEACH, 0.28)
_HOVER_BODY_BG = T.blend_hex(T.CYAN, 0.13)
_SESS_CAP_BG = T.blend_hex(T.GREEN, 0.22)
_SESS_LOCAL_BG = T.blend_hex(T.GREEN, 0.12)
_SESS_REMOTE_BG = T.blend_hex(T.MAUVE, 0.12)


class BarTab(NamedTuple):
    tab_id: int
    title: str
    active: bool = False
    status: str = ""  # "" | "blocked" | "error" | "working" | "done"
    status_text: str = ""
    zoomed: bool = False
    needs_attention: bool = False


class BarState(NamedTuple):
    session: str = ""
    tabs: tuple[BarTab, ...] = ()
    errors: int = 0
    blocked: int = 0
    working: int = 0
    done: int = 0
    hub_open: bool = False


class BarHit(NamedTuple):
    x0: int
    x1: int
    kind: str  # "session" | "tab" | "close" | "newtab" | "alerts"
    tab_id: int = 0


class BarRendered(NamedTuple):
    line: str
    hits: tuple[BarHit, ...]
    animated: bool


def bar_state_from_dict(data: dict[str, Any]) -> BarState:
    raw_tabs = data.get("tabs") or ()
    tabs: list[BarTab] = []
    for item in raw_tabs:
        if not isinstance(item, dict):
            continue
        tabs.append(
            BarTab(
                tab_id=int(item.get("tab_id") or 0),
                title=str(item.get("title") or ""),
                active=bool(item.get("active", False)),
                status=str(item.get("status") or ""),
                status_text=str(item.get("status_text") or ""),
                zoomed=bool(item.get("zoomed", False)),
                needs_attention=bool(item.get("needs_attention", False)),
            )
        )
    return BarState(
        session=str(data.get("session") or ""),
        tabs=tuple(tabs),
        errors=int(data.get("errors") or 0),
        blocked=int(data.get("blocked") or 0),
        working=int(data.get("working") or 0),
        done=int(data.get("done") or 0),
        hub_open=bool(data.get("hub_open", False)),
    )


def _is_animated(state: BarState) -> bool:
    if state.working > 0 or state.blocked > 0:
        return True
    return any(t.status in ("working", "blocked") for t in state.tabs)


def _tab_status_seg(tab: BarTab, frame: int, *, bg: str, bold: bool) -> T.Seg | None:
    st = tab.status
    if not st:
        return None
    if st == "working":
        ch = T.SPINNER_FRAMES[frame % len(T.SPINNER_FRAMES)]
        txt = f"{ch} {tab.status_text}" if tab.status_text else ch
        return T.Seg(txt, T.CYAN, bg, bold=bold)
    if st == "blocked":
        col = T.pulse_yellow(frame)
        gap = f"{T.icon_gap(T.ICON_WARN)}{tab.status_text}" if tab.status_text else ""
        return T.Seg(f"{T.ICON_WARN}{gap}", col, bg, bold=bold)
    if st == "error":
        gap = f"{T.icon_gap(T.ICON_ERR)}{tab.status_text}" if tab.status_text else ""
        return T.Seg(f"{T.ICON_ERR}{gap}", T.RED, bg, bold=bold)
    if st == "done":
        gap = f"{T.icon_gap(T.ICON_CHECK)}{tab.status_text}" if tab.status_text else ""
        return T.Seg(f"{T.ICON_CHECK}{gap}", T.GREEN, bg, bold=bold)
    return None


def _build_session_pill(state: BarState, max_w: int, *, hovered: bool) -> list[T.Seg]:
    if max_w < 6:
        return []
    hub_fg = T.CYAN if (hovered or state.hub_open) else T.SUB1
    if not state.session:
        cap_bg = T.blend_hex(
            T.CYAN, 0.34 if hovered else (0.26 if state.hub_open else 0.18)
        )
        return [
            T.Seg(f" {T.ICON_HUB}{T.icon_gap(T.ICON_HUB)}", hub_fg, cap_bg, bold=True),
            T.Seg("hub ", T.TEXT, cap_bg, bold=True),
        ]

    machine, short = split_session_display(state.session)
    is_remote = bool(machine)
    host = machine or "local"
    host_icon = T.ICON_REMOTE if is_remote else T.ICON_LOCAL
    host_col = T.MAUVE if is_remote else T.CYAN

    cap_bg = (
        T.blend_hex(T.CYAN, 0.34)
        if hovered
        else (T.blend_hex(T.CYAN, 0.26) if state.hub_open else _SESS_CAP_BG)
    )
    body_bg = (
        T.blend_hex(T.CYAN, 0.18)
        if hovered
        else (_SESS_REMOTE_BG if is_remote else _SESS_LOCAL_BG)
    )

    hub_prefix = f" {T.ICON_HUB}{T.icon_gap(T.ICON_HUB)}"
    prefix_w = T.wcswidth(hub_prefix) + 2  # + "● "
    host_prefix = f" {host_icon}{T.icon_gap(host_icon)}"
    host_prefix_w = T.wcswidth(host_prefix)

    show_host = max_w >= prefix_w + 4 + host_prefix_w + 4
    if show_host:
        cap_need = prefix_w + T.wcswidth(short) + 1
        host_need = host_prefix_w + T.wcswidth(host) + 1
        if cap_need + host_need > max_w:
            host_budget = max(
                3, min(T.wcswidth(host), max_w - prefix_w - host_prefix_w - 6)
            )
            host = T.truncate(host, host_budget)
            host_need = host_prefix_w + T.wcswidth(host) + 1
            short = T.truncate(short, max(2, max_w - host_need - prefix_w - 1))
    else:
        short = T.truncate(short, max(2, max_w - prefix_w - 1))

    segs = [
        T.Seg(hub_prefix, hub_fg, cap_bg, bold=True),
        T.Seg("● ", T.GREEN, cap_bg, bold=True),
        T.Seg(f"{short} ", T.TEXT, cap_bg, bold=True),
    ]
    if show_host:
        segs.extend(
            [
                T.Seg(host_prefix, host_col, body_bg),
                T.Seg(
                    f"{host} ",
                    T.TEXT if hovered else T.SUB1,
                    body_bg,
                    bold=hovered,
                ),
            ]
        )
    return segs


def _build_alerts_pill(state: BarState, *, hovered: bool, frame: int) -> list[T.Seg]:
    total = state.errors + state.blocked + state.working + state.done
    if total == 0:
        bg = T.blend_hex(T.CYAN, 0.18) if hovered else T.TILE_BG
        return [
            T.Seg(
                f" {T.ICON_PROGRAMS}{T.icon_gap(T.ICON_PROGRAMS)}",
                T.CYAN if hovered else T.OV1,
                bg,
                bold=hovered,
            ),
            T.Seg(f"{T.ICON_CHECK} ", T.GREEN, bg),
        ]

    accent = (
        T.RED
        if state.errors
        else (T.YELLOW if state.blocked else (T.CYAN if state.working else T.GREEN))
    )
    cap_bg = T.blend_hex(T.CYAN, 0.32) if hovered else T.blend_hex(accent, 0.22)
    body_bg = T.blend_hex(T.CYAN, 0.18) if hovered else T.blend_hex(accent, 0.11)
    num_fg = T.TEXT if hovered else T.SUB1

    items: list[list[T.Seg]] = []
    if state.errors:
        items.append(
            [
                T.Seg(T.ICON_ERR, T.RED, body_bg, bold=True),
                T.Seg(
                    f"{T.icon_gap(T.ICON_ERR)}{state.errors}",
                    num_fg,
                    body_bg,
                    bold=hovered,
                ),
            ]
        )
    if state.blocked:
        bcol = T.pulse_yellow(frame)
        items.append(
            [
                T.Seg(T.ICON_WARN, bcol, body_bg, bold=True),
                T.Seg(
                    f"{T.icon_gap(T.ICON_WARN)}{state.blocked}",
                    num_fg,
                    body_bg,
                    bold=hovered,
                ),
            ]
        )
    if state.working:
        items.append(
            [
                T.Seg(T.spinner_glyph(frame), T.CYAN, body_bg),
                T.Seg(str(state.working), num_fg, body_bg, bold=hovered),
            ]
        )
    if state.done:
        items.append(
            [
                T.Seg(T.ICON_CHECK, T.GREEN, body_bg),
                T.Seg(
                    f"{T.icon_gap(T.ICON_CHECK)}{state.done}",
                    num_fg,
                    body_bg,
                    bold=hovered,
                ),
            ]
        )

    segs: list[T.Seg] = [
        T.Seg(
            f" {T.ICON_PROGRAMS}{T.icon_gap(T.ICON_PROGRAMS)}",
            T.CYAN if hovered else accent,
            cap_bg,
            bold=True,
        ),
        T.Seg(" ", "", body_bg),
    ]
    for i, item in enumerate(items):
        if i:
            segs.append(T.Seg("  ", "", body_bg))
        segs.extend(item)
    segs.append(T.Seg(" ", "", body_bg))
    return segs


def _fit_tab_body(
    title: str,
    status_seg: T.Seg | None,
    suffixes: list[tuple[str, str]],
    budget: int,
) -> tuple[T.Seg | None, str, list[tuple[str, str]]]:
    min_title = 1 if title else 0
    remaining = budget
    kept_suffixes: list[tuple[str, str]] = []
    for icon, col in suffixes:
        need = T.wcswidth(icon) + (1 if (title or status_seg or kept_suffixes) else 0)
        if remaining >= need + min_title:
            kept_suffixes.append((icon, col))
            remaining -= need

    kept_status: T.Seg | None = None
    if status_seg is not None:
        need = T.wcswidth(status_seg.text) + (1 if title else 0)
        if remaining >= need + min_title:
            kept_status = status_seg
            remaining -= need

    return kept_status, T.truncate(title, remaining), kept_suffixes


_CLOSE_SLOT = " \u00d7 "
_CLOSE_SLOT_BLANK = "   "


def _build_tab_pill(
    tab: BarTab,
    index: int,
    budget: int,
    *,
    closable: bool,
    tab_hovered: bool,
    close_hovered: bool,
    frame: int,
) -> tuple[list[T.Seg], int, int]:
    """Return (segs, total_width, close_slot_offset_or_0).

    The rendered width is strictly invariant to hover: when ``closable`` is True
    and room permits, a fixed 3-cell trailing close slot renders spaces at rest
    and a padded close glyph in-place on hover so neighboring tabs never shift.
    """
    idx_str = str(index)
    cap_w = len(idx_str) + 2

    if tab.active:
        accent = (
            T.YELLOW
            if tab.status == "blocked"
            else (T.RED if tab.status == "error" else T.MAUVE)
        )
        cap_bg = T.blend_hex(accent, 0.44 if tab_hovered else 0.34)
        cap_fg = accent
        body_bg = T.blend_hex(accent, 0.20 if tab_hovered else 0.14)
        title_fg = T.TEXT
        title_bold = True
    elif tab_hovered:
        cap_bg = _HOVER_CAP_BG
        cap_fg = T.PEACH
        body_bg = _HOVER_BODY_BG
        title_fg = T.TEXT
        title_bold = False
    else:
        cap_bg = _INACTIVE_CAP_BG
        cap_fg = _INACTIVE_CAP_FG
        body_bg = T.TILE_BG
        title_fg = T.SUB0
        title_bold = False

    if budget < cap_w + 3:
        if budget >= cap_w:
            s = [T.Seg(f" {idx_str} ", cap_fg, cap_bg, bold=True)]
            return s, cap_w, 0
        txt = T.truncate(idx_str, max(1, budget))
        s = [T.Seg(txt, cap_fg, cap_bg, bold=True)]
        return s, T.wcswidth(txt), 0

    title = " ".join(tab.title.split()) or f"tab {index}"
    status_seg = _tab_status_seg(tab, frame, bg=body_bg, bold=title_bold)
    suffixes: list[tuple[str, str]] = []
    if tab.zoomed:
        suffixes.append((T.ICON_ZOOM, T.MAUVE if tab.active else T.OV1))
    if tab.needs_attention and not tab.active:
        suffixes.append((T.ICON_BELL, T.YELLOW))

    # Reserve a fixed 3-cell trailing slot (blank at rest, close glyph on hover).
    has_close_slot = closable and budget >= cap_w + 6
    tail_w = 3 if has_close_slot else 1
    body_budget = budget - cap_w - 1 - tail_w

    kept_st, kept_title, kept_sufs = _fit_tab_body(
        title, status_seg, suffixes, body_budget
    )
    segs: list[T.Seg] = [
        T.Seg(f" {idx_str} ", cap_fg, cap_bg, bold=True),
        T.Seg(" ", title_fg, body_bg),
    ]
    need_sep = False
    if kept_st is not None:
        segs.append(kept_st)
        need_sep = True
    if kept_title:
        if need_sep:
            segs.append(T.Seg(" ", title_fg, body_bg))
        segs.append(T.Seg(kept_title, title_fg, body_bg, bold=title_bold))
        need_sep = True
    for icon, col in kept_sufs:
        if need_sep:
            segs.append(T.Seg(" ", title_fg, body_bg))
        segs.append(T.Seg(icon, col, body_bg))
        need_sep = True

    close_offset = 0
    if has_close_slot:
        close_offset = T.segs_width(segs)
        if close_hovered:
            segs.append(T.Seg(_CLOSE_SLOT, T.RED, body_bg, bold=True))
        elif tab_hovered:
            segs.append(T.Seg(_CLOSE_SLOT, T.OV1, body_bg))
        else:
            segs.append(T.Seg(_CLOSE_SLOT_BLANK, "", body_bg))
    else:
        segs.append(T.Seg(" ", title_fg, body_bg))

    return segs, T.segs_width(segs), close_offset


def _allocate_tab_widths(
    tabs: tuple[BarTab, ...],
    avail: int,
    *,
    closable: bool,
    gap_w: int,
    frame: int,
) -> list[int]:
    n = len(tabs)
    if n == 0 or avail <= 0:
        return []
    total_gaps = gap_w * max(0, n - 1)
    usable = max(n, avail - total_gaps)
    unconstrained = max(1, usable)
    ideals = [
        _build_tab_pill(
            t,
            i + 1,
            unconstrained,
            closable=closable,
            tab_hovered=False,
            close_hovered=False,
            frame=frame,
        )[1]
        for i, t in enumerate(tabs)
    ]
    if sum(ideals) <= usable:
        return ideals

    base = max(1, usable // n)
    widths = [min(ideal, base) for ideal in ideals]
    extra = usable - sum(widths)
    active_idx = next((i for i, t in enumerate(tabs) if t.active), 0)
    if extra > 0 and ideals[active_idx] > widths[active_idx]:
        add = min(extra, ideals[active_idx] - widths[active_idx])
        widths[active_idx] += add
        extra -= add
    while extra > 0:
        needers = [i for i in range(n) if ideals[i] > widths[i]]
        if not needers:
            break
        share = max(1, extra // len(needers))
        progressed = False
        for i in needers:
            if extra <= 0:
                break
            add = min(extra, share, ideals[i] - widths[i])
            if add > 0:
                widths[i] += add
                extra -= add
                progressed = True
        if not progressed:
            break
    return widths


def render_bar(
    state: BarState,
    cols: int,
    *,
    hovered_kind: str = "",
    hovered_tab_id: int = 0,
    frame: int = 0,
) -> BarRendered:
    animated = _is_animated(state)
    if cols <= 2:
        return BarRendered(" " * max(0, cols), (), animated)

    hits: list[BarHit] = []
    max_left = min(34, max(10, cols // 3))
    left_segs = _build_session_pill(
        state, max_left, hovered=(hovered_kind == "session")
    )
    left_w = T.segs_width(left_segs)

    right_segs = _build_alerts_pill(
        state, hovered=(hovered_kind == "alerts"), frame=frame
    )
    right_w = T.segs_width(right_segs)
    show_right = bool(right_segs) and (cols >= 1 + left_w + 2 + right_w + 1 + 10)
    if not show_right:
        right_segs = []
        right_w = 0

    avail_start = (1 + left_w + 2) if left_w else 1
    avail_end = (cols - 1 - right_w - 2) if show_right else (cols - 1)
    center_avail = max(0, avail_end - avail_start)

    plus_hovered = hovered_kind == "newtab"
    plus_bg = T.blend_hex(T.GREEN, 0.22) if plus_hovered else T.TILE_BG
    plus_fg = T.GREEN if plus_hovered else T.OV1
    plus_segs = [T.Seg(" + ", plus_fg, plus_bg, bold=plus_hovered)]
    plus_w = 3

    center_items: list[tuple[list[T.Seg], int, int, str, int]] = []
    # Each entry: (segs, width, close_offset, kind, tab_id)
    tabs = state.tabs
    closable = len(tabs) > 1
    gap_w = 2 if center_avail >= len(tabs) * 10 + plus_w else 1
    show_plus = center_avail >= plus_w + (gap_w if tabs else 0) + (len(tabs) * 3)
    tabs_avail = max(
        0, center_avail - ((plus_w + (gap_w if tabs else 0)) if show_plus else 0)
    )

    if tabs and tabs_avail >= len(tabs):
        tab_widths = _allocate_tab_widths(
            tabs, tabs_avail, closable=closable, gap_w=gap_w, frame=frame
        )
        for i, (tab, tw) in enumerate(zip(tabs, tab_widths, strict=True)):
            close_hov = hovered_kind == "close" and hovered_tab_id == tab.tab_id
            tab_hov = close_hov or (
                hovered_kind == "tab" and hovered_tab_id == tab.tab_id
            )
            t_segs, actual_w, close_off = _build_tab_pill(
                tab,
                i + 1,
                tw,
                closable=closable,
                tab_hovered=tab_hov,
                close_hovered=close_hov,
                frame=frame,
            )
            center_items.append((t_segs, actual_w, close_off, "tab", tab.tab_id))

    if show_plus:
        center_items.append((plus_segs, plus_w, 0, "newtab", 0))

    cluster_w = sum(item[1] for item in center_items) + gap_w * max(
        0, len(center_items) - 1
    )
    if cluster_w > 0:
        ideal_start = (cols - cluster_w) // 2
        center_start = max(avail_start, min(avail_end - cluster_w, ideal_start))
    else:
        center_start = avail_start

    line_segs: list[T.Seg] = []
    col = 0

    def _pad_to(target: int) -> None:
        nonlocal col
        if target > col:
            line_segs.append(T.Seg(" " * (target - col)))
            col = target

    if left_segs:
        _pad_to(1)
        hits.append(BarHit(col, col + left_w, "session"))
        line_segs.extend(left_segs)
        col += left_w

    if center_items:
        _pad_to(center_start)
        for i, (segs, w, close_off, kind, tid) in enumerate(center_items):
            if i:
                line_segs.append(T.Seg(" " * gap_w))
                col += gap_w
            x0 = col
            x1 = col + w
            if kind == "tab" and close_off > 0 and x0 + close_off < x1:
                hits.append(BarHit(x0, x0 + close_off, "tab", tid))
                hits.append(BarHit(x0 + close_off, x1, "close", tid))
            else:
                hits.append(BarHit(x0, x1, kind, tid))
            line_segs.extend(segs)
            col = x1

    if show_right:
        right_start = cols - 1 - right_w
        if right_start >= col + 1:
            _pad_to(right_start)
            hits.append(BarHit(col, col + right_w, "alerts"))
            line_segs.extend(right_segs)
            col += right_w

    return BarRendered(T.fit_segs(line_segs, cols), tuple(hits), animated)
