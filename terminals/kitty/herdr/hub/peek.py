from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from ..common import StatusEntry, StatusSnapshot, TabInfo, short_cwd
from .ui import (
    BLUE,
    CYAN,
    DIVIDER,
    GREEN,
    ICON_CHECK,
    ICON_CHECK_ALL,
    ICON_DOT,
    ICON_EYE,
    ICON_FOLDER,
    ICON_JUMP,
    ICON_LAN_OFF,
    ICON_LOCAL,
    ICON_MSG,
    ICON_PLUS,
    ICON_REFRESH,
    ICON_REMOTE,
    ICON_RING,
    ICON_STOP,
    ICON_TAB,
    ICON_TRASH,
    ICON_X,
    KEYCAP_BG,
    MAUVE,
    OV0,
    OV1,
    RED,
    SUB0,
    SUB1,
    SURFACE2,
    TEXT,
    ActionBtn,
    PeekData,
    Seg,
    fit_segs,
    lr_segs,
    program_icon,
    segs_width,
    session_segs,
    spinner,
    state_color,
    state_glyph,
    strip_ansi,
    style,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

_NUM_OPT_RE = re.compile(r"(?:^|[\s│❯>])([1-9])\.\s+\S")
_YN_RE = re.compile(r"[\[(]\s*y\s*/\s*n\s*[\])]", re.IGNORECASE)
_CLAUDE_APPS = frozenset({"claude", "claude-code"})
_ACTIVE_STATES = frozenset({"blocked", "error", "working", "running", "done", "failed"})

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

_BTN_JUMP = ActionBtn("↵", ICON_JUMP, "jump", BLUE)
_BTN_MSG = ActionBtn("i", ICON_MSG, "msg", MAUVE)
_BTN_STOP = ActionBtn("c", ICON_STOP, "stop", RED)
_BTN_SEEN = ActionBtn("m", ICON_EYE, "seen", OV1)
_BTN_KILL = ActionBtn("x", ICON_TRASH, "kill", RED)
_BTN_REMOVE = ActionBtn("x", ICON_TRASH, "remove", RED)


def _numbered_choices(lines: Sequence[str]) -> set[int]:
    return {int(m.group(1)) for line in lines[-12:] for m in _NUM_OPT_RE.finditer(line)}


def has_always_choice(entry: StatusEntry, peek_lines: Sequence[str]) -> bool:
    if not entry.is_open:
        return False
    if nums := _numbered_choices(peek_lines):
        return {1, 2, 3} <= nums
    return entry.app.lower() in _CLAUDE_APPS


def blocked_reply_text(
    entry: StatusEntry, peek_lines: Sequence[str], choice: str
) -> str | None:
    if not entry.is_open:
        return None
    nums = _numbered_choices(peek_lines)
    if 1 in nums and 2 in nums:
        if choice == "y":
            return "1"
        if choice == "a":
            return "2" if 3 in nums else None
        if choice == "n":
            return "3" if 3 in nums else "2"
        return None
    if any(_YN_RE.search(line) for line in peek_lines[-8:]):
        return {"y": "y\r", "n": "n\r"}.get(choice)
    if entry.app.lower() in _CLAUDE_APPS:
        return {"y": "1", "a": "2", "n": "3"}.get(choice)
    return None


def actions_for_entry(
    entry: StatusEntry | None, peek_lines: Sequence[str] = ()
) -> list[ActionBtn]:
    if entry is None:
        return []
    if entry.section == "machine":
        if entry.state in ("unreachable", "needs_login"):
            return [ActionBtn("r", ICON_REFRESH, "retry", CYAN)]
        return (
            [ActionBtn("a", ICON_PLUS, "new", GREEN)]
            if entry.state == "connected"
            else []
        )

    if entry.section == "session":
        if entry.state == "open":
            return [
                ActionBtn("↵", ICON_JUMP, "open", BLUE),
                ActionBtn("t", ICON_TAB, "tab", CYAN),
                ActionBtn("D", ICON_RING, "detach", OV1),
            ]
        return [
            ActionBtn("↵", ICON_JUMP, "reopen", BLUE),
            ActionBtn("x", ICON_TRASH, "delete", RED),
        ]

    if entry.section == "task":
        if entry.state == "running":
            return [_BTN_STOP, _BTN_JUMP]
        return [ActionBtn("r", ICON_REFRESH, "rerun", CYAN), _BTN_JUMP, _BTN_REMOVE]

    if entry.state == "blocked":
        if not entry.is_open:
            return [_BTN_JUMP, _BTN_STOP]
        btns = [ActionBtn("y", ICON_CHECK, "allow", GREEN)]
        if has_always_choice(entry, peek_lines):
            btns.append(ActionBtn("a", ICON_CHECK_ALL, "always", GREEN))
        return [*btns, ActionBtn("n", ICON_X, "deny", RED), _BTN_JUMP]

    btns = []
    if entry.state == "done" and not entry.seen:
        btns.append(_BTN_SEEN)
    if entry.is_open:
        btns.append(_BTN_MSG)
    if entry.state == "error" and not entry.seen:
        btns.append(_BTN_SEEN)
    if entry.state in ("error", "working"):
        return [*btns, _BTN_STOP, _BTN_JUMP]
    return [*btns, _BTN_JUMP, _BTN_KILL]


def render_action_bar(
    actions: Sequence[ActionBtn], width: int
) -> tuple[str, list[tuple[int, int, str]]]:
    segs: list[Seg] = [Seg(" ")]
    hits: list[tuple[int, int, str]] = []
    col = 1
    for btn in actions:
        btn_segs = [
            Seg(f" {btn.key} ", TEXT, bg=KEYCAP_BG, bold=True),
            Seg(f" {btn.icon} ", btn.color),
            Seg(btn.label, OV1),
        ]
        btn_w = segs_width(btn_segs)
        if col + btn_w > width:
            break
        hits.append((col, col + btn_w - 1, btn.key))
        segs.extend(btn_segs)
        col += btn_w
        if col + 2 < width:
            segs.append(Seg("  "))
            col += 2
    return fit_segs(segs, width), hits


def _synth_split_tree(panes: tuple[str, ...]) -> Any:
    if not panes:
        return None
    if len(panes) == 1:
        return panes[0]
    if len(panes) == 2:
        return {"h": True, "bias": 0.56, "one": panes[0], "two": panes[1]}
    right: Any = panes[-1]
    for hc_id in reversed(panes[1:-1]):
        right = {"h": False, "bias": 0.5, "one": hc_id, "two": right}
    return {"h": True, "bias": 0.56, "one": panes[0], "two": right}


def _tree_min_height(node: Any) -> int:
    if isinstance(node, str) or not isinstance(node, dict):
        return 3
    h1 = _tree_min_height(node.get("one"))
    h2 = _tree_min_height(node.get("two"))
    return max(h1, h2) if node.get("h", True) else h1 + h2 - 1


def tab_box_height(tab: TabInfo) -> int:
    tree = tab.splits if tab.splits is not None else _synth_split_tree(tab.panes)
    return max(3, min(7, _tree_min_height(tree))) if tree is not None else 0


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
    bias = max(0.2, min(0.8, float(node.get("bias", 0.5))))
    if node.get("h", True):
        span = x1 - x0
        if span < 12:
            _collect_rects(one, x0, y0, x1, y1, out)
            return
        mid = x0 + max(6, min(span - 6, round(span * bias)))
        _collect_rects(one, x0, y0, mid, y1, out)
        _collect_rects(two, mid, y0, x1, y1, out)
        return
    span = y1 - y0
    if span < 4:
        _collect_rects(one, x0, y0, x1, y1, out)
        return
    h1_min = max(2, _tree_min_height(one) - 1)
    h2_min = max(2, _tree_min_height(two) - 1)
    mid = y0 + (
        max(2, min(span - 2, round(span * bias)))
        if h1_min + h2_min > span
        else max(h1_min, min(span - h2_min, round(span * bias)))
    )
    _collect_rects(one, x0, y0, x1, mid, out)
    _collect_rects(two, x0, mid, x1, y1, out)


def _tab_name(tab: TabInfo, index: int, panes_by_hc: dict[str, StatusEntry]) -> str:
    if tab.title:
        return tab.title
    active = panes_by_hc.get(tab.active_hc_id) or (
        panes_by_hc.get(tab.panes[0]) if tab.panes else None
    )
    if active is not None:
        return (
            active.tab_title
            or active.app
            or (active.title.split()[0] if active.title else "")
            or f"tab {index + 1}"
        )
    return f"tab {index + 1}"


def _pane_label_segs(
    hc_id: str, pane: StatusEntry | None, *, is_active: bool, frame: int
) -> list[Seg]:
    if pane is None:
        return [Seg(" "), Seg(hc_id, TEXT if is_active else SUB0, bold=is_active)]
    ic, ic_col = program_icon(pane.app, pane.title)
    segs = [
        Seg(" "),
        Seg(f"{ic} ", ic_col),
        Seg(
            pane.title or pane.app or hc_id, TEXT if is_active else SUB0, bold=is_active
        ),
    ]
    if pane.state in _ACTIVE_STATES and not pane.seen:
        sym, scol = state_glyph(pane.state, frame=frame)
        segs.append(Seg(f" {sym} ", scol))
    return segs


def render_tab_minimap(
    tab: TabInfo,
    index: int,
    panes_by_hc: dict[str, StatusEntry],
    width: int,
    *,
    max_box_rows: int = 7,
    frame: int = 0,
) -> list[str]:
    if width < 8:
        return []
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
        return [header]
    height = max(3, min(max_box_rows, _tree_min_height(tree)))
    rects: list[tuple[int, int, int, int, str]] = []
    _collect_rects(tree, 0, 0, box_w - 1, height - 1, rects)
    if not rects:
        return [header]

    mask = [[0] * box_w for _ in range(height)]
    labels: dict[int, dict[int, tuple[int, str]]] = {}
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
        inner_w = x1 - x0 - 1
        if inner_w > 0 and y0 + 1 < y1:
            segs = _pane_label_segs(
                hc_id,
                panes_by_hc.get(hc_id),
                is_active=(hc_id == tab.active_hc_id),
                frame=frame,
            )
            labels.setdefault(y0 + 1, {})[x0 + 1] = (inner_w, fit_segs(segs, inner_w))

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
                parts.append(style(_BOX_GLYPHS.get(m, "─"), fg=DIVIDER) if m else " ")
                x += 1
        rows.append(f" {''.join(parts)} ")
    return rows


def _render_tab_compact(
    tab: TabInfo,
    index: int,
    panes_by_hc: dict[str, StatusEntry],
    width: int,
    *,
    frame: int = 0,
) -> str:
    segs: list[Seg] = [
        Seg(" "),
        Seg(f"{ICON_TAB} ", CYAN if tab.active else OV0),
        Seg(
            f"{_tab_name(tab, index, panes_by_hc):<8}",
            TEXT if tab.active else SUB0,
            bold=tab.active,
        ),
    ]
    for hc_id in tab.panes:
        if (pane := panes_by_hc.get(hc_id)) is None:
            continue
        ic, ic_col = program_icon(pane.app, pane.title)
        segs.append(Seg(f" {ic} ", ic_col))
        if pane.state in _ACTIVE_STATES and not pane.seen:
            sym, scol = state_glyph(pane.state, frame=frame)
            segs.append(Seg(f"{sym} ", scol))
    return fit_segs(segs, width)


def _peek_header(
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
    lines: list[str], height: int, width: int, action_line: str
) -> list[str]:
    body_h = max(0, height - 1)
    lines = lines[:body_h]
    blank = fit_segs([], width)
    while len(lines) < body_h:
        lines.append(blank)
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


def _render_pane_peek(
    entry: StatusEntry, peek: PeekData, width: int, height: int, *, frame: int
) -> tuple[list[str], list[tuple[int, int, str]]]:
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

    sym, scol = state_glyph(entry.state, seen=entry.seen, frame=frame)
    right_top = [Seg(f"{sym} ", scol)] if entry.state not in ("live", "idle") else []
    lines = _peek_header(ic, ic_col, title, width, right_top=right_top)
    avail = max(0, height - 1 - len(lines))
    has_match = peek.hc_id == entry.hc_id and bool(entry.hc_id)
    if has_match and peek.error:
        lines.append(fit_segs([Seg(f" {peek.error}", RED)], width))
    elif has_match and peek.loading and not peek.lines:
        lines.append(fit_segs([Seg(f" {spinner(frame)}", CYAN)], width))
    elif has_match and peek.lines:
        cleaned = [strip_ansi(ln).rstrip() for ln in peek.lines]
        while cleaned and not cleaned[-1]:
            cleaned.pop()
        while cleaned and not cleaned[0]:
            cleaned.pop(0)
        if avail > 0:
            lines.extend(
                fit_segs([Seg(f" {ln}", SUB0)] if ln else [], width)
                for ln in cleaned[-avail:]
            )
    elif entry.msg:
        lines.append(fit_segs([Seg(f" {entry.msg}", SUB0)], width))

    acts = actions_for_entry(entry, peek.lines if has_match else ())
    act_line, hits = render_action_bar(acts, width)
    return _pad_to_height(lines, height, width, act_line), hits


def _render_session_peek(
    entry: StatusEntry, snapshot: StatusSnapshot, width: int, height: int, *, frame: int
) -> tuple[list[str], list[tuple[int, int, str]]]:
    is_open = entry.state == "open"
    right_top = (
        [Seg(f"{ICON_FOLDER} ", OV0), Seg(f"{scwd} ", OV0)]
        if (scwd := short_cwd(entry.cwd))
        else []
    )
    lines = _peek_header(
        ICON_DOT if is_open else ICON_RING,
        GREEN if is_open else OV0,
        session_segs(entry.session),
        width,
        right_top=right_top,
    )
    panes = snapshot.session_panes.get(entry.session) or ()
    panes_by_hc = {p.hc_id: p for p in panes if p.hc_id}
    tabs = snapshot.session_tabs.get(entry.session) or _synth_tabs_from_panes(panes)
    avail = max(0, height - 1 - len(lines))
    if not tabs:
        if avail > 0:
            lines.append(fit_segs([Seg(" empty", OV1)], width))
    else:
        natural = [tab_box_height(t) for t in tabs]
        total_need = sum(1 + h for h in natural)
        for idx, (tab, nat_h) in enumerate(zip(tabs, natural, strict=True)):
            rem = (height - 1) - len(lines)
            if rem <= 0:
                break
            box_cap = nat_h if total_need <= avail else max(3, min(nat_h, rem - 1))
            block = render_tab_minimap(
                tab, idx, panes_by_hc, width, max_box_rows=box_cap, frame=frame
            )
            if len(block) <= rem:
                lines.extend(block)
            else:
                lines.append(
                    _render_tab_compact(tab, idx, panes_by_hc, width, frame=frame)
                )

    act_line, hits = render_action_bar(actions_for_entry(entry), width)
    return _pad_to_height(lines, height, width, act_line), hits


def _render_machine_peek(
    entry: StatusEntry, snapshot: StatusSnapshot, width: int, height: int, *, frame: int
) -> tuple[list[str], list[tuple[int, int, str]]]:
    col = state_color(entry.state)
    is_local = entry.title == "local"
    icon = (
        ICON_LAN_OFF
        if entry.state == "unreachable"
        else ICON_LOCAL
        if is_local
        else ICON_REMOTE
    )
    right = (
        [Seg(f"{spinner(frame)} ", CYAN)]
        if entry.state == "connecting"
        else [Seg(f"{entry.state} ", col)]
    )
    lines = _peek_header(
        icon, col, [Seg(entry.title, TEXT, bold=True)], width, right_top=right
    )
    if entry.msg:
        lines.append(
            fit_segs(
                [Seg(f" {entry.msg}", RED if entry.state == "unreachable" else col)],
                width,
            )
        )
    sess_count = sum(
        1
        for e in snapshot.entries
        if e.section == "session"
        and (
            (is_local and ":" not in e.session)
            or (not is_local and e.session.startswith(f"{entry.title}:"))
        )
    )
    lines.append(
        fit_segs(
            [Seg(f" {sess_count} {'session' if sess_count == 1 else 'sessions'}", OV1)],
            width,
        )
    )
    act_line, hits = render_action_bar(actions_for_entry(entry), width)
    return _pad_to_height(lines, height, width, act_line), hits


def render_peek(
    entry: StatusEntry | None,
    snapshot: StatusSnapshot,
    peek: PeekData,
    width: int,
    height: int,
    *,
    frame: int = 0,
) -> tuple[list[str], list[tuple[int, int, str]]]:
    if height <= 0 or width <= 0:
        return [], []
    if entry is None:
        lines = [
            fit_segs(
                [Seg(" "), Seg(f"{ICON_CHECK} ", GREEN), Seg("all clear", SUB1)], width
            )
        ]
        blank = fit_segs([], width)
        while len(lines) < height:
            lines.append(blank)
        return lines[:height], []
    if entry.section == "machine":
        return _render_machine_peek(entry, snapshot, width, height, frame=frame)
    if entry.section == "session":
        return _render_session_peek(entry, snapshot, width, height, frame=frame)
    return _render_pane_peek(entry, peek, width, height, frame=frame)


def peek_min_height(entry: StatusEntry | None, snapshot: StatusSnapshot) -> int:
    if entry is None:
        return 4
    if entry.section == "machine":
        return 6
    if entry.section == "session":
        tabs = snapshot.session_tabs.get(entry.session) or ()
        return min(18, 3 + sum(1 + tab_box_height(t) for t in tabs)) if tabs else 7
    return 10
