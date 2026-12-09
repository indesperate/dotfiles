from __future__ import annotations

from functools import wraps
from itertools import chain
from typing import Any

from kitty.fast_data_types import (
    Screen,
    get_boss,
    truncate_point_for_length,
    wcswidth,
)
from kitty.tab_bar import DrawData, ExtraData, TabBarData, as_rgb

# Catppuccin Mocha palette (matches conf.d/mocha.conf and tmux.conf)
_MAUVE = 0xCBA6F7
_LAVENDER = 0xB4BEFE
_TEXT = 0xCDD6F4
_SUBTEXT1 = 0xA6ADC8
_OVERLAY2 = 0x9399B2
_SURFACE1 = 0x45475A
_CRUST = 0x11111B
_SAPPHIRE = 0x74C7EC
_GREEN = 0xA6E3A1
_YELLOW = 0xF9E2AF
_RED = 0xF38BA8

_LEFT_CAP = "\ue0b6"
_RIGHT_CAP = "\ue0b4"
_ICON_TERM = "\ue795"
_ICON_BELL = "\U000f009e"
_ICON_ZOOM = "\U000f004c"
_STATUS_STYLE: dict[str, tuple[str, int]] = {
    "blocked": ("\uf071", _YELLOW),
    "error": ("\ue654", _RED),
    "done": ("\uf00c", _GREEN),
    "working": ("\uf110", _SAPPHIRE),
}
_ALIGN_HOOK_ATTR = "_catppuccin_session_align"


def _put(
    screen: Screen, text: str, *, fg: int = 0, bg: int = 0, bold: bool = False
) -> None:
    screen.cursor.fg = as_rgb(fg) if fg else 0
    screen.cursor.bg = as_rgb(bg) if bg else 0
    screen.cursor.bold = bold
    screen.cursor.italic = False
    screen.draw(text)


def _truncate(text: str, max_cols: int) -> str:
    if max_cols <= 0 or not text:
        return ""
    if wcswidth(text) <= max_cols:
        return text
    if max_cols == 1:
        return "…"
    return text[: truncate_point_for_length(text, max_cols - 1)].rstrip() + "…"


def _herdr_session(os_window_id: int) -> str:
    boss = get_boss()
    tm = boss.os_window_map.get(os_window_id) if boss is not None else None
    if tm is None:
        return ""
    for win in chain((tm.active_window,), (w for tab in tm.tabs for w in tab)):
        if win is None or win.user_vars.get("hc_hub"):
            continue
        if sess := str(win.user_vars.get("hc_session") or "").strip():
            return sess
    return ""


def _status_badge(tab_data: TabBarData) -> tuple[str, int] | None:
    boss = get_boss()
    tab = (
        boss.tab_for_id(tab_data.tab_id)
        if boss is not None and tab_data.tab_id >= 0
        else None
    )
    if tab is None:
        return None

    items = [
        (rec, ps.rank(rec))
        for win in tab
        if (ps := getattr(win, "program_status", None))
        and (rec := ps.most_urgent()) is not None
    ]
    if items:
        best = max(items, key=lambda item: item[1])[0]
        state = str(getattr(best.state, "value", best.state))
        if style := _STATUS_STYLE.get(state):
            icon, color = style
            count = sum(1 for rec, _ in items if rec.state == best.state)
            parts = [icon, *([str(count)] if count > 1 else [])]
            if state == "working" and best.progress is not None:
                parts.append(f"{best.progress}%")
            return " ".join(parts), color

    wid = (
        getattr(tab, "last_focused_window_with_progress_id", 0)
        or tab_data.last_focused_window_with_progress_id
    )
    win = boss.window_id_map.get(wid) if wid and boss is not None else None
    prog = getattr(win, "progress", None) if win is not None else None
    if prog is not None:
        pname = str(getattr(prog.state, "name", prog.state))
        if pname == "error":
            return "\ue654", _RED
        if pname == "indeterminate":
            return "\uf110", _SAPPHIRE
        if pname == "paused":
            return f"\uf04c {prog.percent}%", _YELLOW
        if pname == "set":
            return f"\uf110 {prog.percent}%", _SAPPHIRE
    return None


def _draw_herdr_session(tb: Any, os_window_id: int) -> None:
    if not tb.tab_extents or not (session := _herdr_session(os_window_id)):
        return
    screen = tb.screen
    prefix = f"{_ICON_TERM} "
    prefix_cols = 1 + wcswidth(prefix)  # keep col 0 transparent for window edge strip
    full_label = f"[{session}]"
    needed = prefix_cols + wcswidth(full_label) + 2

    first_x = int(tb.tab_extents[0].x.start)
    right_free = max(0, int(screen.columns) - 1 - int(tb.tab_extents[-1].x.end))
    if first_x < needed and right_free > 0:
        extra = min(needed - first_x, right_free)
        screen.cursor.fg = screen.cursor.bg = 0
        screen.cursor.bold = screen.cursor.italic = False
        screen.cursor.x = 0
        screen.insert_characters(extra)
        tb.tab_extents = tuple(te.shifted(x=extra) for te in tb.tab_extents)
        first_x += extra

    avail = first_x - 2 - prefix_cols
    if avail < 4:
        return
    label = (
        full_label
        if wcswidth(full_label) <= avail
        else f"[{_truncate(session, avail - 2)}]"
    )
    saved_x = screen.cursor.x
    screen.cursor.x = 1
    _put(screen, prefix, fg=_MAUVE)
    _put(screen, label, fg=_LAVENDER, bold=True)
    screen.cursor.fg = screen.cursor.bg = 0
    screen.cursor.bold = False
    screen.cursor.x = saved_x


def _ensure_align_hook(os_window_id: int) -> None:
    boss = get_boss()
    tm = boss.os_window_map.get(os_window_id) if boss is not None else None
    tb = getattr(tm, "tab_bar", None) if tm is not None else None
    orig = getattr(tb, "align", None)
    if tb is None or not callable(orig) or getattr(orig, _ALIGN_HOOK_ATTR, False):
        return

    @wraps(orig)
    def _aligned() -> None:
        orig()
        cur_boss = get_boss()
        cur_tm = (
            cur_boss.os_window_map.get(os_window_id) if cur_boss is not None else None
        )
        if (cur_tb := getattr(cur_tm, "tab_bar", None)) is not None:
            _draw_herdr_session(cur_tb, os_window_id)

    setattr(_aligned, _ALIGN_HOOK_ATTR, True)
    tb.align = _aligned


def _fit_segments(
    title: str,
    status: tuple[str, int] | None,
    suffixes: list[tuple[str, int]],
    budget: int,
    *,
    is_active: bool,
) -> tuple[tuple[str, int] | None, str, list[tuple[str, int]]]:
    min_title = 1 if title else 0
    remaining = budget
    kept_suffixes: list[tuple[str, int]] = []
    for icon, color in suffixes:
        pad = 1 if (is_active and not kept_suffixes) else 0
        need = 1 + wcswidth(icon) + pad
        if remaining >= need + min_title:
            kept_suffixes.append((icon, color))
            remaining -= need

    kept_status: tuple[str, int] | None = None
    if status is not None:
        need = wcswidth(status[0]) + (1 if title else 0)
        if remaining >= need + min_title:
            kept_status = status
            remaining -= need

    return kept_status, _truncate(title, remaining), kept_suffixes


def draw_tab(
    draw_data: DrawData,
    screen: Screen,
    tab: TabBarData,
    before: int,
    max_tab_length: int,
    index: int,
    is_last: bool,
    extra_data: ExtraData,
) -> int:
    if (
        is_last
        and not extra_data.for_layout
        and draw_data.tab_bar_edge not in ("left", "right")
    ):
        _ensure_align_hook(draw_data.os_window_id)

    gap = (
        ""
        if is_last
        else ("  " if max_tab_length >= 8 else (" " if max_tab_length >= 4 else ""))
    )
    budget = max(1, max_tab_length - len(gap))

    if tab.tab_id < 0:
        _put(
            screen,
            _truncate(tab.title.strip() or "+", budget),
            fg=_MAUVE if tab.is_active else _OVERLAY2,
            bold=bool(tab.is_active),
        )
    else:
        idx = str(index)
        title = " ".join(tab.title.split())
        if draw_data.max_tab_title_length > 0:
            title = _truncate(title, draw_data.max_tab_title_length)
        status = _status_badge(tab)
        suffixes: list[tuple[str, int]] = []
        if tab.layout_name == "stack":
            suffixes.append((_ICON_ZOOM, _MAUVE if tab.is_active else _OVERLAY2))
        if tab.needs_attention and not tab.is_active:
            suffixes.append((_ICON_BELL, _YELLOW))

        if tab.is_active:
            chrome = len(idx) + 4  #  + idx + ' ' + ' ' + 
            if budget < chrome + 1:
                if budget >= len(idx) + 2:
                    _put(screen, _LEFT_CAP, fg=_MAUVE)
                    _put(screen, idx, fg=_CRUST, bg=_MAUVE, bold=True)
                    _put(screen, _RIGHT_CAP, fg=_MAUVE)
                else:
                    _put(
                        screen, _truncate(idx, budget), fg=_CRUST, bg=_MAUVE, bold=True
                    )
            else:
                st, text, sufs = _fit_segments(
                    title, status, suffixes, budget - chrome, is_active=True
                )
                _put(screen, _LEFT_CAP, fg=_MAUVE)
                _put(screen, f"{idx} ", fg=_CRUST, bg=_MAUVE, bold=True)
                _put(screen, " ", fg=_TEXT, bg=_SURFACE1)
                if st is not None:
                    _put(screen, f"{st[0]} " if text else st[0], fg=st[1], bg=_SURFACE1)
                if text:
                    _put(screen, text, fg=_TEXT, bg=_SURFACE1, bold=True)
                for icon, color in sufs:
                    _put(screen, f" {icon}", fg=color, bg=_SURFACE1)
                if sufs:
                    _put(screen, " ", fg=_TEXT, bg=_SURFACE1)
                _put(screen, _RIGHT_CAP, fg=_SURFACE1)
        else:
            if budget < len(idx) + 2:
                _put(screen, _truncate(idx, budget), fg=_OVERLAY2, bold=True)
            else:
                st, text, sufs = _fit_segments(
                    title, status, suffixes, budget - len(idx) - 1, is_active=False
                )
                _put(screen, idx, fg=_OVERLAY2, bold=True)
                if st is not None or text or sufs:
                    _put(screen, " ")
                if st is not None:
                    _put(screen, f"{st[0]} " if text else st[0], fg=st[1])
                if text:
                    _put(screen, text, fg=_SUBTEXT1)
                for icon, color in sufs:
                    _put(screen, f" {icon}", fg=color)

    end = int(screen.cursor.x)
    screen.cursor.fg = screen.cursor.bg = 0
    screen.cursor.bold = screen.cursor.italic = False
    if gap and screen.cursor.x < screen.columns:
        screen.draw(gap[: screen.columns - screen.cursor.x])
    return end
