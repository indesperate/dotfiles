from __future__ import annotations

from typing import TYPE_CHECKING, Any, NamedTuple

from ..common import StatusEntry, TabInfo
from . import theme as T

if TYPE_CHECKING:
    from collections.abc import Sequence

_ACTIVE_STATES = frozenset({"blocked", "error", "working", "running", "done", "failed"})
_MIN_TILE_W = 8


class Tile(NamedTuple):
    key: str
    entry: StatusEntry
    session: str
    tab_idx: int
    tab_title: str
    tab_panes: tuple[str, ...]
    digit: int | None
    x0: int
    y0: int
    x1: int
    y1: int
    is_active: bool


def _balanced_tree(hc_ids: Sequence[str], *, horizontal: bool = True) -> Any:
    if not hc_ids:
        return None
    if len(hc_ids) == 1:
        return hc_ids[0]
    mid = len(hc_ids) // 2
    return {
        "h": horizontal,
        "bias": 0.5,
        "one": _balanced_tree(hc_ids[:mid], horizontal=not horizontal),
        "two": _balanced_tree(hc_ids[mid:], horizontal=not horizontal),
    }


def _collect_leaves(node: Any, out: list[str]) -> None:
    if isinstance(node, str):
        if node not in out:
            out.append(node)
    elif isinstance(node, dict):
        _collect_leaves(node.get("one"), out)
        _collect_leaves(node.get("two"), out)


def _prune_tree(node: Any, valid: set[str]) -> Any:
    if isinstance(node, str):
        return node if node in valid else None
    if not isinstance(node, dict):
        return None
    one, two = _prune_tree(node.get("one"), valid), _prune_tree(node.get("two"), valid)
    if one is None or two is None:
        return two if one is None else one
    return {
        "h": bool(node.get("h", True)),
        "bias": float(node.get("bias", 0.5)),
        "one": one,
        "two": two,
    }


def _normalize_tab_tree(tab: TabInfo, panes_by_hc: dict[str, StatusEntry]) -> Any:
    pane_ids = [hc for hc in tab.panes if hc in panes_by_hc]
    if not pane_ids:
        return None
    tree = _prune_tree(tab.splits, set(pane_ids)) if tab.splits is not None else None
    if tree is None:
        return _balanced_tree(pane_ids)
    present: list[str] = []
    _collect_leaves(tree, present)
    missing = [hc for hc in pane_ids if hc not in set(present)]
    if missing:
        tree = {
            "h": True,
            "bias": 0.65,
            "one": tree,
            "two": _balanced_tree(missing, horizontal=False),
        }
    return tree


def _height_units(node: Any) -> int:
    if not isinstance(node, dict):
        return 1
    u1, u2 = _height_units(node.get("one")), _height_units(node.get("two"))
    return max(u1, u2) if node.get("h", True) else (u1 + u2)


def _layout_tree(
    node: Any,
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    out: list[tuple[str, int, int, int, int]],
    *,
    use_half: bool = False,
) -> None:
    if isinstance(node, str):
        if x1 > x0 and y1 > y0:
            out.append((node, x0, y0, x1, y1))
        return
    if not isinstance(node, dict):
        return
    one, two = node.get("one"), node.get("two")
    if node.get("h", True):
        total_w = x1 - x0
        if total_w < 2 * _MIN_TILE_W + 1:
            if y1 - y0 >= 2:
                mid_y = y0 + (y1 - y0) // 2
                _layout_tree(one, x0, y0, x1, mid_y, out, use_half=use_half)
                _layout_tree(two, x0, mid_y, x1, y1, out, use_half=use_half)
            else:
                _layout_tree(one, x0, y0, x1, y1, out, use_half=use_half)
            return
        bias = max(0.25, min(0.75, float(node.get("bias", 0.5))))
        usable = total_w - 1
        w1 = max(_MIN_TILE_W, min(usable - _MIN_TILE_W, round(usable * bias)))
        _layout_tree(one, x0, y0, x0 + w1, y1, out, use_half=use_half)
        _layout_tree(two, x0 + w1 + 1, y0, x1, y1, out, use_half=use_half)
        return

    total_h = y1 - y0
    if total_h <= 1:
        _layout_tree(one, x0, y0, x1, y1, out, use_half=use_half)
        return
    u1, u2 = _height_units(one), _height_units(two)
    half_fit = use_half and total_h >= 3 * (u1 + u2)
    gap = 0 if half_fit else (1 if total_h >= 3 else 0)
    usable = total_h - gap
    ratio = (
        max(0.25, min(0.75, float(node.get("bias", 0.5))))
        if u1 == u2
        else u1 / (u1 + u2)
    )
    min1 = (3 * u1) if half_fit else 1
    min2 = (3 * u2) if half_fit else 1
    h1 = max(min1, min(usable - min2, round(usable * ratio)))
    _layout_tree(one, x0, y0, x1, y0 + h1, out, use_half=use_half)
    _layout_tree(two, x0, y0 + h1 + gap, x1, y1, out, use_half=use_half)


def _render_tab_header(tab: TabInfo, tab_idx: int, width: int) -> str:
    title = T.truncate(tab.title.strip() or f"tab {tab_idx + 1}", max(4, width - 11))
    lbl = [
        T.Seg(" "),
        T.Seg(T.ICON_TAB, T.MAUVE if tab.active else T.OV0),
        T.Seg(
            f"{T.icon_gap(T.ICON_TAB)}{title}",
            T.TEXT if tab.active else T.OV1,
            bold=tab.active,
        ),
        T.Seg(" "),
    ]
    rem = max(0, width - T.segs_width(lbl))
    rule_col = T.blend_hex(T.MAUVE, 0.35) if tab.active else T.SURFACE0
    return T.fit_segs(
        [
            T.Seg("─" * (rem // 2), rule_col),
            *lbl,
            T.Seg("─" * (rem - rem // 2), rule_col),
        ],
        width,
    )


def _tile_slice(
    tile: Tile,
    local_y: int,
    *,
    detail_focus: bool,
    is_focused: bool,
    is_hovered: bool,
    is_current: bool,
    frame: int,
) -> str:
    tw, th = tile.x1 - tile.x0, tile.y1 - tile.y0
    emph, hi = is_current or tile.is_active, is_focused or is_hovered
    bg = (
        T.blend_hex(T.CYAN, 0.22)
        if is_focused
        else (
            T.blend_hex(T.CYAN, 0.13)
            if is_hovered
            else (T.TILE_ACTIVE_BG if emph else T.TILE_BG)
        )
    )
    if th >= 3:
        if local_y == 0:
            return T.style("▄" * tw, fg=bg)
        if local_y == th - 1:
            return T.style("▀" * tw, fg=bg)
    st_col = T.state_color(tile.entry.state)
    edge = (
        T.Seg("▎", T.blend_hex(st_col, 0.72), bg)
        if (is_current and not is_focused)
        else T.Seg(" ", "", bg)
    )
    content_y = ((th - 1) // 2) if th >= 3 else 0
    if local_y != content_y:
        return T.fit_segs([edge], tw, fill_bg=bg)

    num = (
        [T.Seg(" ▎ ", T.CYAN, bg, bold=True)]
        if is_focused
        else T.num_box_segs(
            tile.digit, active=detail_focus, lifted=is_hovered, empty_bg=bg
        )
    )
    icon, icon_col = T.program_icon(tile.entry.app or tile.entry.title)
    badge: list[T.Seg] = []
    if tile.entry.state in _ACTIVE_STATES and tw >= 16:
        glyph, gcol = T.state_glyph(tile.entry.state, frame)
        badge = [
            T.Seg(f" {glyph}", gcol, T.blend_hex(st_col, 0.16)),
            T.Seg(" ", "", bg),
        ]

    left = [
        edge,
        *num,
        T.Seg(" ", "", bg),
        T.Seg(f"{icon}{T.icon_gap(icon)}", icon_col, bg),
    ]
    reserve = (T.segs_width(badge) + 1) if badge else 1
    title = T.truncate(
        tile.entry.title or tile.entry.hc_id, max(0, tw - T.segs_width(left) - reserve)
    )
    if title:
        left.append(
            T.Seg(title, T.TEXT if (hi or emph) else T.SUB0, bg, bold=(hi or emph))
        )
    if badge:
        gap = max(1, tw - T.segs_width(left) - T.segs_width(badge))
        left.extend([T.Seg(" " * gap, "", bg), *badge])
    return T.fit_segs(left, tw, fill_bg=bg)


def render_tabs_tiles(
    tabs: Sequence[tuple[int, TabInfo]],
    panes_by_hc: dict[str, StatusEntry],
    *,
    session: str,
    width: int,
    avail_height: int,
    y_offset: int,
    x_offset: int,
    detail_focus: bool,
    focus_idx: int,
    hover_key: str,
    highlight_hc_id: str = "",
    frame: int = 0,
) -> tuple[list[str], list[Tile]]:
    if width < 8 or avail_height <= 0 or not tabs:
        return [], []
    prepared = [
        (ti, tab, tree, _height_units(tree))
        for ti, tab in tabs
        if (tree := _normalize_tab_tree(tab, panes_by_hc)) is not None
    ]
    if not prepared:
        return [], []

    unit_h = 1
    for cand in (3, 2, 1):
        if cand == 3:
            need = sum(1 + u * 3 for _, _, _, u in prepared)
        else:
            need = sum(
                (1 if i else 0) + 1 + u * cand + ((u - 1) if cand >= 2 else 0)
                for i, (_, _, _, u) in enumerate(prepared)
            )
        if need <= avail_height:
            unit_h = cand
            break
    use_half = unit_h == 3

    lines: list[str] = []
    tiles: list[Tile] = []
    seq = cur_y = 0
    for idx, (tab_idx, tab, tree, units) in enumerate(prepared):
        if cur_y >= avail_height:
            break
        if idx > 0 and not use_half and cur_y + 2 <= avail_height:
            lines.append(" " * width)
            cur_y += 1
        if cur_y + 2 > avail_height:
            break
        lines.append(_render_tab_header(tab, tab_idx, width))
        cur_y += 1

        want_h = (
            (units * 3)
            if use_half
            else (units * unit_h + ((units - 1) if unit_h >= 2 else 0))
        )
        max_h = max(1, avail_height - cur_y - (len(prepared) - idx - 1) * 2)
        block_h = max(1, min(want_h, max_h))
        rects: list[tuple[str, int, int, int, int]] = []
        _layout_tree(tree, 0, 0, width, block_h, rects, use_half=use_half)

        block_tiles: list[tuple[int, Tile]] = []
        for hc_id, rx0, ry0, rx1, ry1 in rects:
            if (pane := panes_by_hc.get(hc_id)) is None:
                continue
            ti = seq
            seq += 1
            block_tiles.append(
                (
                    ti,
                    Tile(
                        pane.key,
                        pane,
                        session,
                        tab_idx,
                        tab.title.strip() or f"tab {tab_idx + 1}",
                        tab.panes,
                        seq if seq <= 9 else None,
                        rx0,
                        ry0,
                        rx1,
                        ry1,
                        hc_id == tab.active_hc_id,
                    ),
                )
            )

        for ry in range(block_h):
            row_tiles = sorted(
                ((ti, t) for ti, t in block_tiles if t.y0 <= ry < t.y1),
                key=lambda p: p[1].x0,
            )
            parts: list[str] = []
            col = 0
            for ti, t in row_tiles:
                if t.x0 > col:
                    parts.append(" " * (t.x0 - col))
                parts.append(
                    _tile_slice(
                        t,
                        ry - t.y0,
                        detail_focus=detail_focus,
                        is_focused=detail_focus and ti == focus_idx,
                        is_hovered=t.key == hover_key,
                        is_current=bool(
                            highlight_hc_id and t.entry.hc_id == highlight_hc_id
                        ),
                        frame=frame,
                    )
                )
                col = t.x1
            if col < width:
                parts.append(" " * (width - col))
            lines.append("".join(parts))

        tiles.extend(
            t._replace(
                x0=x_offset + t.x0,
                y0=y_offset + cur_y + t.y0,
                x1=x_offset + t.x1,
                y1=y_offset + cur_y + t.y1,
            )
            for _, t in block_tiles
        )
        cur_y += block_h

    return lines, tiles


def _interval_gap(a0: float, a1: float, b0: float, b1: float) -> float:
    if b1 <= a0:
        return a0 - b1
    return (b0 - a1) if b0 >= a1 else 0.0


def spatial_move(
    tiles: Sequence[Tile], cur_idx: int, direction: str, nav_x: float
) -> int:
    if not (0 <= cur_idx < len(tiles)):
        return -1
    cur = tiles[cur_idx]
    cy = (cur.y0 + cur.y1) / 2.0
    best, best_score = -1, float("inf")

    for idx, t in enumerate(tiles):
        if idx == cur_idx:
            continue
        rcx, rcy = (t.x0 + t.x1) / 2.0, (t.y0 + t.y1) / 2.0
        if direction in ("left", "right"):
            if (direction == "right" and t.x0 < cur.x1) or (
                direction == "left" and t.x1 > cur.x0
            ):
                continue
            primary = float(t.x0 - cur.x1 if direction == "right" else cur.x0 - t.x1)
            secondary = _interval_gap(cur.y0, cur.y1, t.y0, t.y1) * 10.0 + abs(rcy - cy)
        elif direction in ("up", "down"):
            if (direction == "down" and t.y0 < cur.y1) or (
                direction == "up" and t.y1 > cur.y0
            ):
                continue
            primary = float(t.y0 - cur.y1 if direction == "down" else cur.y0 - t.y1)
            h_gap = _interval_gap(nav_x, nav_x, t.x0, t.x1)
            secondary = h_gap * 10.0 + abs(rcx - nav_x) * 0.1
        else:
            continue
        score = primary * 1000.0 + secondary
        if score < best_score:
            best, best_score = idx, score
    return best
