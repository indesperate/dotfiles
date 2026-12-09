from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from enum import StrEnum
from functools import lru_cache
from typing import TYPE_CHECKING, Any, NamedTuple

from ..common import HOME, OSC_URGENT_STATES, StatusEntry

if TYPE_CHECKING:
    from collections.abc import Sequence

    class LineEdit:
        current_input: str
        cursor_pos: int

        def clear(self) -> None: ...
        def add_text(self, text: str) -> None: ...
        def delete(self) -> bool: ...
        def split_at_cursor(self) -> tuple[str, str]: ...
        def on_key(self, ev: Any) -> bool: ...

    def wcswidth(text: str) -> int: ...
    def truncate_index(text: str, max_cols: int) -> int: ...
else:
    from kittens.tui.line_edit import LineEdit
    from kitty.fast_data_types import (
        truncate_point_for_length as truncate_index,
    )
    from kitty.fast_data_types import (
        wcswidth,
    )

POINTER_PUSH_HAND = "\x1b]22;>pointer\x1b\\"
POINTER_POP = "\x1b]22;<\x1b\\"

# Catppuccin Mocha truecolor palette.
TEXT = "#cdd6f4"
SUB1 = "#bac2de"
SUB0 = "#a6adc8"
OV1 = "#7f849c"
OV0 = "#6c7086"
SURFACE2 = "#585b70"
SURFACE1 = "#45475a"
SURFACE0 = "#313244"

RED = "#f38ba8"
RED_BG = "#3b2230"
GREEN = "#a6e3a1"
YELLOW = "#f9e2af"
BLUE = "#89b4fa"
CYAN = "#94e2d5"
CYAN_HI = "#d4f5ee"
PEACH = "#fab387"
MAUVE = "#cba6f7"

BORDER = SURFACE2
DIVIDER = SURFACE1
SEL_BG = SURFACE0
KEYCAP_BG = SURFACE1

SPINNER_FRAMES = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")

# Nerd Font glyphs. Pair every glyph with a trailing space when rendering so
# Kitty grants two cells instead of scaling the icon down into one cell.
ICON_LOCAL = "\U000f0322"
ICON_REMOTE = "\U000f048b"
ICON_LAN_OFF = "\U000f0319"
ICON_BOLT = "\uf0e7"
ICON_TERM = "\ue795"
ICON_INBOX = "\uf01c"
ICON_TREE = "\uf0e8"
ICON_WARN = "\uf071"
ICON_ERR = "\uea87"
ICON_CHECK = "\uf00c"
ICON_CHECK_ALL = "\U000f0139"
ICON_EYE = "\uea70"
ICON_DOT = "\uf111"
ICON_RING = "\uf10c"
ICON_TAB = "\U000f04e9"
ICON_FOLDER = "\uf07b"
ICON_CMD = "\uf120"
ICON_HOURGLASS = "\uf252"
ICON_QUESTION = "\uf059"
ICON_REFRESH = "\uf021"
ICON_MSG = "\uf27a"
ICON_STOP = "\uf04d"
ICON_JUMP = "\uf08e"
ICON_X = "\uf00d"
ICON_TRASH = "\uf1f8"
ICON_SEARCH = "\uf002"
ICON_PLUS = "\uf457"

_ANSI_RE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[PX^_][^\x1b]*\x1b\\|[@-Z\\-_])"
)
_CMD_WRAPPERS = frozenset(
    {"env", "sudo", "doas", "time", "nice", "nohup", "exec", "command"}
)
_ICON_GROUPS: tuple[tuple[tuple[str, ...], tuple[str, str]], ...] = (
    (("claude", "claude-code"), ("\uec82", PEACH)),
    (("codex",), ("\uec81", TEXT)),
    (("pi", "omp"), ("\U000f03ff", MAUVE)),
    (("opencode",), ("\ueac4", CYAN)),
    (("gemini",), ("\U000f0ae2", BLUE)),
    (("cursor",), ("\uec5c", CYAN)),
    (("aider",), ("\U000f06a9", GREEN)),
    (("fish",), ("\U000f023a", CYAN)),
    (("bash", "sh"), ("\uebca", GREEN)),
    (("zsh",), ("\U000f0b21", GREEN)),
    (("nu",), ("\uf27d", GREEN)),
    (("nvim",), ("\ue6ae", GREEN)),
    (("vim", "vi"), ("\ue62b", GREEN)),
    (("hx",), ("\uf044", MAUVE)),
    (("git", "lazygit", "jj"), ("\ue702", YELLOW)),
)
_PROGRAM_ICONS: dict[str, tuple[str, str]] = {
    name: spec for names, spec in _ICON_GROUPS for name in names
}
_STATE_COLORS: dict[str, str] = {
    "blocked": YELLOW,
    "error": RED,
    "failed": RED,
    "working": CYAN,
    "running": CYAN,
    "done": GREEN,
    "finished": GREEN,
    "seen": OV0,
    "idle": OV0,
    "connected": GREEN,
    "connecting": CYAN,
    "needs_login": YELLOW,
    "unreachable": RED,
}


class Mode(StrEnum):
    NORMAL = "normal"
    FILTER = "filter"
    PROMPT = "prompt"
    CONFIRM_RM = "confirm_rm"


class Seg(NamedTuple):
    text: str
    fg: str = ""
    bg: str = ""
    bold: bool = False
    italic: bool = False


class VisibleRow(NamedTuple):
    entry: StatusEntry
    match_score: int = 2
    collapsed: bool = False
    has_children: bool = False
    child_count: int = 0
    parent_key: str = ""
    chevron_cols: tuple[int, int] | None = None
    digit: int | None = None
    is_last_child: bool = False


class BodyLine(NamedTuple):
    text: str
    row_idx: int | None = None


class ActionBtn(NamedTuple):
    key: str
    icon: str
    label: str
    color: str


@dataclass
class PeekData:
    hc_id: str = ""
    lines: list[str] = field(default_factory=list)
    error: str = ""
    loading: bool = False


@dataclass
class Prompt:
    kind: str
    label: str
    hint: str
    text: str = ""
    prefix: str = ""
    error: str = ""
    ctx: Any = None


@lru_cache(maxsize=64)
def hex_to_rgb(color: str) -> tuple[int, int, int]:
    raw = color.lstrip("#")
    return (int(raw[0:2], 16), int(raw[2:4], 16), int(raw[4:6], 16))


@lru_cache(maxsize=64)
def blend_hex(fg: str, alpha: float, bg: str = "#0a0a10") -> str:
    fr, fg_c, fb = hex_to_rgb(fg)
    br, bg_c, bb = hex_to_rgb(bg)
    r = round(fr * alpha + br * (1.0 - alpha))
    g = round(fg_c * alpha + bg_c * (1.0 - alpha))
    b = round(fb * alpha + bb * (1.0 - alpha))
    return f"#{r:02x}{g:02x}{b:02x}"


def style(
    text: str,
    *,
    fg: str | None = None,
    bg: str | None = None,
    bold: bool = False,
    italic: bool = False,
) -> str:
    if not text:
        return ""
    start: list[str] = []
    end: list[str] = []
    if fg:
        r, g, b = hex_to_rgb(fg)
        start.append(f"38;2;{r};{g};{b}")
        end.append("39")
    if bg:
        r, g, b = hex_to_rgb(bg)
        start.append(f"48;2;{r};{g};{b}")
        end.append("49")
    if bold:
        start.append("1")
        end.append("22")
    if italic:
        start.append("3")
        end.append("23")
    return f"\x1b[{';'.join(start)}m{text}\x1b[{';'.join(end)}m" if start else text


def spinner(frame: int) -> str:
    return SPINNER_FRAMES[frame % len(SPINNER_FRAMES)]


def pulse_bright(frame: int) -> bool:
    return (frame % 10) < 7


def state_color(state: str, *, seen: bool = False) -> str:
    return OV0 if seen else _STATE_COLORS.get(state, OV1)


def state_glyph(state: str, *, seen: bool = False, frame: int = 0) -> tuple[str, str]:
    if seen:
        return ICON_EYE, OV0
    if state in ("working", "running", "connecting"):
        return spinner(frame), CYAN
    if state == "blocked":
        col = YELLOW if pulse_bright(frame) else blend_hex(YELLOW, 0.55)
        return ICON_WARN, col
    if state in ("error", "failed"):
        return ICON_ERR, RED
    if state in ("done", "finished"):
        return ICON_CHECK, GREEN
    return "·", OV0


def program_icon(
    app: str = "",
    title: str = "",
    *,
    fallback: tuple[str, str] = (ICON_TERM, OV1),
) -> tuple[str, str]:
    for raw in (app, title):
        saw_wrapper = False
        for tok in raw.strip().split():
            if ("=" in tok and not tok.startswith("-")) or (
                saw_wrapper and tok.startswith("-")
            ):
                continue
            base = os.path.basename(tok).lower().lstrip("-")
            if base in _CMD_WRAPPERS:
                saw_wrapper = True
                continue
            if icon := _PROGRAM_ICONS.get(base) or _PROGRAM_ICONS.get(
                base.rstrip("0123456789.-")
            ):
                return icon
            break
    return fallback


def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def truncate(text: str, max_cols: int) -> str:
    if max_cols <= 0:
        return ""
    clean = text.replace("\r", " ").replace("\n", " ")
    if wcswidth(clean) <= max_cols:
        return clean
    return "…" if max_cols == 1 else clean[: truncate_index(clean, max_cols - 1)] + "…"


def segs_width(segs: Sequence[Seg]) -> int:
    return sum(wcswidth(s.text) for s in segs if s.text)


def _clean_segs(segs: Sequence[Seg]) -> list[Seg]:
    return [
        Seg(
            s.text.replace("\r", " ").replace("\n", " "),
            s.fg,
            s.bg,
            s.bold,
            s.italic,
        )
        for s in segs
        if s.text
    ]


def _render_seg(seg: Seg, *, default_bg: str | None) -> str:
    bg = seg.bg or default_bg or None
    fg = seg.fg or None
    if not (fg or bg or seg.bold or seg.italic):
        return seg.text
    return style(seg.text, fg=fg, bg=bg, bold=seg.bold, italic=seg.italic)


def fit_segs(segs: Sequence[Seg], width: int, *, bg: str | None = None) -> str:
    if width <= 0:
        return ""
    cleaned = _clean_segs(segs)
    need_ellipsis = segs_width(cleaned) > width
    rem = max(0, width - int(need_ellipsis))
    out: list[str] = []
    used = 0
    for s in cleaned:
        if rem <= 0:
            break
        w = wcswidth(s.text)
        chunk = s.text if w <= rem else s.text[: truncate_index(s.text, rem)]
        if chunk:
            out.append(
                _render_seg(Seg(chunk, s.fg, s.bg, s.bold, s.italic), default_bg=bg)
            )
            cw = w if w <= rem else wcswidth(chunk)
            used += cw
            rem -= cw
    if need_ellipsis:
        out.append(_render_seg(Seg("…", OV0), default_bg=bg))
        used += 1
    if pad := max(0, width - used):
        out.append(_render_seg(Seg(" " * pad), default_bg=bg))
    return "".join(out)


def lr_segs(
    left: Sequence[Seg],
    right: Sequence[Seg],
    width: int,
    *,
    bg: str | None = None,
    min_left: int = 8,
) -> str:
    if width <= 0:
        return ""
    right_clean = _clean_segs(right)
    right_w = segs_width(right_clean)
    if right_clean and width - right_w - 1 < min_left:
        right_clean, right_w = [], 0
    if not right_clean:
        return fit_segs(left, width, bg=bg)
    left_str = fit_segs(left, max(0, width - right_w), bg=bg)
    right_str = "".join(_render_seg(s, default_bg=bg) for s in right_clean)
    return left_str + right_str


def session_segs(session: str, *, bold: bool = True, muted: bool = False) -> list[Seg]:
    if not session:
        return []
    name_fg = OV1 if muted else TEXT
    if ":" not in session:
        return [Seg(session, name_fg, bold=bold and not muted)]
    host, name = session.split(":", 1)
    return [
        Seg(f"{ICON_REMOTE} ", OV0 if muted else OV1),
        Seg(name, name_fg, bold=bold and not muted),
        Seg(f"@{host}", OV0),
    ]


def render_border_line(
    left_corner: str,
    right_corner: str,
    left: Sequence[Seg],
    right: Sequence[Seg],
    cols: int,
) -> str:
    left_w = segs_width(left)
    right_w = segs_width(right)
    if right and cols - 4 - left_w - right_w < 1:
        right, right_w = (), 0
    fill_n = max(0, cols - 4 - left_w - right_w)
    segs: list[Seg] = [
        Seg(f"{left_corner}─", BORDER),
        *left,
        Seg("─" * fill_n, BORDER),
        *right,
        Seg(f"─{right_corner}", BORDER),
    ]
    return fit_segs(segs, cols)


def is_needs_you(entry: StatusEntry) -> bool:
    return (
        entry.section == "osc"
        and not entry.seen
        and not entry.record_id
        and entry.state in OSC_URGENT_STATES
    )


def entry_filter_score(
    entry: StatusEntry, query: str, *, machine_name: str = ""
) -> int:
    tokens = query.strip().lower().split()
    if not tokens:
        return 2
    cwd = (
        "~" + entry.cwd[len(HOME) :]
        if entry.cwd == HOME or entry.cwd.startswith(HOME + "/")
        else entry.cwd
    )
    fields = (
        machine_name,
        entry.session,
        entry.title,
        entry.app,
        entry.msg,
        entry.tab_title,
        cwd,
        entry.record_id,
        entry.hc_id,
        entry.state,
        entry.kind or "",
    )
    haystack = " ".join(f for f in fields if f).lower()
    score = 2
    for tok in tokens:
        if tok in haystack:
            continue
        it = iter(haystack)
        if not all(ch in it for ch in tok):
            return 0
        score = 1
    return score


def action_for_entry(entry: StatusEntry) -> dict[str, Any] | None:
    if entry.window_id is not None:
        return {"action": "focus", "window_id": entry.window_id}
    if entry.section in ("task", "osc") and entry.hc_id:
        is_task = entry.section == "task"
        return {
            "action": "attach",
            "hc_id": entry.hc_id,
            "session": entry.session,
            "is_task": is_task,
            "cwd": entry.cwd,
            "title": entry.title[:40] if is_task else "",
        }
    return {"action": "open", "session": entry.session} if entry.session else None


def confirm_delete_text(entry: StatusEntry) -> str:
    if entry.section in ("task", "osc"):
        is_task = entry.section == "task"
        label = entry.title if is_task else (entry.app or entry.title)
        desc = (
            f"{entry.hc_id} ({truncate(label, 32)})"
            if label and label != entry.hc_id
            else entry.hc_id
        )
        return f"Kill {'task' if is_task else 'terminal'} {desc}?"
    if entry.live_count:
        return f"Kill {entry.live_count} terminal(s) and delete {entry.session!r}?"
    if entry.state == "detached":
        return f"Delete session {entry.session!r}?"
    return f"Close and delete open session {entry.session!r}?"


def delete_action_for_entry(
    entry: StatusEntry,
) -> tuple[dict[str, Any], str, str] | None:
    if entry.section == "session":
        return (
            {"action": "rm", "session": entry.session},
            f"deleted {entry.session}",
            f"deleting {entry.session}…",
        )
    if entry.section in ("task", "osc") and entry.hc_id:
        return (
            {"action": "rm_terminal", "hc_id": entry.hc_id},
            f"killed {entry.hc_id}",
            f"killing {entry.hc_id}…",
        )
    return None


def make_line_edit(initial: str = "") -> LineEdit:
    ed = LineEdit()
    if initial:
        ed.add_text(initial)
    return ed


def edit_line_key(ed: LineEdit, ev: Any) -> bool:
    if ev.matches("ctrl+u"):
        ed.clear()
        return True
    if ev.matches("ctrl+k"):
        before, _ = ed.split_at_cursor()
        ed.current_input = str(before)
        ed.cursor_pos = wcswidth(ed.current_input)
        return True
    if ev.matches("ctrl+w"):
        before, after = ed.split_at_cursor()
        trimmed = str(before).rstrip()
        cut = trimmed.rfind(" ")
        nbefore = trimmed[: cut + 1] if cut >= 0 else ""
        ed.current_input = nbefore + str(after)
        ed.cursor_pos = wcswidth(nbefore)
        return True
    return bool(ed.on_key(ev))


def render_edit_footer(
    prefix: str, ed: LineEdit, hint: str, inner_cols: int
) -> tuple[str, int]:
    text = str(ed.current_input).replace("\r", " ").replace("\n", " ")
    pref_w = wcswidth(prefix)
    cur_pos = int(ed.cursor_pos)
    if pref_w + wcswidth(text) + wcswidth(hint) <= inner_cols:
        return f"{prefix}{text}{hint}", min(inner_cols - 1, pref_w + cur_pos)
    if pref_w + wcswidth(text) <= inner_cols:
        return f"{prefix}{text}", min(inner_cols - 1, pref_w + cur_pos)

    avail = max(1, inner_cols - pref_w)
    before, after = ed.split_at_cursor()
    before_s = str(before).replace("\r", " ").replace("\n", " ")
    after_s = str(after).replace("\r", " ").replace("\n", " ")
    max_before = max(0, avail - 1)
    while before_s and wcswidth(before_s) > max_before:
        before_s = before_s[1:]
    rem_after = max(0, avail - wcswidth(before_s))
    vis_after = after_s[: truncate_index(after_s, rem_after)] if rem_after else ""
    return f"{prefix}{before_s}{vis_after}", min(
        inner_cols - 1, pref_w + wcswidth(before_s)
    )
