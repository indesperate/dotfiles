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
    split_session_display,
)
from ..snapshot import highest_status, primary_inbox_entries
from . import theme as T

if TYPE_CHECKING:
    from collections.abc import Sequence

    from .tiles import Tile

SPLIT_MIN_COLS = 64
RAIL_MIN_COLS = 76
MACHINE_LOCAL = ""

_ANIMATED_STATES = frozenset({"working", "running", "blocked"})


class FocusCol(StrEnum):
    RAIL = "rail"
    MIDDLE = "middle"
    RIGHT = "right"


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
    error: str = ""


@dataclass
class ConfirmState:
    label: str
    target_name: str
    payload: dict[str, Any]
    ok_note: str


@dataclass
class ViewState:
    snapshot: StatusSnapshot
    machines: Sequence[MachineItem]
    rows: Sequence[LeftRow]
    selected_key: str
    focused_pane: str
    focus_col: FocusCol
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


class FrameColors(NamedTuple):
    outer_l: str
    sep_r: str
    sep_v: str
    outer_r: str
    h_rail: str
    h_mid: str
    h_right: str
    f_rail: bool
    f_mid: bool


def frame_colors(
    active_col: FocusCol, *, show_rail: bool, show_right: bool, in_normal: bool
) -> FrameColors:
    f_rail = in_normal and show_rail and active_col == FocusCol.RAIL
    f_mid = in_normal and active_col == FocusCol.MIDDLE
    f_right = in_normal and show_right and active_col == FocusCol.RIGHT
    fc, bc = T.CYAN, T.BORDER
    return FrameColors(
        outer_l=fc if (f_rail if show_rail else f_mid) else bc,
        sep_r=fc if (f_rail or f_mid) else bc,
        sep_v=fc if (f_mid or f_right) else bc,
        outer_r=fc if (f_right if show_right else f_mid) else bc,
        h_rail=fc if f_rail else bc,
        h_mid=fc if f_mid else bc,
        h_right=fc if f_right else bc,
        f_rail=f_rail,
        f_mid=f_mid,
    )


def host_visual(is_local: bool, *, offline: bool = False) -> tuple[str, str]:
    icon = T.ICON_LOCAL if is_local else (T.ICON_OFFLINE if offline else T.ICON_REMOTE)
    color = T.RED if offline else (T.CYAN if is_local else T.MAUVE)
    return icon, color


def entry_machine(entry: StatusEntry) -> str:
    if entry.session:
        return split_session_display(entry.session)[0] or MACHINE_LOCAL
    if entry.hc_id:
        return addr_machine(entry.hc_id) or MACHINE_LOCAL
    return MACHINE_LOCAL


def build_machine_items(snapshot: StatusSnapshot) -> list[MachineItem]:
    by_machine: dict[str, list[str]] = {}
    for e in primary_inbox_entries(snapshot):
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
            highest_status(by_machine.get(MACHINE_LOCAL, ())),
        ),
        *(
            MachineItem(
                name,
                name,
                state,
                ""
                if state not in ("connected", "connecting")
                else highest_status(by_machine.get(name, ())),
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
    progs = [e for e in primary_inbox_entries(snapshot) if entry_machine(e) == machine]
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
) -> tuple[list[TabInfo], dict[str, StatusEntry]]:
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
                    panes=ids,
                    active_hc_id=ids[0],
                )
            ]
        return raw_tabs, panes_by_hc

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
    matching = [tab for tab in raw_tabs if hc_id in tab.panes]
    if not matching:
        matching = [
            TabInfo(
                row.entry.tab_title or "main",
                panes=(hc_id,),
                active_hc_id=hc_id,
                splits=hc_id,
            )
        ]
    return matching, panes_by_hc


def actions_for(
    row: LeftRow | None,
    *,
    focus_col: FocusCol,
    snapshot: StatusSnapshot,
    active_machine: str = MACHINE_LOCAL,
) -> list[T.ActionBtn]:
    if focus_col == FocusCol.RAIL:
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
    if focus_col == FocusCol.RIGHT:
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
