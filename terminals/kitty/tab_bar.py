from __future__ import annotations

import importlib
import unicodedata
from functools import wraps
from typing import Any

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

# Nerd Font glyphs
_LEFT_CAP = "\ue0b6"
_RIGHT_CAP = "\ue0b4"
_ICON_TERM = "\ue795"
_ICON_BELL = "\U000f009e"
_ICON_ZOOM = "\U000f004c"
_ICON_BLOCKED = "\uf071"
_ICON_ERROR = "\ue654"
_ICON_DONE = "\uf00c"
_ICON_WORKING = "\uf110"
_ICON_PAUSED = "\uf04c"

_STATUS_STYLE: dict[str, tuple[str, int]] = {
    "blocked": (_ICON_BLOCKED, _YELLOW),
    "error": (_ICON_ERROR, _RED),
    "done": (_ICON_DONE, _GREEN),
    "working": (_ICON_WORKING, _SAPPHIRE),
}

_USER_VAR_HC_HUB = "hc_hub"
_USER_VAR_HC_SESSION = "hc_session"
_SESSION_MIN_GAP = 2
_SESSION_MIN_LABEL_COLS = 4  # Enough for "[a…]"
_ALIGN_HOOK_ATTR = "_catppuccin_herdr_session_align"


def _opt_import(name: str) -> Any:
    try:
        return importlib.import_module(name)
    except ImportError:
        return None


_fdt = _opt_import("kitty.fast_data_types")


def _rgb(color: int) -> int:
    return (color << 8) | 2


def _get_boss() -> Any:
    if _fdt is None:
        return None
    getter = getattr(_fdt, "get_boss", None)
    return getter() if callable(getter) else None


def _char_width(ch: str) -> int:
    if not ch or unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _wcswidth(text: str) -> int:
    if _fdt is not None:
        fn = getattr(_fdt, "wcswidth", None)
        if callable(fn):
            return max(0, int(fn(text)))
    return sum(_char_width(ch) for ch in text)


def _truncate_text(text: str, max_cols: int) -> str:
    if max_cols <= 0 or not text:
        return ""
    if _wcswidth(text) <= max_cols:
        return text
    if max_cols == 1:
        return "…"
    target = max_cols - 1
    if _fdt is not None:
        fn = getattr(_fdt, "truncate_point_for_length", None)
        if callable(fn):
            idx = int(fn(text, target))
            return text[:idx].rstrip() + "…"
    out: list[str] = []
    width = 0
    for ch in text:
        w = _char_width(ch)
        if width + w > target:
            break
        out.append(ch)
        width += w
    return "".join(out).rstrip() + "…"


def _herdr_session_name(os_window_id: int) -> str:
    boss = _get_boss()
    if boss is None:
        return ""
    tm = boss.os_window_map.get(os_window_id)
    if tm is None:
        return ""

    active = getattr(tm, "active_window", None)
    if active is not None:
        uv = getattr(active, "user_vars", None) or {}
        if not uv.get(_USER_VAR_HC_HUB) and (
            sess := str(uv.get(_USER_VAR_HC_SESSION) or "").strip()
        ):
            return sess

    for tab in getattr(tm, "tabs", ()) or ():
        for win in tab:
            uv = getattr(win, "user_vars", None) or {}
            if uv.get(_USER_VAR_HC_HUB):
                continue
            if sess := str(uv.get(_USER_VAR_HC_SESSION) or "").strip():
                return sess
    return ""


def _tab_status_badge(tab_data: Any) -> tuple[str, int] | None:
    boss = _get_boss()
    if boss is None or tab_data.tab_id < 0:
        return None
    tab = boss.tab_for_id(tab_data.tab_id)
    if tab is None:
        return None

    # 1. OSC 7501 program status across windows in the tab (most urgent wins).
    items: list[tuple[Any, tuple[int, int]]] = []
    for win in tab:
        ps = getattr(win, "program_status", None)
        if not ps:
            continue
        rec = ps.most_urgent()
        if rec is not None:
            items.append((rec, ps.rank(rec)))
    if items:
        best = max(items, key=lambda item: item[1])[0]
        state_name = str(getattr(best.state, "value", best.state))
        if style := _STATUS_STYLE.get(state_name):
            icon, color = style
            count = sum(1 for rec, _ in items if rec.state == best.state)
            parts = [icon]
            if count > 1:
                parts.append(str(count))
            if state_name == "working" and best.progress is not None:
                parts.append(f"{best.progress}%")
            return " ".join(parts), color

    # 2. Fallback: OSC 9;4 progress from the last focused window reporting progress.
    prog_wid = getattr(tab, "last_focused_window_with_progress_id", 0) or getattr(
        tab_data, "last_focused_window_with_progress_id", 0
    )
    if prog_wid:
        win = boss.window_id_map.get(prog_wid)
        prog = getattr(win, "progress", None) if win is not None else None
        if prog is not None:
            pname = str(getattr(prog.state, "name", prog.state))
            if pname == "error":
                return _ICON_ERROR, _RED
            if pname == "indeterminate":
                return _ICON_WORKING, _SAPPHIRE
            if pname == "paused":
                return f"{_ICON_PAUSED} {prog.percent}%", _YELLOW
            if pname == "set":
                return f"{_ICON_WORKING} {prog.percent}%", _SAPPHIRE
    return None


def _fit_body(
    title: str,
    status: tuple[str, int] | None,
    suffixes: list[tuple[str, int]],
    inner_budget: int,
    *,
    is_active: bool,
    max_title_len: int,
) -> tuple[tuple[str, int] | None, str, list[tuple[str, int]]]:
    capped_title = (
        _truncate_text(title, max_title_len) if max_title_len > 0 and title else title
    )
    min_title = 1 if capped_title else 0
    remaining = inner_budget

    # Reserve suffix icons (zoom / bell) when they leave room for at least 1 title cell.
    drawn_suffixes: list[tuple[str, int]] = []
    extra_active_pad = 1 if is_active else 0
    for icon, color in suffixes:
        # Active pill appends a trailing space after suffix icons so Nerd Font glyphs
        # do not crowd the right half-circle cap.
        pad = extra_active_pad if not drawn_suffixes else 0
        need = 1 + _wcswidth(icon) + pad
        if remaining >= need + min_title:
            drawn_suffixes.append((icon, color))
            remaining -= need

    drawn_status: tuple[str, int] | None = None
    if status is not None:
        st_text, st_color = status
        need = _wcswidth(st_text) + (1 if capped_title else 0)
        if remaining >= need + min_title:
            drawn_status = (st_text, st_color)
            remaining -= need

    drawn_title = _truncate_text(capped_title, remaining) if capped_title else ""
    return drawn_status, drawn_title, drawn_suffixes


def _draw_herdr_session(tb: Any, os_window_id: int) -> None:
    if not getattr(tb, "tab_extents", ()):
        return
    session = _herdr_session_name(os_window_id)
    if not session:
        return

    screen = tb.screen
    prefix = f"{_ICON_TERM} "
    # Leave column 0 untouched (bg=0) so OS-window edge strips stay transparent.
    prefix_cols = 1 + _wcswidth(prefix)
    full_label = f"[{session}]"
    full_cols = prefix_cols + _wcswidth(full_label)

    first_tab_x = int(tb.tab_extents[0].x.start)
    last_tab_end = int(tb.tab_extents[-1].x.end)
    right_free = max(0, int(screen.columns) - 1 - last_tab_end)

    needed = full_cols + _SESSION_MIN_GAP
    if first_tab_x < needed and right_free > 0:
        extra = min(needed - first_tab_x, right_free)
        if extra > 0:
            screen.cursor.fg = 0
            screen.cursor.bg = 0
            screen.cursor.bold = False
            screen.cursor.italic = False
            screen.cursor.x = 0
            screen.insert_characters(extra)
            tb.tab_extents = tuple(te.shifted(x=extra) for te in tb.tab_extents)
            first_tab_x += extra

    avail = first_tab_x - _SESSION_MIN_GAP - prefix_cols
    if avail < _SESSION_MIN_LABEL_COLS:
        return

    label = (
        full_label
        if _wcswidth(full_label) <= avail
        else f"[{_truncate_text(session, avail - 2)}]"
    )

    saved_x = screen.cursor.x
    screen.cursor.x = 1
    screen.cursor.bg = 0
    screen.cursor.italic = False
    screen.cursor.bold = False
    screen.cursor.fg = _rgb(_MAUVE)
    screen.draw(prefix)
    screen.cursor.bold = True
    screen.cursor.fg = _rgb(_LAVENDER)
    screen.draw(label)
    screen.cursor.fg = 0
    screen.cursor.bg = 0
    screen.cursor.bold = False
    screen.cursor.x = saved_x


def _ensure_align_hook(os_window_id: int) -> None:
    boss = _get_boss()
    if boss is None:
        return
    tm = boss.os_window_map.get(os_window_id)
    tb = getattr(tm, "tab_bar", None) if tm is not None else None
    if tb is None:
        return
    orig_align = getattr(tb, "align", None)
    if not callable(orig_align) or getattr(orig_align, _ALIGN_HOOK_ATTR, False):
        return

    @wraps(orig_align)
    def _aligned_with_session() -> None:
        orig_align()
        cur_boss = _get_boss()
        cur_tm = (
            cur_boss.os_window_map.get(os_window_id) if cur_boss is not None else None
        )
        cur_tb = getattr(cur_tm, "tab_bar", None) if cur_tm is not None else None
        if cur_tb is not None:
            _draw_herdr_session(cur_tb, os_window_id)

    setattr(_aligned_with_session, _ALIGN_HOOK_ATTR, True)
    tb.align = _aligned_with_session


def draw_tab(
    draw_data: Any,
    screen: Any,
    tab: Any,
    before: int,
    max_tab_length: int,
    index: int,
    is_last: bool,
    extra_data: Any,
) -> int:
    if (
        is_last
        and not extra_data.for_layout
        and draw_data.tab_bar_edge not in ("left", "right")
    ):
        _ensure_align_hook(draw_data.os_window_id)

    gap = ""
    if not is_last:
        if max_tab_length >= 8:
            gap = "  "
        elif max_tab_length >= 4:
            gap = " "
    budget = max(1, max_tab_length - len(gap))

    # Synthetic button (e.g. '+' shown while dragging a window onto the tab bar).
    if tab.tab_id < 0:
        label = " ".join(str(tab.title or "+").split()) or "+"
        screen.cursor.italic = False
        if tab.is_active and budget >= _wcswidth(label) + 2:
            screen.cursor.bg = 0
            screen.cursor.bold = False
            screen.cursor.fg = _rgb(_MAUVE)
            screen.draw(_LEFT_CAP)
            screen.cursor.bg = _rgb(_MAUVE)
            screen.cursor.fg = _rgb(_CRUST)
            screen.cursor.bold = True
            screen.draw(label)
            screen.cursor.bg = 0
            screen.cursor.bold = False
            screen.cursor.fg = _rgb(_MAUVE)
            screen.draw(_RIGHT_CAP)
        else:
            screen.cursor.bg = 0
            screen.cursor.bold = bool(tab.is_active)
            screen.cursor.fg = _rgb(_MAUVE if tab.is_active else _OVERLAY2)
            screen.draw(_truncate_text(label, budget))
        end = int(screen.cursor.x)
        screen.cursor.fg = 0
        screen.cursor.bg = 0
        screen.cursor.bold = False
        if gap and screen.cursor.x < screen.columns:
            screen.draw(gap[: screen.columns - screen.cursor.x])
        return end

    idx_str = str(index)
    title = " ".join(str(tab.title or "").split())
    status = _tab_status_badge(tab)
    suffixes: list[tuple[str, int]] = []
    if tab.layout_name == "stack":
        suffixes.append((_ICON_ZOOM, _MAUVE if tab.is_active else _OVERLAY2))
    if tab.needs_attention and not tab.is_active:
        suffixes.append((_ICON_BELL, _YELLOW))

    screen.cursor.italic = False

    if tab.is_active:
        # Pill layout: {index}  [status ]{title}[ zoom ]
        chrome = len(idx_str) + 4  #  + idx + ' ' + ' ' + 
        if budget < chrome + 1:
            if budget >= len(idx_str) + 2:
                screen.cursor.bg = 0
                screen.cursor.bold = False
                screen.cursor.fg = _rgb(_MAUVE)
                screen.draw(_LEFT_CAP)
                screen.cursor.bg = _rgb(_MAUVE)
                screen.cursor.fg = _rgb(_CRUST)
                screen.cursor.bold = True
                screen.draw(idx_str)
                screen.cursor.bg = 0
                screen.cursor.bold = False
                screen.cursor.fg = _rgb(_MAUVE)
                screen.draw(_RIGHT_CAP)
            else:
                screen.cursor.bg = _rgb(_MAUVE)
                screen.cursor.fg = _rgb(_CRUST)
                screen.cursor.bold = True
                screen.draw(_truncate_text(idx_str, budget))
        else:
            drawn_status, drawn_title, drawn_suffixes = _fit_body(
                title,
                status,
                suffixes,
                budget - chrome,
                is_active=True,
                max_title_len=int(getattr(draw_data, "max_tab_title_length", 0) or 0),
            )
            screen.cursor.bg = 0
            screen.cursor.bold = False
            screen.cursor.fg = _rgb(_MAUVE)
            screen.draw(_LEFT_CAP)

            screen.cursor.bg = _rgb(_MAUVE)
            screen.cursor.fg = _rgb(_CRUST)
            screen.cursor.bold = True
            screen.draw(f"{idx_str} ")

            screen.cursor.bg = _rgb(_SURFACE1)
            screen.cursor.fg = _rgb(_TEXT)
            screen.cursor.bold = False
            screen.draw(" ")

            if drawn_status is not None:
                st_text, st_color = drawn_status
                screen.cursor.fg = _rgb(st_color)
                screen.draw(f"{st_text} " if drawn_title else st_text)

            if drawn_title:
                screen.cursor.fg = _rgb(_TEXT)
                screen.cursor.bold = True
                screen.draw(drawn_title)
                screen.cursor.bold = False

            for icon, color in drawn_suffixes:
                screen.cursor.fg = _rgb(color)
                screen.draw(f" {icon}")
            if drawn_suffixes:
                screen.draw(" ")

            screen.cursor.bg = 0
            screen.cursor.fg = _rgb(_SURFACE1)
            screen.draw(_RIGHT_CAP)
    else:
        # Glass Minimal inactive tab: floats directly over transparent terminal glass (bg=0).
        screen.cursor.bg = 0
        if budget < len(idx_str) + 2:
            screen.cursor.fg = _rgb(_OVERLAY2)
            screen.cursor.bold = True
            screen.draw(_truncate_text(idx_str, budget))
        else:
            drawn_status, drawn_title, drawn_suffixes = _fit_body(
                title,
                status,
                suffixes,
                budget - (len(idx_str) + 1),
                is_active=False,
                max_title_len=int(getattr(draw_data, "max_tab_title_length", 0) or 0),
            )
            screen.cursor.fg = _rgb(_OVERLAY2)
            screen.cursor.bold = True
            screen.draw(idx_str)
            screen.cursor.bold = False

            if drawn_status is not None or drawn_title or drawn_suffixes:
                screen.draw(" ")

            if drawn_status is not None:
                st_text, st_color = drawn_status
                screen.cursor.fg = _rgb(st_color)
                screen.draw(f"{st_text} " if drawn_title else st_text)

            if drawn_title:
                screen.cursor.fg = _rgb(_SUBTEXT1)
                screen.draw(drawn_title)

            for icon, color in drawn_suffixes:
                screen.cursor.fg = _rgb(color)
                screen.draw(f" {icon}")

    end = int(screen.cursor.x)
    screen.cursor.fg = 0
    screen.cursor.bg = 0
    screen.cursor.bold = False
    screen.cursor.italic = False
    if gap and screen.cursor.x < screen.columns:
        screen.draw(gap[: screen.columns - screen.cursor.x])
    return end
