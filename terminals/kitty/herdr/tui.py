from __future__ import annotations

import importlib
import os
import unicodedata
from contextlib import nullcontext
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, NamedTuple

from .common import HOME, StatusEntry

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

SPINNER_FRAMES = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")
ICON_LOCAL, ICON_REMOTE, ICON_ACTIVITY, ICON_TERM = (
    "\U000f0322",
    "\U000f048b",
    "\uf0e7",
    "\ue795",
)

_OSC_STYLE: dict[str, tuple[str, str, bool]] = {
    "blocked": ("\uf071", "yellow", True),
    "error": ("\uea87", "red", True),
    "done": ("\uf00c", "green", True),
    "working": (SPINNER_FRAMES[0], "cyan", False),
    "seen": ("\uea70", "gray", False),
    "idle": ("·", "gray", False),
}
_TASK_STYLE: dict[str, tuple[str, str, bool]] = {
    "failed": ("\uea87", "red", True),
    "running": (SPINNER_FRAMES[0], "cyan", False),
    "finished": ("\uf00c", "green", False),
}
_CMD_WRAPPERS = frozenset(
    {"env", "sudo", "doas", "time", "nice", "nohup", "exec", "command"}
)
_ICON_GROUPS: tuple[tuple[tuple[str, ...], tuple[str, str]], ...] = (
    (("claude", "claude-code"), ("\uec82", "magenta")),
    (("codex",), ("\uec81", "cyan")),
    (("pi", "omp"), ("\U000f03ff", "magenta")),
    (("opencode",), ("\ueac4", "cyan")),
    (("gemini",), ("\U000f0ae2", "blue")),
    (("cursor",), ("\uec5c", "cyan")),
    (("aider",), ("\U000f06a9", "green")),
    (("fish",), ("\U000f023a", "cyan")),
    (("bash", "sh"), ("\uebca", "green")),
    (("zsh",), ("\U000f0b21", "green")),
    (("nu",), ("\uf27d", "green")),
    (("tmux", "zellij"), ("\uebeb", "green")),
    (("nvim",), ("\ue6ae", "green")),
    (("vim", "vi"), ("\ue62b", "green")),
    (("hx",), ("\uf044", "magenta")),
    (("git", "gitui", "lazygit", "jj", "tuicr"), ("\ue702", "yellow")),
    (("gh",), ("\ue709", "cyan")),
    (("python", "pytest", "uv"), ("\ue606", "yellow")),
    (("cargo", "rustc"), ("\ue7a8", "yellow")),
    (("go",), ("\ue627", "cyan")),
    (("node", "bun", "deno"), ("\ue718", "green")),
    (("lua",), ("\ue620", "blue")),
    (("gcc", "clang", "make", "cmake", "gdb"), ("\ue61d", "blue")),
    (("mise",), ("\uf0ad", "yellow")),
    (("paru",), ("\uf303", "cyan")),
    (("docker",), ("\uf308", "blue")),
    (("kubectl",), ("\U000f10fe", "blue")),
    (("ssh",), (ICON_REMOTE, "cyan")),
    (("btop", "htop"), ("\uf080", "cyan")),
    (("yazi",), ("\uf07b", "yellow")),
)
_PROGRAM_ICONS: dict[str, tuple[str, str]] = {
    name: spec for names, spec in _ICON_GROUPS for name in names
}


def _opt_import(name: str) -> Any:
    try:
        return importlib.import_module(name)
    except ImportError:
        return None


_fdt = _opt_import("kitty.fast_data_types")
_tui_handler = _opt_import("kittens.tui.handler")
_tui_loop = _opt_import("kittens.tui.loop")
_tui_ops = _opt_import("kittens.tui.operations")

styled: Callable[..., str] = (
    _tui_ops.styled if _tui_ops is not None else (lambda text, **_kw: text)
)
pending_update: Callable[[Any], Any] = (
    _tui_ops.pending_update if _tui_ops is not None else (lambda _w: nullcontext())
)
if TYPE_CHECKING:
    import asyncio

    class BaseHandler:
        screen_size: Any
        cmd: Any
        asyncio_loop: asyncio.AbstractEventLoop

        def write(self, data: bytes | str) -> None: ...
        def on_resize(self, new_size: Any) -> None: ...
        def on_mouse_event(self, mouse_event: Any) -> None: ...
else:
    BaseHandler: Any = _tui_handler.Handler if _tui_handler is not None else object

TuiLoop: Any = _tui_loop.Loop if _tui_loop is not None else None
MouseTracking: Any = getattr(_tui_ops, "MouseTracking", None)
MouseButton: Any = getattr(_tui_loop, "MouseButton", None)
EventType: Any = getattr(_tui_loop, "EventType", None)


class Seg(NamedTuple):
    text: str
    fg: str = ""
    bold: bool = False
    dim: bool = False


class VisibleRow(NamedTuple):
    entry: StatusEntry
    match_score: int = 2
    collapsed: bool = False
    has_children: bool = False
    child_count: int = 0
    parent_key: str = ""
    chevron_cols: tuple[int, int] | None = None


@dataclass
class Prompt:
    kind: str
    label: str
    hint: str
    text: str = ""
    prefix: str = ""
    error: str = ""
    ctx: Any = None


def spinner(frame: int) -> str:
    return SPINNER_FRAMES[frame % len(SPINNER_FRAMES)]


def pulse_bright(frame: int) -> bool:
    return (frame % 10) < 7


def osc_style(state: str, *, frame: int = 0) -> tuple[str, str, bool]:
    if state == "working":
        return (spinner(frame), "cyan", False)
    if state == "blocked":
        return ("\uf071", "yellow", pulse_bright(frame))
    return _OSC_STYLE.get(state, ("·", "gray", False))


def task_style(state: str, *, frame: int = 0) -> tuple[str, str, bool]:
    if state == "running":
        return (spinner(frame), "cyan", False)
    return _TASK_STYLE.get(state, ("\uf00c", "green", False))


def is_task_entry(entry: StatusEntry) -> bool:
    return entry.section == "task" or (entry.section == "pane" and entry.kind == "task")


def program_icon(
    app: str = "", title: str = "", *, fallback: tuple[str, str] = (ICON_TERM, "green")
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


def _char_width(ch: str) -> int:
    if not ch or unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def wcswidth(text: str) -> int:
    if _fdt is not None:
        return int(_fdt.wcswidth(text))
    return sum(_char_width(ch) for ch in text)


def truncate_index(text: str, max_cols: int) -> int:
    if _fdt is not None:
        return int(_fdt.truncate_point_for_length(text, max_cols))
    width = 0
    for idx, ch in enumerate(text):
        cw = _char_width(ch)
        if width + cw > max_cols:
            return idx
        width += cw
    return len(text)


def truncate(text: str, max_cols: int) -> str:
    if max_cols <= 0:
        return ""
    clean = text.replace("\r", " ").replace("\n", " ")
    if wcswidth(clean) <= max_cols:
        return clean
    return "…" if max_cols == 1 else clean[: truncate_index(clean, max_cols - 1)] + "…"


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
    if entry.section in ("task", "osc", "pane") and entry.hc_id:
        is_task = is_task_entry(entry)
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
    if entry.section == "machine":
        return f"Remove machine {entry.title!r}? (remote terminals keep running)"
    if entry.section in ("task", "osc", "pane"):
        is_task = is_task_entry(entry)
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
    if entry.section == "machine":
        return (
            {"action": "machine_rm", "machine": entry.title},
            f"removed machine {entry.title}",
            f"removing {entry.title}…",
        )
    if entry.section in ("task", "osc", "pane") and entry.hc_id:
        return (
            {"action": "rm_terminal", "hc_id": entry.hc_id},
            f"killed {entry.hc_id}",
            f"killing {entry.hc_id}…",
        )
    return None


def _clean_segs(segs: Sequence[Seg]) -> list[Seg]:
    return [
        Seg(s.text.replace("\r", " ").replace("\n", " "), s.fg, s.bold, s.dim)
        for s in segs
        if s.text
    ]


def _style_seg(seg: Seg, *, bg: str | None) -> str:
    dim = seg.dim and bg is None
    if not seg.text or not (seg.fg or seg.bold or dim or bg):
        return seg.text
    return styled(
        seg.text, fg=seg.fg or None, bg=bg, bold=seg.bold or None, dim=dim or None
    )


def render_row_aligned(
    left: Sequence[Seg],
    right: Sequence[Seg] = (),
    *,
    cols: int,
    selected: bool = False,
) -> str:
    width = max(1, cols)
    bg = "black" if selected else None
    accent = Seg("▎", "cyan", bold=True) if selected else Seg(" ")
    left_clean = _clean_segs((accent, *left))
    right_clean = _clean_segs(right)
    right_w = sum(wcswidth(s.text) for s in right_clean)
    if right_clean and width - (right_w + 3) < 12:
        right_clean, right_w = [], 0

    margin = 1 if width >= 2 else 0
    left_max = max(1, width - right_w - 2 - margin if right_clean else width - margin)
    need_ellipsis = sum(wcswidth(s.text) for s in left_clean) > left_max
    rem = max(0, left_max - int(need_ellipsis))
    out: list[str] = []
    used = 0
    for s in left_clean:
        if rem <= 0:
            break
        w = wcswidth(s.text)
        chunk = s.text if w <= rem else s.text[: truncate_index(s.text, rem)]
        if chunk:
            out.append(_style_seg(Seg(chunk, s.fg, s.bold, s.dim), bg=bg))
            cw = w if w <= rem else wcswidth(chunk)
            used += cw
            rem -= cw
    if need_ellipsis:
        out.append(_style_seg(Seg("…", "gray"), bg=bg))
        used += 1

    if right_clean:
        gap = max(1, width - used - right_w - margin)
        out.append(_style_seg(Seg(" " * gap), bg=bg))
        out.extend(_style_seg(s, bg=bg) for s in right_clean)
        if margin:
            out.append(_style_seg(Seg(" " * margin), bg=bg))
    elif selected and (pad := max(0, width - used)):
        out.append(_style_seg(Seg(" " * pad), bg=bg))
    return "".join(out)


def render_top_border(
    *, inner_cols: int, label: str = "herdr", color: str = "cyan"
) -> str:
    title = truncate(f" {label} ", max(1, inner_cols - 2))
    avail = max(0, inner_cols - wcswidth(title))
    left_fill = avail // 2
    return (
        styled(f"╭{'─' * left_fill}", dim=True)
        + styled(title, fg=color, bold=True)
        + styled(f"{'─' * (avail - left_fill)}╮", dim=True)
    )
