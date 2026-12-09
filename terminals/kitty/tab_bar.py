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

# Catppuccin Mocha Glass Minimal palette (matches herdr/hub/theme.py)
_BASE = 0x11111B
_TILE_BG = 0x181825
_TEXT = 0xCDD6F4
_SUB1 = 0xBAC2DE
_SUB0 = 0xA6ADC8
_OV1 = 0x7F849C
_MAUVE = 0xCBA6F7
_PEACH = 0xFAB387
_CYAN = 0x94E2D5
_GREEN = 0xA6E3A1
_YELLOW = 0xF9E2AF
_RED = 0xF38BA8


def _blend(fg: int, alpha: float, bg: int = _BASE) -> int:
    inv = 1.0 - alpha
    r = round(((fg >> 16) & 0xFF) * alpha + ((bg >> 16) & 0xFF) * inv)
    g = round(((fg >> 8) & 0xFF) * alpha + ((bg >> 8) & 0xFF) * inv)
    b = round((fg & 0xFF) * alpha + (bg & 0xFF) * inv)
    return (r << 16) | (g << 8) | b


_INACTIVE_CAP_BG = _blend(_PEACH, 0.08)
_INACTIVE_CAP_FG = _blend(_PEACH, 0.50)
_SESS_CAP_BG = _blend(_GREEN, 0.22)
_SESS_LOCAL_BG = _blend(_GREEN, 0.12)
_SESS_REMOTE_BG = _blend(_MAUVE, 0.12)
_ACTIVE_TONES: dict[int, tuple[int, int]] = {
    c: (_blend(c, 0.34), _blend(c, 0.14)) for c in (_MAUVE, _YELLOW, _RED)
}

# Every PUA Nerd Font icon (ord >= 0xE000) carries a trailing ASCII space so
# Kitty allocates 2 cells and never clips the right half of the glyph.
_ICON_LOCAL = "\U000f0322 "
_ICON_REMOTE = "\U000f048b "
_ICON_BELL = "\U000f009e "
_ICON_ZOOM = "\U000f004c "
_STATUS_STYLE: dict[str, tuple[str, int]] = {
    "blocked": ("\uf071 ", _YELLOW),
    "error": ("\uea87 ", _RED),
    "done": ("\uf00c ", _GREEN),
    "working": ("\uf110 ", _CYAN),
}
_ALIGN_HOOK_ATTR = "_catppuccin_session_align"


def _put(
    screen: Screen, text: str, *, fg: int = 0, bg: int = 0, bold: bool = False
) -> None:
    if not text:
        return
    screen.cursor.fg = as_rgb(fg) if fg else 0
    screen.cursor.bg = as_rgb(bg) if bg else 0
    screen.cursor.bold = bold
    screen.cursor.italic = False
    screen.draw(text)


def _ensure_pua_spacing(text: str) -> str:
    if not text:
        return ""
    n = len(text)
    return "".join(
        f"{ch} " if ord(ch) >= 0xE000 and (i + 1 >= n or text[i + 1] != " ") else ch
        for i, ch in enumerate(text)
    )


def _safe_rstrip(text: str) -> str:
    end = len(text)
    while end > 0 and text[end - 1] == " ":
        if end >= 2 and ord(text[end - 2]) >= 0xE000:
            break
        end -= 1
    return text[:end]


def _truncate(text: str, max_cols: int) -> str:
    if max_cols <= 0 or not text:
        return ""
    safe = _ensure_pua_spacing(text)
    if wcswidth(safe) <= max_cols:
        return safe
    if max_cols == 1:
        return "…"
    cut = truncate_point_for_length(safe, max_cols - 1)
    while cut > 0 and ord(safe[cut - 1]) >= 0xE000:
        cut -= 1
    return _safe_rstrip(safe[:cut]) + "…"


def _herdr_session(os_window_id: int) -> str:
    boss = get_boss()
    tm = boss.os_window_map.get(os_window_id) if boss is not None else None
    if tm is None:
        return ""
    for win in chain((tm.active_window,), (w for tab in tm.tabs for w in tab)):
        if win is None or win.user_vars.get("hc_hub") or win.user_vars.get("hc_peek"):
            continue
        if sess := str(win.user_vars.get("hc_session") or "").strip():
            return sess
    return ""


def _status_badge(tab_data: TabBarData) -> tuple[str, str, int] | None:
    """Return ``(state, badge_text, color)`` for the tab's highest-priority status."""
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
            extras = [str(count)] if count > 1 else []
            if state == "working" and best.progress is not None:
                extras.append(f"{best.progress}%")
            return state, (f"{icon}{' '.join(extras)}" if extras else icon), color

    wid = (
        getattr(tab, "last_focused_window_with_progress_id", 0)
        or tab_data.last_focused_window_with_progress_id
    )
    win = boss.window_id_map.get(wid) if wid and boss is not None else None
    prog = getattr(win, "progress", None) if win is not None else None
    if prog is not None:
        pname = str(getattr(prog.state, "name", prog.state))
        if pname == "error":
            return "error", "\uea87 ", _RED
        if pname == "indeterminate":
            return "working", "\uf110 ", _CYAN
        if pname == "paused":
            return "blocked", f"\uf04c {prog.percent}%", _YELLOW
        if pname == "set":
            return "working", f"\uf110 {prog.percent}%", _CYAN
    return None


def _draw_herdr_session(tb: Any, os_window_id: int) -> None:
    if not tb.tab_extents or not (session := _herdr_session(os_window_id)):
        return
    screen = tb.screen
    if ":" in session:
        machine, _, short = session.partition(":")
    else:
        machine, short = "", session
    is_remote = bool(machine)
    host = machine or "local"
    host_icon = _ICON_REMOTE if is_remote else _ICON_LOCAL
    host_icon_col = _MAUVE if is_remote else _CYAN
    body_bg = _SESS_REMOTE_BG if is_remote else _SESS_LOCAL_BG

    cap_w = 3 + wcswidth(short) + 1  # " ● " + short + " "
    host_w = 1 + wcswidth(host_icon) + wcswidth(host) + 1  # " " + icon + host + " "
    needed = 1 + cap_w + host_w + 2  # col 0 transparent + pill + 2-cell gap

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

    avail = first_x - 3  # keep col 0 transparent and 2-cell breathing room before tabs
    if avail < 6:
        return

    show_host = avail >= 12
    if show_host:
        if cap_w + host_w > avail:
            host_budget = max(3, min(wcswidth(host), avail - 10))
            host = _truncate(host, host_budget)
            host_w = 1 + wcswidth(host_icon) + wcswidth(host) + 1
            short = _truncate(short, max(2, avail - host_w - 4))
    else:
        short = _truncate(short, max(2, avail - 4))

    saved_x = screen.cursor.x
    screen.cursor.x = 1
    _put(screen, " ● ", fg=_GREEN, bg=_SESS_CAP_BG, bold=True)
    _put(screen, f"{short} ", fg=_TEXT, bg=_SESS_CAP_BG, bold=True)
    if show_host:
        _put(screen, f" {host_icon}", fg=host_icon_col, bg=body_bg)
        _put(screen, f"{host} ", fg=_SUB1, bg=body_bg)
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
) -> tuple[tuple[str, int] | None, str, list[tuple[str, int]]]:
    min_title = 1 if title else 0
    remaining = budget
    kept_suffixes: list[tuple[str, int]] = []
    for icon, color in suffixes:
        need = wcswidth(icon) + (1 if (title or status or kept_suffixes) else 0)
        if remaining >= need + min_title:
            kept_suffixes.append((icon, color))
            remaining -= need

    kept_status: tuple[str, int] | None = None
    if status is not None:
        sep = 0 if status[0].endswith(" ") else (1 if title else 0)
        need = wcswidth(status[0]) + sep
        if remaining >= need + min_title:
            kept_status = status
            remaining -= need

    return kept_status, _truncate(title, remaining), kept_suffixes


def _draw_two_tone_tab(
    screen: Screen,
    idx: str,
    title: str,
    status: tuple[str, int] | None,
    suffixes: list[tuple[str, int]],
    budget: int,
    *,
    cap_fg: int,
    cap_bg: int,
    body_bg: int,
    title_fg: int,
    title_bold: bool,
) -> None:
    cap_w = len(idx) + 2  # " {idx} "
    if budget < cap_w + 3:  # cannot fit cap + " " + 1-col body + " "
        if budget >= cap_w:
            _put(screen, f" {idx} ", fg=cap_fg, bg=cap_bg, bold=True)
        else:
            _put(screen, _truncate(idx, budget), fg=cap_fg, bg=cap_bg, bold=True)
        return

    st, text, sufs = _fit_segments(title, status, suffixes, budget - cap_w - 2)
    _put(screen, f" {idx} ", fg=cap_fg, bg=cap_bg, bold=True)
    _put(screen, " ", fg=title_fg, bg=body_bg)
    need_sep = False
    if st is not None:
        _put(screen, st[0], fg=st[1], bg=body_bg, bold=title_bold)
        need_sep = not st[0].endswith(" ")
    if text:
        if need_sep:
            _put(screen, " ", fg=title_fg, bg=body_bg)
        _put(screen, text, fg=title_fg, bg=body_bg, bold=title_bold)
        need_sep = True
    for icon, color in sufs:
        if need_sep:
            _put(screen, " ", fg=title_fg, bg=body_bg)
        _put(screen, icon, fg=color, bg=body_bg)
        need_sep = not icon.endswith(" ")
    _put(screen, " ", fg=title_fg, bg=body_bg)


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
    del before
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
            fg=_MAUVE if tab.is_active else _OV1,
            bold=bool(tab.is_active),
        )
    else:
        idx = str(index)
        title = " ".join(tab.title.split())
        if draw_data.max_tab_title_length > 0:
            title = _truncate(title, draw_data.max_tab_title_length)
        badge = _status_badge(tab)
        status_state = badge[0] if badge is not None else ""
        status = (badge[1], badge[2]) if badge is not None else None
        suffixes: list[tuple[str, int]] = []
        if tab.layout_name == "stack":
            suffixes.append((_ICON_ZOOM, _MAUVE if tab.is_active else _OV1))
        if tab.needs_attention and not tab.is_active:
            suffixes.append((_ICON_BELL, _YELLOW))

        if tab.is_active:
            accent = (
                _YELLOW
                if status_state == "blocked"
                else (_RED if status_state == "error" else _MAUVE)
            )
            cap_bg, body_bg = _ACTIVE_TONES[accent]
            _draw_two_tone_tab(
                screen,
                idx,
                title,
                status,
                suffixes,
                budget,
                cap_fg=accent,
                cap_bg=cap_bg,
                body_bg=body_bg,
                title_fg=_TEXT,
                title_bold=True,
            )
        else:
            _draw_two_tone_tab(
                screen,
                idx,
                title,
                status,
                suffixes,
                budget,
                cap_fg=_INACTIVE_CAP_FG,
                cap_bg=_INACTIVE_CAP_BG,
                body_bg=_TILE_BG,
                title_fg=_SUB0,
                title_bold=False,
            )

    end = int(screen.cursor.x)
    screen.cursor.fg = screen.cursor.bg = 0
    screen.cursor.bold = screen.cursor.italic = False
    if gap and screen.cursor.x < screen.columns:
        screen.draw(gap[: screen.columns - screen.cursor.x])
    return end
