from __future__ import annotations

import os
import re
from functools import lru_cache
from typing import TYPE_CHECKING, Any, NamedTuple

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
    from kitty.fast_data_types import truncate_point_for_length as truncate_index
    from kitty.fast_data_types import wcswidth

POINTER_PUSH_HAND = "\x1b]22;>pointer\x1b\\"
POINTER_POP = "\x1b]22;<\x1b\\"

# Catppuccin Mocha Glass Minimal palette.
BASE = "#11111b"
TEXT, SUB1, SUB0 = "#cdd6f4", "#bac2de", "#a6adc8"
OV1, OV0 = "#7f849c", "#6c7086"
SURFACE2, SURFACE1, SURFACE0 = "#585b70", "#45475a", "#313244"
SEL_BG, TILE_BG, TILE_ACTIVE_BG = "#313244", "#181825", "#222234"
BORDER, DIVIDER = "#585b70", "#45475a"
RED, GREEN, YELLOW = "#f38ba8", "#a6e3a1", "#f9e2af"
BLUE, CYAN, PEACH, MAUVE = "#89b4fa", "#94e2d5", "#fab387", "#cba6f7"

SPINNER_FRAMES = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")

# Every PUA Nerd Font icon (ord >= 0xE000) carries a trailing ASCII space so
# Kitty allocates 2 cells and never clips the right half of the glyph.
ICON_BOLT, ICON_SESSIONS, ICON_PROGRAMS = "\uf0e7 ", "\uf0e8 ", "\U000f06a9 "
ICON_LOCAL, ICON_REMOTE, ICON_TAB, ICON_FOLDER = (
    "\U000f0322 ",
    "\U000f048b ",
    "\U000f04e9 ",
    "\U000f0256 ",
)
ICON_WARN, ICON_ERR, ICON_CHECK = "\uf071 ", "\uea87 ", "\uf00c "
ICON_TERM, ICON_CMD = "\ue795 ", "\uf120 "
ICON_PLUS, ICON_EDIT, ICON_TRASH, ICON_REFRESH = (
    "\uf457 ",
    "\uf044 ",
    "\uf1f8 ",
    "\uf021 ",
)
ICON_SPLIT_R, ICON_SPLIT_D, ICON_CLOSE = "\ueb56 ", "\ueb57 ", "\uf00d "

_ANSI_RE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[PX^_][^\x1b]*\x1b\\|[@-Z\\-_])"
)
_CMD_WRAPPERS = frozenset(
    {"env", "sudo", "doas", "time", "nice", "nohup", "exec", "command"}
)
_STATE_COLORS = {
    "blocked": YELLOW,
    "error": RED,
    "failed": RED,
    "working": CYAN,
    "running": CYAN,
    "done": GREEN,
    "finished": GREEN,
    "idle": OV0,
}
_PROG_MATCHES: tuple[tuple[tuple[str, ...], tuple[str, str]], ...] = (
    (("claude",), ("\uec82 ", PEACH)),
    (("codex",), ("\uec81 ", TEXT)),
    (("gemini",), ("\U000f0ae2 ", BLUE)),
    (("pi", "omp"), ("π ", MAUVE)),
    (("opencode",), ("\ueac4 ", CYAN)),
    (("nvim",), ("\ue6ae ", GREEN)),
    (("vim", "vi"), ("\ue62b ", GREEN)),
    (("fish",), ("\U000f023a ", CYAN)),
    (("bash", "sh"), ("\uebca ", GREEN)),
    (("zsh",), ("\U000f0b21 ", GREEN)),
    (("git", "lazygit", "jj"), ("\ue702 ", YELLOW)),
)


class Seg(NamedTuple):
    text: str
    fg: str = ""
    bg: str = ""
    bold: bool = False
    italic: bool = False
    ul_color: str = ""


class ActionBtn(NamedTuple):
    key: str
    icon: str
    label: str
    color: str
    primary: bool = False


@lru_cache(maxsize=256)
def _hex_rgb(hex_color: str) -> tuple[int, int, int]:
    h = hex_color.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


@lru_cache(maxsize=512)
def blend_hex(fg: str, alpha: float, bg: str = BASE) -> str:
    fr, fg_c, fb = _hex_rgb(fg)
    br, bg_c, bb = _hex_rgb(bg)
    inv = 1.0 - alpha
    return f"#{round(fr * alpha + br * inv):02x}{round(fg_c * alpha + bg_c * inv):02x}{round(fb * alpha + bb * inv):02x}"


@lru_cache(maxsize=512)
def _sgr(fg: str, bg: str, bold: bool, italic: bool, ul_color: str = "") -> str:
    codes: list[str] = []
    if fg:
        r, g, b = _hex_rgb(fg)
        codes.append(f"38;2;{r};{g};{b}")
    if bg:
        r, g, b = _hex_rgb(bg)
        codes.append(f"48;2;{r};{g};{b}")
    if bold:
        codes.append("1")
    if italic:
        codes.append("3")
    if ul_color:
        r, g, b = _hex_rgb(ul_color)
        codes.append(f"4;58;2;{r};{g};{b}")
    return f"\x1b[{';'.join(codes)}m" if codes else ""


def style(
    text: str,
    *,
    fg: str = "",
    bg: str = "",
    bold: bool = False,
    italic: bool = False,
    ul_color: str = "",
) -> str:
    if not text:
        return ""
    seq = _sgr(fg, bg, bold, italic, ul_color)
    return f"{seq}{text}\x1b[0m" if seq else text


def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def ensure_pua_spacing(text: str) -> str:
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


def truncate(text: str, max_cols: int) -> str:
    if max_cols <= 0 or not text:
        return ""
    safe = ensure_pua_spacing(text)
    if wcswidth(safe) <= max_cols:
        return safe
    if max_cols == 1:
        return "…"
    cut = truncate_index(safe, max_cols - 1)
    while cut > 0 and ord(safe[cut - 1]) >= 0xE000:
        cut -= 1
    return _safe_rstrip(safe[:cut]) + "…"


def segs_width(segs: Sequence[Seg]) -> int:
    return sum(wcswidth(s.text) for s in segs)


def render_segs(segs: Sequence[Seg]) -> str:
    return "".join(
        style(
            s.text,
            fg=s.fg,
            bg=s.bg,
            bold=s.bold,
            italic=s.italic,
            ul_color=s.ul_color,
        )
        for s in segs
    )


def fit_segs(segs: Sequence[Seg], width: int, *, fill_bg: str = "") -> str:
    if width <= 0:
        return ""
    out: list[str] = []
    used = 0
    for seg in segs:
        if used >= width:
            break
        if not seg.text:
            continue
        w = wcswidth(seg.text)
        if used + w <= width:
            out.append(
                style(
                    seg.text,
                    fg=seg.fg,
                    bg=seg.bg,
                    bold=seg.bold,
                    italic=seg.italic,
                    ul_color=seg.ul_color,
                )
            )
            used += w
            continue
        cut = truncate_index(seg.text, width - used)
        while cut > 0 and ord(seg.text[cut - 1]) >= 0xE000:
            cut -= 1
        if cut > 0:
            piece = seg.text[:cut]
            out.append(
                style(
                    piece,
                    fg=seg.fg,
                    bg=seg.bg,
                    bold=seg.bold,
                    italic=seg.italic,
                    ul_color=seg.ul_color,
                )
            )
            used += wcswidth(piece)
        break
    if used < width:
        pad = " " * (width - used)
        out.append(style(pad, bg=fill_bg) if fill_bg else pad)
    return "".join(out)


def state_color(state: str) -> str:
    return _STATE_COLORS.get(state, OV1)


def state_glyph(state: str, frame: int) -> tuple[str, str]:
    if state in ("working", "running"):
        return f"{SPINNER_FRAMES[frame % len(SPINNER_FRAMES)]} ", CYAN
    if state == "blocked":
        return ICON_WARN, YELLOW if (frame % 12) < 9 else blend_hex(YELLOW, 0.55)
    if state in ("error", "failed"):
        return ICON_ERR, RED
    if state in ("done", "finished"):
        return ICON_CHECK, GREEN
    return "· ", OV0


def program_icon(app_or_title: str) -> tuple[str, str]:
    prog = ""
    for tok in (app_or_title or "").strip().split():
        base = os.path.basename(tok).lstrip("-").lower()
        if base not in _CMD_WRAPPERS and "=" not in base:
            prog = base
            break
    if not prog:
        return ICON_TERM, OV1
    for names, spec in _PROG_MATCHES:
        if prog in names:
            return spec
    for names, spec in _PROG_MATCHES:
        if any(len(n) > 2 and n in prog for n in names):
            return spec
    return ICON_TERM, OV1


def num_box_segs(
    digit: int | None,
    *,
    active: bool,
    lifted: bool = False,
    empty_bg: str = "",
    seam: str = "",
) -> list[Seg]:
    if digit is None:
        return [Seg("   ", bg=empty_bg)]
    if lifted:
        return [
            Seg(f" {digit} ", PEACH, blend_hex(PEACH, 0.28), bold=True, ul_color=seam)
        ]
    fg = blend_hex(PEACH, 0.62 if active else 0.34)
    bg = blend_hex(PEACH, 0.11 if active else 0.05)
    return [Seg(f" {digit} ", fg, bg, bold=True, ul_color=seam)]


def icon_gap(icon: str) -> str:
    """Return an extra separating space after a 2-cell Nerd Font PUA icon."""
    return " " if icon and ord(icon[0]) >= 0xE000 else ""


def chip_segs(
    icon: str,
    label: str,
    *,
    color: str,
    value: str = "",
    value_icon: str = "",
    value_icon_color: str = "",
) -> list[Seg]:
    cap_bg, body_bg = blend_hex(color, 0.22), blend_hex(color, 0.12)
    safe_label = ensure_pua_spacing(label)
    if value or value_icon:
        segs = [
            Seg(f" {icon}{icon_gap(icon)}{safe_label} ", color, cap_bg, bold=True),
            Seg(" ", TEXT, body_bg),
        ]
        if value_icon:
            segs.append(Seg(value_icon, value_icon_color or TEXT, body_bg))
        if value:
            vgap = icon_gap(value_icon) if value_icon else ""
            segs.append(
                Seg(f"{vgap}{ensure_pua_spacing(value)} ", TEXT, body_bg, bold=True)
            )
        return segs
    return [Seg(f" {icon}", color, cap_bg), Seg(f" {safe_label} ", TEXT, body_bg)]


def button_segs(
    btn: ActionBtn, *, hovered: bool = False, compact: bool = False
) -> list[Seg]:
    if hovered:
        k_fg, k_bg, b_bg, ic_fg, bold = (
            BASE,
            btn.color,
            blend_hex(btn.color, 0.42),
            TEXT,
            True,
        )
    elif btn.primary:
        k_fg, k_bg, b_bg, ic_fg, bold = (
            btn.color,
            blend_hex(btn.color, 0.36),
            blend_hex(btn.color, 0.22),
            btn.color,
            True,
        )
    else:
        k_fg, k_bg, b_bg, ic_fg, bold = (
            btn.color,
            blend_hex(btn.color, 0.25),
            blend_hex(btn.color, 0.14),
            btn.color,
            False,
        )
    if compact:
        return [
            Seg(f" {btn.key} ", k_fg, k_bg, bold=True),
            Seg(f" {btn.label} ", TEXT, b_bg, bold=bold),
        ]
    return [
        Seg(f" {btn.key} ", k_fg, k_bg, bold=True),
        Seg(f" {btn.icon}", ic_fg, b_bg),
        Seg(f"{icon_gap(btn.icon)}{btn.label} ", TEXT, b_bg, bold=bold),
    ]


def make_line_edit() -> LineEdit:
    return LineEdit()
