from __future__ import annotations

import asyncio
import importlib
import importlib.util
import os
import sys
import unicodedata
from contextlib import nullcontext, suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, NamedTuple


def _register_herdr_package() -> None:
    if "herdr" in sys.modules:
        return
    herdr_dir = os.path.dirname(
        os.path.abspath(_register_herdr_package.__code__.co_filename)
    )
    spec = importlib.util.spec_from_file_location(
        "herdr",
        os.path.join(herdr_dir, "__init__.py"),
        submodule_search_locations=[herdr_dir],
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load herdr package from {herdr_dir}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["herdr"] = module
    spec.loader.exec_module(module)


_register_herdr_package()

from herdr.common import (
    ACTIVITY_SECTIONS,
    HUB_MIN_ROWS,
    HUB_VIEW_ACTIVITY,
    HUB_VIEW_SESSIONS,
    OSC_UNSEEN_STATES,
    RECOVERABLE_ERRORS,
    SessionKey,
    StatusEntry,
    StatusSnapshot,
    clamp_hub_rows,
    decode_hub_frame,
    encode_hub_action,
    hub_socket_address,
    kitty_remote_action,
    normalize_hub_view,
    parse_machine_add_spec,
    parse_session_spec,
    random_session_name,
    short_cwd,
    split_session_display,
    validate_session_name,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

_HUB_STREAM_LIMIT = 4 * 1024 * 1024
_RECONNECT_INITIAL_SECONDS = 0.02
_RECONNECT_MAX_SECONDS = 1.0
_INITIAL_REFRESH_WAIT_SECONDS = 0.12
_ANIM_INTERVAL_SECONDS = 0.1
_SPINNER_FRAMES: tuple[str, ...] = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")
_URGENT_ACTIONS = frozenset({"back", "quit_daemon"})
_HUB_HIDING_ACTIONS = frozenset(
    {"back", "quit_daemon", "open", "focus", "attach", "new_pane", "run_task"}
)
_NORMAL_MOVE_DELTAS: dict[str, int] = {"j": 1, "k": -1, "g": -10_000, "G": 10_000}
_KEY_MOVE_DELTAS: tuple[tuple[tuple[str, ...], int], ...] = (
    (("down", "j"), 1),
    (("up", "k"), -1),
    (("g",), -10_000),
    (("shift+g",), 10_000),
)

_OSC_STYLE: dict[str, tuple[str, str, bool]] = {
    "blocked": ("\uf071", "yellow", True),
    "error": ("\uea87", "red", True),
    "done": ("\uf00c", "green", True),
    "working": (_SPINNER_FRAMES[0], "cyan", False),
    "seen": ("\uea70", "gray", False),
    "idle": ("·", "gray", False),
}
_TASK_STYLE: dict[str, tuple[str, str, bool]] = {
    "failed": ("\uea87", "red", True),
    "running": (_SPINNER_FRAMES[0], "cyan", False),
    "finished": ("\uf00c", "green", False),
}
_MACHINE_COLOR: dict[str, tuple[str, bool]] = {
    "connected": ("green", False),
    "connecting": ("cyan", False),
    "needs_login": ("yellow", True),
    "unreachable": ("red", True),
}
_GROUP_COLORS: dict[str, str] = {
    "NEEDS ATTENTION": "yellow",
    "WORKING": "cyan",
    "DONE": "green",
}
_ICON_LOCAL, _ICON_REMOTE = "\U000f0322", "\U000f048b"
_ICON_ACTIVITY = "\uf0e7"
_ICON_TERM = "\ue795"
_ICON_AGENT = "\U000f06a9"
_ACTIVE_PANE_OSC_STATES = frozenset({"blocked", "error", "working", "done"})


def _spinner(frame: int) -> str:
    return _SPINNER_FRAMES[frame % len(_SPINNER_FRAMES)]


def _pulse_bright(frame: int) -> bool:
    return (frame % 10) < 7


def _osc_style(state: str, *, frame: int = 0) -> tuple[str, str, bool]:
    if state == "working":
        return (_spinner(frame), "cyan", False)
    if state == "blocked":
        return ("\uf071", "yellow", _pulse_bright(frame))
    return _OSC_STYLE.get(state, ("·", "gray", False))


def _task_style(state: str, *, frame: int = 0) -> tuple[str, str, bool]:
    if state == "running":
        return (_spinner(frame), "cyan", False)
    return _TASK_STYLE.get(state, ("\uf00c", "green", False))


_CMD_WRAPPERS = frozenset(
    {"env", "sudo", "doas", "time", "nice", "nohup", "exec", "command"}
)
_PROGRAM_ICONS: dict[str, tuple[str, str]] = {
    # Coding agents (matching coding/pi/pi-starship.toml Nerd Font v3.5+ glyphs)
    "claude": ("\uec82", "magenta"),
    "claude-code": ("\uec82", "magenta"),
    "codex": ("\uec81", "cyan"),
    "openai": ("\uec81", "cyan"),
    "openai-codex": ("\uec81", "cyan"),
    "pi": ("\U000f03ff", "magenta"),
    "omp": ("\U000f03ff", "magenta"),
    "opencode": ("\ueac4", "cyan"),
    "gemini": ("\U000f0ae2", "blue"),
    "cursor": ("\uec5c", "cyan"),
    "copilot": ("\uf4b8", "cyan"),
    "amp": ("\uf0e7", "yellow"),
    "goose": ("\U000f15c6", "magenta"),
    "aider": (_ICON_AGENT, "green"),
    # Shells (matching shells/starship/starship.toml)
    "bash": ("\uebca", "green"),
    "sh": ("\uebca", "green"),
    "dash": ("\uebca", "green"),
    "ash": ("\uebca", "green"),
    "zsh": ("\U000f0b21", "green"),
    "fish": ("\U000f023a", "cyan"),
    "nu": ("\uf27d", "green"),
    "nushell": ("\uf27d", "green"),
    "pwsh": ("\uebc7", "blue"),
    "powershell": ("\uebc7", "blue"),
    "tmux": ("\uebeb", "green"),
    "zellij": ("\uebeb", "green"),
    # Editors
    "nvim": ("\ue6ae", "green"),
    "vim": ("\ue62b", "green"),
    "vi": ("\ue62b", "green"),
    "view": ("\ue62b", "green"),
    "vimdiff": ("\ue62b", "green"),
    "hx": ("\uf044", "magenta"),
    "helix": ("\uf044", "magenta"),
    "emacs": ("\uf044", "magenta"),
    "nano": ("\uf044", "green"),
    "micro": ("\uf044", "green"),
    # Git / VCS
    "git": ("\ue702", "yellow"),
    "lazygit": ("\ue702", "yellow"),
    "gitui": ("\ue702", "yellow"),
    "delta": ("\ue702", "yellow"),
    "tuicr": ("\ue702", "yellow"),
    "tig": ("\ue702", "yellow"),
    "gh": ("\ue709", "cyan"),
    "jj": ("\ue702", "yellow"),
    # Languages, packages & build tools
    "python": ("\ue606", "yellow"),
    "pytest": ("\ue606", "yellow"),
    "ipython": ("\ue606", "yellow"),
    "uv": ("\ue606", "yellow"),
    "pip": ("\ue606", "yellow"),
    "ruff": ("\ue606", "yellow"),
    "mypy": ("\ue606", "yellow"),
    "ty": ("\ue606", "yellow"),
    "cargo": ("\ue7a8", "yellow"),
    "rustc": ("\ue7a8", "yellow"),
    "rustup": ("\ue7a8", "yellow"),
    "go": ("\ue627", "cyan"),
    "dlv": ("\ue627", "cyan"),
    "zig": ("\ue6a9", "yellow"),
    "gcc": ("\ue61d", "blue"),
    "g++": ("\ue61d", "blue"),
    "clang": ("\ue61d", "blue"),
    "clang++": ("\ue61d", "blue"),
    "cc": ("\ue61d", "blue"),
    "c++": ("\ue61d", "blue"),
    "cmake": ("\ue61d", "blue"),
    "make": ("\ue61d", "blue"),
    "ninja": ("\ue61d", "blue"),
    "gdb": ("\ue61d", "blue"),
    "lldb": ("\ue61d", "blue"),
    "ghc": ("\ue61f", "magenta"),
    "ghci": ("\ue61f", "magenta"),
    "cabal": ("\ue61f", "magenta"),
    "stack": ("\ue61f", "magenta"),
    "node": ("\ue718", "green"),
    "npm": ("\ue718", "green"),
    "npx": ("\ue718", "green"),
    "pnpm": ("\ue718", "green"),
    "yarn": ("\ue718", "green"),
    "bun": ("\ue718", "yellow"),
    "deno": ("\ue718", "cyan"),
    "tsc": ("\ue718", "blue"),
    "tsx": ("\ue718", "blue"),
    "vite": ("\ue718", "magenta"),
    "eslint": ("\ue718", "magenta"),
    "lua": ("\ue620", "blue"),
    "luajit": ("\ue620", "blue"),
    "ruby": ("\ue739", "red"),
    "bundle": ("\ue739", "red"),
    "rails": ("\ue739", "red"),
    "java": ("\ue738", "yellow"),
    "mvn": ("\ue738", "yellow"),
    "gradle": ("\ue738", "yellow"),
    "nix": ("\U000f1105", "blue"),
    "paru": ("\uf303", "cyan"),
    "pacman": ("\uf303", "cyan"),
    "yay": ("\uf303", "cyan"),
    "mise": ("\uf0ad", "yellow"),
    "just": ("\uf0ad", "yellow"),
    # Containers / remote
    "docker": ("\uf308", "blue"),
    "podman": ("\uf308", "blue"),
    "kubectl": ("\U000f10fe", "blue"),
    "k9s": ("\U000f10fe", "blue"),
    "helm": ("\U000f10fe", "blue"),
    "ssh": (_ICON_REMOTE, "cyan"),
    "mosh": (_ICON_REMOTE, "cyan"),
    "scp": (_ICON_REMOTE, "cyan"),
    "rsync": (_ICON_REMOTE, "cyan"),
    # Monitors / files / docs / search / db / web / media
    "htop": ("\uf080", "cyan"),
    "btop": ("\uf080", "cyan"),
    "top": ("\uf080", "cyan"),
    "nvtop": ("\uf080", "green"),
    "btm": ("\uf080", "cyan"),
    "yazi": ("\uf07b", "yellow"),
    "ranger": ("\uf07b", "yellow"),
    "lf": ("\uf07b", "yellow"),
    "man": ("\uf02d", "blue"),
    "less": ("\uf02d", "gray"),
    "bat": ("\uf02d", "yellow"),
    "rg": ("\uf002", "cyan"),
    "fzf": ("\uf002", "cyan"),
    "fd": ("\uf002", "cyan"),
    "psql": ("\uf1c0", "blue"),
    "sqlite3": ("\uf1c0", "blue"),
    "mysql": ("\uf1c0", "blue"),
    "redis-cli": ("\uf1c0", "red"),
    "mongosh": ("\uf1c0", "green"),
    "curl": ("\uf0ac", "cyan"),
    "http": ("\uf0ac", "cyan"),
    "wget": ("\uf0ac", "cyan"),
    "mpv": ("\uf04b", "magenta"),
}


def _extract_program_name(raw: str) -> str:
    saw_wrapper = False
    for tok in raw.strip().split():
        if "=" in tok and not tok.startswith("-"):
            continue
        if saw_wrapper and tok.startswith("-"):
            continue
        base = os.path.basename(tok).lower().lstrip("-")
        if base in _CMD_WRAPPERS:
            saw_wrapper = True
            continue
        if base in _PROGRAM_ICONS:
            return base
        trimmed = base.rstrip("0123456789.-")
        if trimmed in _PROGRAM_ICONS:
            return trimmed
        return base
    return ""


def _program_icon(
    app: str = "",
    title: str = "",
    *,
    fallback: tuple[str, str] = (_ICON_TERM, "green"),
) -> tuple[str, str]:
    for raw in (app, title):
        if raw and (name := _extract_program_name(raw)) in _PROGRAM_ICONS:
            return _PROGRAM_ICONS[name]
    return fallback


def _optional_import(name: str) -> Any:
    try:
        return importlib.import_module(name)
    except ImportError:
        return None


_fdt = _optional_import("kitty.fast_data_types")
_tui_handler = _optional_import("kittens.tui.handler")
_tui_loop = _optional_import("kittens.tui.loop")
_tui_ops = _optional_import("kittens.tui.operations")


def _fallback_styled(text: str, **_kwargs: Any) -> str:
    return text


_styled: Callable[..., str] = (
    _tui_ops.styled if _tui_ops is not None else _fallback_styled
)
_pending_update: Callable[[Any], Any] = (
    _tui_ops.pending_update if _tui_ops is not None else (lambda _write: nullcontext())
)
_BaseHandler: Any = _tui_handler.Handler if _tui_handler is not None else object


class _VisibleRow(NamedTuple):
    entry: StatusEntry
    has_children: bool = False
    parent_cwd: str = ""
    match_score: int = 2


def _is_task_entry(entry: StatusEntry) -> bool:
    return entry.section == "task" or (entry.section == "pane" and entry.kind == "task")


def _matches_any(key_event: Any, *specs: str) -> bool:
    return any(key_event.matches(s) for s in specs)


def _is_plain_text_key(key_event: Any) -> bool:
    return bool(key_event.text) and not (
        key_event.ctrl or key_event.alt or key_event.super
    )


def _char_width(ch: str) -> int:
    if not ch or unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _wcswidth(text: str) -> int:
    if _fdt is not None:
        return int(_fdt.wcswidth(text))
    return sum(_char_width(ch) for ch in text)


def _truncate_index(text: str, max_cols: int) -> int:
    if _fdt is not None:
        return int(_fdt.truncate_point_for_length(text, max_cols))
    width = 0
    for idx, ch in enumerate(text):
        cw = _char_width(ch)
        if width + cw > max_cols:
            return idx
        width += cw
    return len(text)


def _truncate(text: str, max_cols: int) -> str:
    if max_cols <= 0:
        return ""
    clean = text.replace("\r", " ").replace("\n", " ")
    if _wcswidth(clean) <= max_cols:
        return clean
    if max_cols == 1:
        return "…"
    return clean[: _truncate_index(clean, max_cols - 1)] + "…"


def _filter_score(query: str, *fields: str) -> int:
    tokens = query.strip().lower().split()
    if not tokens:
        return 2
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


def matches_filter(query: str, *fields: str) -> bool:
    return _filter_score(query, *fields) > 0


def _entry_filter_score(
    entry: StatusEntry, query: str, *, machine_name: str = ""
) -> int:
    return _filter_score(
        query,
        machine_name,
        entry.session,
        entry.title,
        entry.app,
        entry.msg,
        entry.tab_title,
        entry.cwd,
        entry.record_id,
        entry.hc_id,
        entry.state,
        entry.kind or "",
    )


def _build_visible_rows(
    snapshot: StatusSnapshot,
    filter_query: str = "",
    *,
    tab: str | None = None,
) -> list[_VisibleRow]:
    query = filter_query.strip()
    rows: list[_VisibleRow] = []
    entries = snapshot.entries

    if tab in (None, "activity"):
        for entry in entries:
            if entry.section in ACTIVITY_SECTIONS:
                score = _entry_filter_score(entry, query) if query else 2
                if score:
                    rows.append(_VisibleRow(entry=entry, match_score=score))
        if tab == "activity":
            return rows

    machines: list[StatusEntry] = []
    sessions_by_machine: dict[str, list[StatusEntry]] = {}
    for entry in entries:
        if entry.section == "machine":
            machines.append(entry)
        elif entry.section == "session":
            m_name = split_session_display(entry.session)[0] or "local"
            sessions_by_machine.setdefault(m_name, []).append(entry)

    seen_machines = {m.title for m in machines}
    for m_name in sessions_by_machine:
        if m_name not in seen_machines:
            machines.append(
                StatusEntry(
                    key=f"machine:{m_name}",
                    section="machine",
                    state="connected",
                    title=m_name,
                )
            )

    def _append_session(
        target: list[_VisibleRow],
        s_entry: StatusEntry,
        pane_pairs: list[tuple[StatusEntry, int]],
        *,
        score: int,
    ) -> None:
        target.append(_VisibleRow(entry=s_entry, match_score=score))
        for p_entry, p_score in pane_pairs:
            target.append(
                _VisibleRow(
                    entry=p_entry,
                    parent_cwd=s_entry.cwd,
                    match_score=p_score,
                )
            )

    for m_entry in machines:
        m_sessions = sessions_by_machine.get(m_entry.title) or []
        if not query:
            rows.append(
                _VisibleRow(entry=m_entry, has_children=bool(m_sessions), match_score=2)
            )
            for s_entry in m_sessions:
                panes = snapshot.session_panes.get(s_entry.session) or []
                _append_session(rows, s_entry, [(p, 2) for p in panes], score=2)
            continue

        m_score = _entry_filter_score(m_entry, query, machine_name=m_entry.title)
        child_rows: list[_VisibleRow] = []
        for s_entry in m_sessions:
            panes = snapshot.session_panes.get(s_entry.session) or []
            s_score = _entry_filter_score(s_entry, query, machine_name=m_entry.title)
            matched_panes = [
                (p, p_score)
                for p in panes
                if (
                    p_score := _entry_filter_score(p, query, machine_name=m_entry.title)
                )
            ]
            if matched_panes:
                _append_session(child_rows, s_entry, matched_panes, score=s_score)
            elif s_score:
                _append_session(
                    child_rows, s_entry, [(p, 0) for p in panes], score=s_score
                )

        if child_rows:
            rows.append(
                _VisibleRow(
                    entry=m_entry,
                    has_children=bool(m_sessions),
                    match_score=m_score,
                )
            )
            rows.extend(child_rows)
        elif m_score:
            rows.append(
                _VisibleRow(
                    entry=m_entry,
                    has_children=bool(m_sessions),
                    match_score=m_score,
                )
            )
            for s_entry in m_sessions:
                panes = snapshot.session_panes.get(s_entry.session) or []
                _append_session(rows, s_entry, [(p, 0) for p in panes], score=0)

    return rows


def _dispatch_hub_action(payload: dict[str, Any]) -> str | None:
    listen_on = os.environ.get("KITTY_LISTEN_ON", "")
    if not listen_on:
        return "KITTY_LISTEN_ON is not set (enable listen_on in kitty.conf)"
    try:
        resp = kitty_remote_action(
            listen_on,
            f"kitten launch_wrapper.py hub-action {encode_hub_action(payload)}",
            no_response=False,
            timeout=20.0,
        )
    except ImportError as exc:
        return f"kitty.remote_control unavailable: {exc}"
    except (*RECOVERABLE_ERRORS, EOFError) as exc:
        return str(exc)
    if isinstance(resp, dict) and not resp.get("ok", True):
        return str(resp.get("error") or "hub action failed")
    return None


def _action_for_entry(entry: StatusEntry) -> dict[str, Any] | None:
    if entry.window_id is not None:
        return {"action": "focus", "window_id": entry.window_id}
    if entry.section in ("task", "osc", "pane") and entry.hc_id:
        is_task = _is_task_entry(entry)
        return {
            "action": "attach",
            "hc_id": entry.hc_id,
            "session": entry.session,
            "is_task": is_task,
            "cwd": entry.cwd,
            "title": entry.title[:40] if is_task else "",
        }
    return {"action": "open", "session": entry.session} if entry.session else None


def _session_pill(session: str, *, is_open: bool) -> tuple[str, str, bool] | None:
    if not session:
        return None
    icon = _ICON_REMOTE if ":" in session else _ICON_LOCAL
    return (f"  {icon} {session}", "cyan" if is_open else "gray", False)


def _render_segments(
    segments: list[tuple[str, str, bool]], cols: int, *, selected: bool
) -> str:
    width = max(1, cols)
    cleaned = [
        (t.replace("\r", " ").replace("\n", " "), fg, b) for t, fg, b in segments
    ]
    plain = "".join(t for t, _, _ in cleaned)
    if selected:
        clipped = _truncate(plain, width)
        padded = clipped + " " * max(0, width - _wcswidth(clipped))
        return _styled(padded, reverse=True, bold=True)
    need_ellipsis = _wcswidth(plain) > width
    rem = max(0, width - int(need_ellipsis))
    out: list[str] = []
    for text, fg, bold in cleaned:
        if rem <= 0:
            break
        w = _wcswidth(text)
        chunk = text if w <= rem else text[: _truncate_index(text, rem)]
        rem = rem - w if w <= rem else 0
        if chunk:
            out.append(
                _styled(chunk, fg=fg or None, bold=bold) if (fg or bold) else chunk
            )
    if need_ellipsis:
        out.append("…")
    return "".join(out)


def _progress_segments(
    progress: int, color: str, *, frame: int = 0, animate: bool = False
) -> list[tuple[str, str, bool]]:
    pct = max(0, min(100, progress))
    slots = 5
    scaled = (pct / 100.0) * slots
    full = int(scaled)
    has_half = full < slots and (scaled - full) >= 0.25
    on = "━" * full + ("╺" if has_half else "")
    off = "─" * max(0, slots - full - int(has_half))
    out: list[tuple[str, str, bool]] = [("  ", "", False)]
    if on:
        if animate and 0 < pct < 100:
            hi = (frame // 2) % len(on)
            if hi > 0:
                out.append((on[:hi], color, False))
            out.append((on[hi], color, True))
            if hi + 1 < len(on):
                out.append((on[hi + 1 :], color, False))
        else:
            out.append((on, color, False))
    if off:
        out.append((off, "gray", False))
    out.append((f" {pct}%", color, False))
    return out


def _render_entry_row(
    row: _VisibleRow, cols: int, *, selected: bool, frame: int = 0
) -> str:
    entry = row.entry

    if entry.section == "machine":
        color, bold = _MACHINE_COLOR.get(entry.state, ("gray", False))
        icon = _ICON_LOCAL if entry.title == "local" else _ICON_REMOTE
        segs: list[tuple[str, str, bool]] = [
            (" ", "", False),
            (f"{icon} {entry.title}", color, bold),
        ]
        if entry.state == "connecting":
            msg = entry.msg or "connecting"
            segs.append((f"  {_spinner(frame)} {msg}", "cyan", False))
        else:
            msg = entry.msg or (
                "no sessions"
                if entry.state == "connected" and not row.has_children
                else ""
            )
            if msg:
                segs.append(("  " + msg, "gray", False))
        return _render_segments(segs, cols, selected=selected)

    if entry.section == "session":
        is_open = entry.state == "open"
        _, sname = split_session_display(entry.session)
        segs = [("   ", "", False), (sname, "" if is_open else "gray", is_open)]
        if entry.status_counts:
            segs.append(("  ", "", False))
            for i, (st, cnt) in enumerate(entry.status_counts):
                s_sym, s_fg, s_bold = _osc_style(st, frame=frame)
                segs.append((f"{' ' if i else ''}{s_sym}×{cnt}", s_fg, s_bold))
        if entry.title:
            segs.append(("  " + entry.title, "gray", False))
        if short_dir := short_cwd(entry.cwd):
            segs.append(("  " + short_dir, "gray", False))
        return _render_segments(segs, cols, selected=selected)

    if entry.section == "pane":
        prefix_segs: list[tuple[str, str, bool]] = [("     ", "", False)]
        if entry.kind == "task":
            sym, color, bold = _task_style(entry.state, frame=frame)
            prog_icon, prog_color = _program_icon(
                title=entry.title, fallback=("$", "gray")
            )
            prefix_segs.append((f"{sym} ", color, bold))
            prefix_segs.append(
                (f"{prog_icon} ", prog_color if entry.is_open else "gray", False)
            )
        else:
            prog_icon, prog_color = _program_icon(entry.app, entry.title)
            if entry.state in _ACTIVE_PANE_OSC_STATES:
                sym, s_color, s_bold = _osc_style(entry.state, frame=frame)
                prefix_segs.append((f"{sym} ", s_color, s_bold))
            prefix_segs.append(
                (f"{prog_icon} ", prog_color if entry.is_open else "gray", False)
            )
        tail_segs: list[tuple[str, str, bool]] = []
        if entry.kind == "task" and entry.state == "failed":
            tail_segs.append((f"  failed({entry.exit_code})", "red", True))
        if (
            entry.tab_title
            and entry.tab_title != entry.title
            and entry.tab_title not in entry.title
        ):
            tail_segs.append((f"  [{entry.tab_title}]", "gray", False))
        short_dir = short_cwd(entry.cwd)
        parent_short = short_cwd(row.parent_cwd)
        if (
            short_dir
            and short_dir != parent_short
            and short_dir not in entry.title
            and entry.cwd not in entry.title
        ):
            tail_segs.append(("  " + short_dir, "gray", False))
        title = entry.title or entry.hc_id
        fixed_w = sum(_wcswidth(t) for t, _, _ in (*prefix_segs, *tail_segs))
        budget = cols - fixed_w
        if title and budget >= 12 and _wcswidth(title) > budget:
            title = _truncate(title, budget)
        segs = [
            *prefix_segs,
            (title, "" if (entry.is_open or entry.kind == "task") else "gray", False),
            *tail_segs,
        ]
        return _render_segments(segs, cols, selected=selected)

    if entry.section == "osc":
        sym, color, bold = (
            _OSC_STYLE["seen"] if entry.seen else _osc_style(entry.state, frame=frame)
        )
        indent = (
            "  " * (entry.record_id.count("/") + 1) + "└ " if entry.record_id else ""
        )
        prefix_segs = [
            ("  " + indent, "gray", False),
            (f"{sym} ", color, bold),
        ]
        primary = entry.record_id.rsplit("/", 1)[-1] if entry.record_id else entry.app
        title = entry.title or (entry.tab_title if not entry.app else "")
        text_fg = "gray" if entry.seen else ""
        if not entry.record_id:
            prog_icon, prog_color = _program_icon(entry.app, title)
            prefix_segs.append(
                (f"{prog_icon} ", "gray" if entry.seen else prog_color, False)
            )
        if primary:
            prefix_segs.append(
                (primary, text_fg, not entry.seen and not entry.record_id)
            )
        badge_segs: list[tuple[str, str, bool]] = []
        if not entry.seen:
            if entry.state == "blocked" and entry.kind:
                badge_segs.append((f"  ({entry.kind})", "yellow", True))
            elif entry.state in ("working", "blocked") and entry.progress is not None:
                badge_segs.extend(
                    _progress_segments(
                        entry.progress,
                        color,
                        frame=frame,
                        animate=(entry.state == "working"),
                    )
                )
        tail_segs = []
        if not entry.record_id:
            if pill := _session_pill(entry.session, is_open=entry.is_open):
                tail_segs.append(pill)
            if short_dir := short_cwd(entry.cwd):
                tail_segs.append(("  " + short_dir, "gray", False))

        msg = entry.msg
        title_sep = "  " if (primary and title) else ""
        msg_sep = "  — " if msg else ""
        fixed_w = sum(
            _wcswidth(t) for t, _, _ in (*prefix_segs, *badge_segs, *tail_segs)
        )
        budget = cols - fixed_w - _wcswidth(title_sep) - _wcswidth(msg_sep)
        if (title or msg) and budget >= 12:
            tw, mw = _wcswidth(title), _wcswidth(msg)
            if tw + mw > budget:
                if title and msg:
                    t_cap = min(tw, max(8, budget - min(mw, budget // 2)))
                    m_cap = max(4, budget - t_cap)
                    title = _truncate(title, t_cap)
                    msg = _truncate(msg, m_cap)
                elif title:
                    title = _truncate(title, budget)
                else:
                    msg = _truncate(msg, budget)

        segs = [*prefix_segs]
        if title:
            segs.append((title_sep + title, text_fg, False))
        segs.extend(badge_segs)
        if msg:
            segs.append((msg_sep + msg, text_fg, False))
        segs.extend(tail_segs)
        return _render_segments(segs, cols, selected=selected)

    sym, color, bold = _task_style(entry.state, frame=frame)
    prog_icon, prog_color = _program_icon(title=entry.title, fallback=("$", "gray"))
    prefix_segs = [
        ("  ", "", False),
        (f"{sym} ", color, bold),
        (f"{prog_icon} ", prog_color, False),
    ]
    tail_segs = []
    if entry.state == "failed":
        tail_segs.append((f"  failed({entry.exit_code})", "red", True))
    if pill := _session_pill(entry.session, is_open=entry.is_open):
        tail_segs.append(pill)
    if short_dir := short_cwd(entry.cwd):
        tail_segs.append(("  " + short_dir, "gray", False))
    title = entry.title or entry.hc_id
    fixed_w = sum(_wcswidth(t) for t, _, _ in (*prefix_segs, *tail_segs))
    budget = cols - fixed_w
    if title and budget >= 12 and _wcswidth(title) > budget:
        title = _truncate(title, budget)
    segs = [*prefix_segs, (title, "", False), *tail_segs]
    return _render_segments(segs, cols, selected=selected)


_ACTIVITY_HELP_ROWS: tuple[tuple[str, str], ...] = (
    ("NAVIGATION", ""),
    ("j / k  ↑ / ↓", "Move cursor"),
    ("g / G", "Jump to top / bottom"),
    ("/", "Live filter agents & tasks"),
    ("ACTIONS", ""),
    ("Enter / o", "Focus pane or attach terminal"),
    ("!", "Run tracked task in current machine / session / CWD"),
    ("m", "Mark done / error agent alert seen in-place"),
    ("c", "Interrupt live task or agent (Esc / ^C)"),
    ("x / d", "Kill terminal or remove task"),
    ("R", "Refresh snapshot"),
    ("q / Esc / ^D", "Clear filter / hide Activity"),
    ("Q", "Quit Kitty"),
    ("? / F1", "Toggle this help"),
)

_SESSIONS_HELP_ROWS: tuple[tuple[str, str], ...] = (
    ("NAVIGATION", ""),
    ("j / k  ↑ / ↓", "Move cursor"),
    ("g / G", "Jump to top / bottom"),
    ("/", "Live filter machines, sessions & panes"),
    ("CREATE (CONTEXT-AWARE)", ""),
    ("a", "Quick add (session / tab / auto split)"),
    ("n", "New menu (split · tab · session · machine · task)"),
    ("!", "Run tracked task in current machine / session / CWD"),
    ("ACTIONS", ""),
    ("Enter / o", "Open session, focus pane, or connect/new on machine"),
    ("D", "Detach open session (save layout, keep hc alive)"),
    ("r", "Rename session or open pane tab"),
    ("m", "Mark done / error agent alert seen in-place"),
    ("c", "Interrupt live terminal, task, or agent (Esc / ^C)"),
    ("x / d", "Kill terminal / task or remove session / machine"),
    ("R", "Refresh snapshot"),
    ("q / Esc / ^D", "Clear filter / hide Sessions"),
    ("Q", "Quit Kitty"),
    ("? / F1", "Toggle this help"),
)


def _render_top_border(
    *, inner_cols: int, label: str = "herdr", color: str = "cyan"
) -> str:
    title = _truncate(f" {label} ", max(1, inner_cols - 2))
    avail = max(0, inner_cols - _wcswidth(title))
    left_fill = avail // 2
    right_fill = avail - left_fill
    return (
        _styled(f"╭{'─' * left_fill}", dim=True)
        + _styled(title, fg=color, bold=True)
        + _styled(f"{'─' * right_fill}╮", dim=True)
    )


def _render_view_top_border(
    *,
    inner_cols: int,
    view: str,
    activity_count: int,
    has_urgent: bool,
    frame: int = 0,
) -> str:
    if view == HUB_VIEW_SESSIONS:
        return _render_top_border(
            inner_cols=inner_cols, label=f"{_ICON_TERM} sessions", color="cyan"
        )
    text_part = f"activity · {activity_count}" if activity_count else "activity"
    if not has_urgent:
        return _render_top_border(
            inner_cols=inner_cols, label=f"{_ICON_ACTIVITY} {text_part}", color="cyan"
        )
    plain = f" {_ICON_ACTIVITY} {text_part} "
    if _wcswidth(plain) > max(1, inner_cols - 2):
        return _render_top_border(
            inner_cols=inner_cols, label=f"{_ICON_ACTIVITY} {text_part}", color="yellow"
        )
    avail = max(0, inner_cols - _wcswidth(plain))
    left_fill = avail // 2
    right_fill = avail - left_fill
    bright = _pulse_bright(frame)
    return (
        _styled(f"╭{'─' * left_fill}", dim=True)
        + _styled(f" {_ICON_ACTIVITY}", fg="yellow", bold=bright, dim=not bright)
        + _styled(f" {text_part} ", fg="yellow", bold=True)
        + _styled(f"{'─' * right_fill}╮", dim=True)
    )


@dataclass
class _Prompt:
    kind: str  # "new_session" | "new_machine" | "run_task" | "rename_session" | "rename_tab"
    label: str
    hint: str
    text: str = ""
    prefix: str = ""
    sep: str = ": "
    error: str = ""
    ctx: Any = None


class _StatusHandler(_BaseHandler):
    def __init__(
        self,
        *,
        socket_addr: str | None = None,
        dispatcher: Callable[[dict[str, Any]], str | None] | None = None,
        window_id: int | None = None,
        view: str = HUB_VIEW_ACTIVITY,
    ) -> None:
        self._socket_addr = socket_addr
        self._dispatcher = dispatcher or _dispatch_hub_action
        if window_id is not None:
            self._window_id: int | None = window_id
        else:
            raw_wid = os.environ.get("KITTY_WINDOW_ID", "")
            self._window_id = int(raw_wid) if raw_wid.isdigit() else None
        self.snapshot = StatusSnapshot(entries=[], session_panes={})
        self.view = normalize_hub_view(view)
        self.visible_rows: list[_VisibleRow] = []
        self.selected_idx = 0
        self.scroll_offset = 0
        self.status_note = ""
        # "normal" | "filter" | "new_menu" | "prompt" | "confirm_rm" | "help"
        self.mode = "normal"
        self.filter_text = ""
        self._prompt: _Prompt | None = None
        self.pending_rm: StatusEntry | None = None
        self._closing = False
        self._has_snapshot = False
        self._hiding = False
        self._action_in_flight = False
        self._requested_rows: int | None = None
        self._anim_frame = 0
        self._reader_task: asyncio.Task[None] | None = None
        self._refresh_task: asyncio.Task[None] | None = None
        self._resize_task: asyncio.Task[None] | None = None
        self._anim_task: asyncio.Task[None] | None = None

        normal_bindings: tuple[tuple[str, tuple[str, ...], Callable[[], None]], ...] = (
            ("?", ("f1", "?"), self._toggle_help),
            ("/", ("/",), self._start_filter),
            ("!", ("!",), self._start_run_task),
            ("", ("esc",), self._on_escape_normal),
            ("q", ("ctrl+c", "q"), lambda: self._run_action({"action": "back"})),
            ("Q", ("shift+q",), lambda: self._run_action({"action": "quit_daemon"})),
            ("o", ("enter", "kp_enter", "o"), self._open_selected),
            ("a", ("a",), self._quick_add_selected),
            ("n", ("n",), self._start_new_menu),
            ("r", ("r",), self._start_rename),
            ("D", ("shift+d",), self._detach_selected),
            ("m", ("m",), self._mark_seen_selected),
            ("c", ("c",), self._interrupt_selected),
            ("R", ("shift+r",), self._refresh_now),
            ("xd", ("x", "d"), self._remove_selected),
        )
        self._normal_char_actions: dict[str, Callable[[], None]] = {
            ch: fn for chars, _, fn in normal_bindings for ch in chars
        }
        self._normal_key_actions: tuple[
            tuple[tuple[str, ...], Callable[[], None]], ...
        ] = tuple((specs, fn) for _, specs, fn in normal_bindings)

    def _note(self, msg: str) -> None:
        self.status_note = msg
        self._draw()

    def _resolve_socket_addr(self) -> str:
        if self._socket_addr is not None:
            return self._socket_addr
        raw_pid = os.environ.get("KITTY_PID", "")
        if not raw_pid.isdigit():
            raise RuntimeError("KITTY_PID is not set")
        return hub_socket_address(int(raw_pid))

    def initialize(self) -> None:
        self.cmd.set_cursor_visible(False)
        self.cmd.set_line_wrapping(False)
        self._reader_task = self.asyncio_loop.create_task(self._socket_reader_loop())
        self._draw()

    def finalize(self) -> None:
        self._closing = True
        for attr in ("_refresh_task", "_reader_task", "_resize_task", "_anim_task"):
            task = getattr(self, attr)
            if task is not None:
                task.cancel()
                setattr(self, attr, None)
        self.cmd.set_cursor_visible(True)
        self.cmd.set_line_wrapping(True)

    @staticmethod
    def _row_animates(row: _VisibleRow) -> bool:
        e = row.entry
        if e.section == "machine":
            return e.state == "connecting"
        if e.section == "session":
            return any(st in ("working", "blocked") for st, _ in e.status_counts)
        if e.section == "pane":
            return (e.kind == "task" and e.state == "running") or e.state in (
                "working",
                "blocked",
            )
        if e.section == "osc":
            return (not e.seen) and e.state in ("working", "blocked")
        return e.state == "running"

    def _needs_animation(self) -> bool:
        if self._closing or self._hiding or self.mode == "help":
            return False
        if not self._has_snapshot:
            return True
        if self._action_in_flight and self.status_note:
            return True
        if self.view == HUB_VIEW_ACTIVITY and self._activity_counts()[1]:
            return True
        return any(self._row_animates(r) for r in self.visible_rows)

    def _stop_anim_timer(self) -> None:
        if self._anim_task is not None:
            self._anim_task.cancel()
            self._anim_task = None

    def _sync_anim_timer(self) -> None:
        if not self._needs_animation():
            self._stop_anim_timer()
            return
        if self._anim_task is not None and not self._anim_task.done():
            return
        try:
            loop = self.asyncio_loop
        except (AttributeError, RuntimeError):
            return

        async def _tick() -> None:
            try:
                while self._needs_animation():
                    await asyncio.sleep(_ANIM_INTERVAL_SECONDS)
                    if not self._needs_animation():
                        break
                    self._anim_frame = (self._anim_frame + 1) % 1000
                    self._draw()
            except asyncio.CancelledError:
                return
            finally:
                if self._anim_task is asyncio.current_task():
                    self._anim_task = None

        self._anim_task = loop.create_task(_tick())

    def _on_hidden(self) -> None:
        self._hiding = True
        self._stop_anim_timer()
        if self._resize_task is not None:
            self._resize_task.cancel()
            self._resize_task = None

    def _schedule_initial_refresh(self) -> None:
        if self._has_snapshot or self._closing:
            return
        if self._refresh_task is not None and not self._refresh_task.done():
            return

        async def _kick() -> None:
            await asyncio.sleep(_INITIAL_REFRESH_WAIT_SECONDS)
            if self._has_snapshot or self._closing:
                return
            try:
                err = await self.asyncio_loop.run_in_executor(
                    None, self._dispatcher, {"action": "refresh"}
                )
            except RECOVERABLE_ERRORS as exc:
                err = str(exc)
            if err and not self._has_snapshot and not self._closing:
                self._note(err)

        self._refresh_task = self.asyncio_loop.create_task(_kick())

    async def _socket_reader_loop(self) -> None:
        try:
            addr = self._resolve_socket_addr()
        except RuntimeError as exc:
            self._note(str(exc))
            return

        backoff = _RECONNECT_INITIAL_SECONDS
        while not self._closing:
            writer: asyncio.StreamWriter | None = None
            try:
                reader, writer = await asyncio.open_unix_connection(
                    addr, limit=_HUB_STREAM_LIMIT
                )
                backoff = _RECONNECT_INITIAL_SECONDS
                self._schedule_initial_refresh()
                while not self._closing:
                    raw_line = await reader.readline()
                    if not raw_line:
                        break
                    try:
                        snap, shown, view, hidden = decode_hub_frame(raw_line)
                    except (TypeError, ValueError, KeyError):
                        continue
                    if hidden:
                        self._on_hidden()
                    elif snap is not None:
                        self._apply_snapshot(snap, shown=shown, view=view)
            except asyncio.CancelledError:
                return
            except OSError:
                await asyncio.sleep(backoff)
                backoff = min(_RECONNECT_MAX_SECONDS, backoff * 2.0)
            finally:
                if writer is not None:
                    writer.close()
                    with suppress(OSError):
                        await writer.wait_closed()

    def _activity_counts(self) -> tuple[int, bool]:
        total = 0
        has_urgent = False
        for e in self.snapshot.entries:
            if e.section in ACTIVITY_SECTIONS:
                total += 1
                if e.group == "NEEDS ATTENTION" and not e.seen:
                    has_urgent = True
        return total, has_urgent

    def _current_row(self) -> _VisibleRow | None:
        rows = self.visible_rows
        return rows[max(0, min(self.selected_idx, len(rows) - 1))] if rows else None

    def _current_entry(self) -> StatusEntry | None:
        row = self._current_row()
        return row.entry if row is not None else None

    def _select_key(self, target_key: str) -> bool:
        for idx, r in enumerate(self.visible_rows):
            if r.entry.key == target_key:
                self.selected_idx = idx
                return True
        return False

    def _rebuild_visible(
        self, *, preserve_key: str | None = None, snap_filter: bool = False
    ) -> None:
        target_key = preserve_key
        if target_key is None:
            prev = self._current_entry()
            target_key = prev.key if prev is not None else None
        self.visible_rows = _build_visible_rows(
            self.snapshot,
            self.filter_text,
            tab=self.view,
        )
        rows = self.visible_rows
        found = target_key is not None and self._select_key(target_key)
        if self.filter_text.strip() and rows:
            best_score = max(r.match_score for r in rows)
            if not found or (
                snap_filter and rows[self.selected_idx].match_score < best_score
            ):
                self.selected_idx = next(
                    (idx for idx, r in enumerate(rows) if r.match_score == best_score),
                    0,
                )
                self.scroll_offset = 0
        elif not found:
            self.selected_idx = (
                max(0, min(self.selected_idx, len(rows) - 1)) if rows else 0
            )

    def _reset_transient_state(self, *, clear_filter: bool = True) -> None:
        self.mode = "normal"
        if clear_filter:
            self.filter_text = ""
        self._prompt = None
        self.pending_rm = None

    def _with_hub_window_id(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self._window_id is None or "hub_window_id" in payload:
            return payload
        return {**payload, "hub_window_id": self._window_id}

    def _sync_hub_height(self, desired_rows: int) -> None:
        clamped = clamp_hub_rows(desired_rows)
        if (
            self._closing
            or self._hiding
            or not self._has_snapshot
            or self._requested_rows == clamped
        ):
            return
        if self._requested_rows is None and clamped == int(self.screen_size.rows):
            self._requested_rows = clamped
            return
        self._requested_rows = clamped
        if self._resize_task is not None and not self._resize_task.done():
            self._resize_task.cancel()
        try:
            loop = self.asyncio_loop
        except (AttributeError, RuntimeError):
            return

        payload = self._with_hub_window_id({"action": "resize_hub", "rows": clamped})

        async def _send() -> None:
            with suppress(asyncio.CancelledError, *RECOVERABLE_ERRORS):
                await loop.run_in_executor(None, self._dispatcher, payload)

        self._resize_task = loop.create_task(_send())

    def _apply_snapshot(
        self,
        snap: StatusSnapshot,
        *,
        shown: bool = False,
        view: str | None = None,
    ) -> None:
        if self._closing:
            return
        self._has_snapshot = True
        if self._refresh_task is not None:
            self._refresh_task.cancel()
            self._refresh_task = None
        self.snapshot = snap
        view_changed = False
        if view is not None:
            target_view = normalize_hub_view(view)
            view_changed = target_view != self.view
            self.view = target_view
        if shown or view_changed:
            self._hiding = False
            self._anim_frame = 0
            self._reset_transient_state(clear_filter=True)
            self._requested_rows = None
            self.status_note = ""
            self.selected_idx = 0
            self.scroll_offset = 0
        self._rebuild_visible()
        self._draw()

    def _finish_action(
        self, err: str | None, *, ok_note: str, track_busy: bool = True
    ) -> None:
        if track_busy:
            self._action_in_flight = False
        if err:
            self._hiding = False
        if self._closing:
            return
        if err or ok_note or track_busy:
            self._note(err or ok_note)

    def _run_action(
        self,
        payload: dict[str, Any],
        *,
        ok_note: str = "",
        busy_note: str = "",
    ) -> None:
        action = payload.get("action")
        is_urgent = action in _URGENT_ACTIONS
        if not is_urgent:
            if self._action_in_flight:
                return
            self._action_in_flight = True
        if action in _HUB_HIDING_ACTIONS:
            self._on_hidden()
        if action == "back":
            self._reset_transient_state(clear_filter=True)
        if busy_note:
            self._note(busy_note)
        dispatch_payload = (
            self._with_hub_window_id(payload) if action == "back" else payload
        )

        async def _runner() -> None:
            try:
                err = await self.asyncio_loop.run_in_executor(
                    None, self._dispatcher, dispatch_payload
                )
            except RECOVERABLE_ERRORS as exc:
                err = str(exc)
            self._finish_action(err, ok_note=ok_note, track_busy=not is_urgent)

        self.asyncio_loop.create_task(_runner())

    def _move(self, delta: int) -> None:
        if rows := self.visible_rows:
            self.selected_idx = max(0, min(len(rows) - 1, self.selected_idx + delta))
            self._note("")

    def on_resize(self, new_size: Any) -> None:
        super().on_resize(new_size)
        self._draw()

    def on_interrupt(self) -> None:
        if self.mode != "normal":
            self._cancel_mode()
        else:
            self._on_escape_normal()

    def on_eot(self) -> None:
        self._run_action({"action": "back"})

    def _cancel_mode(self) -> None:
        was_filter = self.mode == "filter"
        self._reset_transient_state(clear_filter=was_filter)
        if was_filter:
            self._rebuild_visible()
        self._draw()

    def _start_filter(self) -> None:
        self.mode = "filter"
        self._note("")

    def _create_menu_items(self, entry: StatusEntry | None) -> list[tuple[str, str]]:
        tail = [("!", "task"), ("s", "session"), ("m", "machine")]
        if entry is None:
            return [("s", "session"), ("m", "machine")]
        if entry.section == "machine":
            return (
                [("s", "session"), ("m", "machine"), ("!", "task")]
                if entry.state == "connected"
                else [("m", "machine")]
            )
        if entry.section == "pane":
            return [
                ("p", "split"),
                ("v", "vsplit"),
                ("h", "hsplit"),
                ("t", "tab"),
                *tail,
            ]
        if entry.session:
            return [
                ("t", "tab"),
                ("p", "split"),
                ("v", "vsplit"),
                ("h", "hsplit"),
                *tail,
            ]
        return [("s", "session"), ("m", "machine"), ("!", "task")]

    def _start_new_menu(self) -> None:
        if self.view != HUB_VIEW_SESSIONS:
            return
        self.mode = "new_menu"
        self._note("")

    def _quick_add_selected(self) -> None:
        if self.view != HUB_VIEW_SESSIONS:
            return
        entry = self._current_entry()
        self._execute_create_kind(self._create_menu_items(entry)[0][0], entry)

    def _handle_new_menu_key(self, key: str) -> None:
        entry = self._current_entry()
        items = self._create_menu_items(entry)
        chosen = items[0][0] if key == "enter" else key
        if any(k == chosen for k, _ in items):
            self._execute_create_kind(chosen, entry)

    def _execute_create_kind(self, kind: str, entry: StatusEntry | None) -> None:
        self.mode = "normal"
        if kind == "m":
            self._start_new_machine()
            return
        if kind == "s":
            self._start_new_session_for_entry(entry)
            return
        if kind == "!":
            self._start_run_task(entry)
            return
        loc = {"t": "tab", "p": "split", "v": "vsplit", "h": "hsplit"}.get(kind)
        if loc is not None and entry is not None and entry.session:
            self._run_action(
                {
                    "action": "new_pane",
                    "session": entry.session,
                    "location": loc,
                    "window_id": entry.window_id,
                    "cwd": entry.cwd,
                },
                busy_note=f"opening {loc} in {entry.session}…",
            )
            return
        self._draw()

    def _open_prompt(self, prompt: _Prompt) -> None:
        self._prompt = prompt
        self.mode = "prompt"
        self._draw()

    def _start_new_session(self, machine: str | None) -> None:
        self._open_prompt(
            _Prompt(
                kind="new_session",
                label=f"New ({machine or 'local'})",
                hint="Enter create · Esc cancel",
                text=random_session_name(),
                prefix=f"{machine}:" if machine else "",
                ctx=machine,
            )
        )

    def _start_new_session_for_entry(self, entry: StatusEntry | None) -> None:
        if entry is not None and entry.section == "machine":
            if entry.state != "connected":
                self._note(f"{entry.title}: {entry.state}")
                return
            self._start_new_session(None if entry.title == "local" else entry.title)
            return
        machine = (
            split_session_display(entry.session)[0]
            if entry is not None and entry.session
            else None
        )
        self._start_new_session(machine)

    def _start_new_machine(self) -> None:
        self._open_prompt(
            _Prompt(
                kind="new_machine",
                label="Add machine",
                hint="user@host or --name <n> --via <cmd> · Esc",
            )
        )

    def _start_run_task(self, entry: StatusEntry | None = None) -> None:
        cur = entry if entry is not None else self._current_entry()
        target: dict[str, Any] = {
            "session": "",
            "machine": None,
            "window_id": None,
            "cwd": "",
        }
        if cur is not None and cur.section == "machine":
            if cur.state != "connected":
                self._note(f"{cur.title}: {cur.state}")
                return
            target["machine"] = None if cur.title == "local" else cur.title
        elif cur is not None and cur.session:
            target.update(
                machine=split_session_display(cur.session)[0],
                session=cur.session,
                window_id=cur.window_id,
                cwd=cur.cwd,
            )
        where = target["session"] or target["machine"] or "local"
        cwd_s = short_cwd(str(target["cwd"] or ""))
        self._open_prompt(
            _Prompt(
                kind="run_task",
                label=f"Run ({where}{(' ' + cwd_s) if cwd_s else ''}) $",
                hint="Enter run · Esc cancel",
                sep=" ",
                ctx=target,
            )
        )

    def _start_rename(self) -> None:
        if self.view != HUB_VIEW_SESSIONS:
            return
        entry = self._current_entry()
        if entry is None:
            return
        if entry.section == "pane" and entry.window_id is not None:
            self._open_prompt(
                _Prompt(
                    kind="rename_tab",
                    label="Rename tab",
                    hint="Enter save · Esc cancel",
                    text=entry.tab_title,
                    ctx=entry.window_id,
                )
            )
            return
        if not entry.session:
            return
        with suppress(ValueError):
            key = parse_session_spec(entry.session)
            self._open_prompt(
                _Prompt(
                    kind="rename_session",
                    label="Rename session",
                    hint="Enter save · Esc cancel",
                    text=key.name,
                    prefix=f"{key.machine}:" if key.machine else "",
                    ctx=key,
                )
            )

    def _fail_prompt(self, msg: str) -> None:
        if self._prompt is not None:
            self._prompt.error = msg
        self._draw()

    def _submit_input(self) -> None:
        pr = self._prompt
        if pr is None:
            self._cancel_mode()
            return
        if pr.kind == "new_machine":
            try:
                parse_machine_add_spec(pr.text)
            except ValueError as exc:
                self._fail_prompt(str(exc))
                return
            spec = pr.text.strip()
            self._reset_transient_state(clear_filter=False)
            self._run_action(
                {"action": "machine_add", "spec": spec},
                ok_note="machine added",
                busy_note="adding machine…",
            )
            return
        if pr.kind == "run_task":
            cmd = pr.text.strip()
            if not cmd:
                self._fail_prompt("Command cannot be empty.")
                return
            target = dict(pr.ctx or {})
            self._reset_transient_state(clear_filter=False)
            self._run_action(
                {"action": "run_task", "line": cmd, **target},
                busy_note=f"running {cmd[:24]}…",
            )
            return
        if pr.kind == "rename_tab":
            title = pr.text.strip()
            if not title:
                self._fail_prompt("Tab title cannot be empty.")
                return
            wid = pr.ctx
            self._reset_transient_state(clear_filter=False)
            self._run_action(
                {"action": "rename_tab", "window_id": wid, "title": title},
                ok_note=f"tab renamed to {title}",
                busy_note="renaming tab…",
            )
            return
        try:
            name = validate_session_name(pr.text)
        except ValueError as exc:
            self._fail_prompt(str(exc))
            return
        if pr.kind == "new_session":
            key = SessionKey(pr.ctx, name)
            self._reset_transient_state(clear_filter=False)
            self._run_action(
                {"action": "open", "session": key.display},
                busy_note=f"opening {key.display}…",
            )
            return
        old_key: SessionKey = pr.ctx
        new_key = SessionKey(old_key.machine, name)
        if new_key == old_key:
            self._cancel_mode()
            return
        if any(
            e.section == "session" and e.session == new_key.display
            for e in self.snapshot.entries
        ):
            self._fail_prompt(f"Session {new_key.display!r} already exists.")
            return
        self._reset_transient_state(clear_filter=False)
        self._run_action(
            {
                "action": "rename",
                "session": old_key.display,
                "new_name": new_key.name,
            },
            ok_note=f"renamed to {new_key.display}",
            busy_note=f"renaming {old_key.display}…",
        )

    def _detach_selected(self) -> None:
        if self.view != HUB_VIEW_SESSIONS:
            return
        entry = self._current_entry()
        if entry is None or not entry.session:
            self._note("select an open session to detach")
            return
        if not any(
            e.section == "session" and e.session == entry.session and e.state == "open"
            for e in self.snapshot.entries
        ):
            self._note(f"{entry.session} is already detached")
            return
        self._run_action(
            {"action": "detach", "session": entry.session},
            ok_note=f"detached {entry.session}",
            busy_note=f"detaching {entry.session}…",
        )

    def _mark_seen_selected(self) -> None:
        entry = self._current_entry()
        if entry is None or entry.section != "osc" or not entry.hc_id:
            self._note("select an agent alert to mark seen")
            return
        if entry.seen:
            self._note("already seen")
            return
        if entry.state not in OSC_UNSEEN_STATES:
            self._note("only done/error alerts can be marked seen")
            return
        self._run_action(
            {
                "action": "mark_seen",
                "hc_id": entry.hc_id,
                "window_id": entry.window_id,
            },
            ok_note="marked seen",
            busy_note="marking seen…",
        )

    def _interrupt_selected(self) -> None:
        entry = self._current_entry()
        if entry is None or not entry.hc_id:
            self._note("select a terminal, task, or agent")
            return
        if _is_task_entry(entry) and entry.state in ("finished", "failed"):
            self._note(f"{entry.hc_id} already finished")
            return
        self._run_action(
            {"action": "interrupt", "hc_id": entry.hc_id},
            ok_note=f"interrupted {entry.hc_id}",
            busy_note=f"interrupting {entry.hc_id}…",
        )

    def _refresh_now(self) -> None:
        self._run_action({"action": "refresh"}, ok_note="refreshed")

    def _remove_selected(self) -> None:
        entry = self._current_entry()
        if entry is None:
            return
        if entry.section == "machine" and entry.title == "local":
            self._note("local machine cannot be removed")
            return
        if (
            _is_task_entry(entry)
            and entry.state in ("finished", "failed")
            and entry.hc_id
        ):
            self._run_action(
                {"action": "rm_terminal", "hc_id": entry.hc_id},
                ok_note=f"removed {entry.hc_id}",
                busy_note=f"removing {entry.hc_id}…",
            )
            return
        if entry.section in ("machine", "session") or (
            entry.section in ("task", "osc", "pane") and entry.hc_id
        ):
            self.pending_rm, self.mode = entry, "confirm_rm"
            self._draw()

    def _confirm_rm_key(self, ch: str) -> None:
        entry, self.pending_rm, self.mode = self.pending_rm, None, "normal"
        if ch.lower() != "y" or entry is None:
            self._note("cancelled")
            return
        if entry.section == "session":
            self._run_action(
                {"action": "rm", "session": entry.session},
                ok_note=f"deleted {entry.session}",
                busy_note=f"deleting {entry.session}…",
            )
            return
        if entry.section == "machine":
            self._run_action(
                {"action": "machine_rm", "machine": entry.title},
                ok_note=f"removed machine {entry.title}",
                busy_note=f"removing {entry.title}…",
            )
            return
        if entry.section in ("task", "osc", "pane") and entry.hc_id:
            self._run_action(
                {"action": "rm_terminal", "hc_id": entry.hc_id},
                ok_note=f"killed {entry.hc_id}",
                busy_note=f"killing {entry.hc_id}…",
            )
            return
        self._draw()

    def _connect_machine(self, name: str) -> None:
        self._run_action(
            {"action": "machine_connect", "machine": name},
            ok_note=f"{name}: connecting",
            busy_note=f"connecting {name}…",
        )

    def _open_selected(self) -> None:
        entry = self._current_entry()
        if entry is None:
            return
        if entry.section == "machine":
            if entry.state == "connected":
                self._start_new_session(None if entry.title == "local" else entry.title)
            else:
                self._connect_machine(entry.title)
            return
        action = _action_for_entry(entry)
        if action is None:
            self._note("no action for item")
            return
        busy_note = ""
        if action["action"] == "open" and entry.state != "open":
            busy_note = f"opening {entry.session}…"
        elif action["action"] == "attach":
            busy_note = f"attaching {entry.hc_id}…"
        self._run_action(action, busy_note=busy_note)

    def _toggle_help(self) -> None:
        self.mode = "normal" if self.mode == "help" else "help"
        self._draw()

    def _on_escape_normal(self) -> None:
        if self.filter_text:
            self.filter_text = ""
            self._rebuild_visible()
            self._draw()
        else:
            self._run_action({"action": "back"})

    def _handle_normal_char(self, ch: str) -> bool:
        if ch in _NORMAL_MOVE_DELTAS:
            self._move(_NORMAL_MOVE_DELTAS[ch])
            return True
        if fn := self._normal_char_actions.get(ch):
            fn()
            return True
        return False

    def on_text(self, text: str, _in_bracketed_paste: bool = False) -> None:
        if not _in_bracketed_paste and text == "\x1b":
            self.on_interrupt()
            return
        printable = "".join(c for c in text if c.isprintable())
        if not printable:
            return
        if self.mode == "filter":
            self.filter_text += printable
            self._rebuild_visible(snap_filter=True)
            self._draw()
            return
        if self.mode == "prompt" and self._prompt is not None:
            self._prompt.text += printable
            self._prompt.error = ""
            self._draw()
            return
        if _in_bracketed_paste:
            return
        if self.mode == "help":
            if any(c in ("?", "q") for c in printable):
                self._cancel_mode()
            return
        if self.mode == "new_menu":
            self._handle_new_menu_key(printable[0])
            return
        if self.mode == "confirm_rm":
            self._confirm_rm_key(printable[0])
            return
        for idx, ch in enumerate(printable):
            if self.mode != "normal":
                self.on_text(printable[idx:], _in_bracketed_paste)
                return
            if self._handle_normal_char(ch) and ch in ("q", "Q"):
                return

    def on_key_event(self, key_event: Any, _in_bracketed_paste: bool = False) -> None:
        if key_event.type not in (1, 2) or key_event.key.endswith(
            ("_SHIFT", "_CONTROL", "_ALT", "_SUPER", "_HYPER", "_META", "_LOCK")
        ):
            return
        if self.mode == "help":
            if key_event.type == 1 and (
                key_event.text == "?"
                or _matches_any(
                    key_event, "f1", "esc", "ctrl+c", "q", "enter", "kp_enter", "?"
                )
            ):
                self._cancel_mode()
            return
        if self.mode == "new_menu":
            if key_event.type != 1:
                return
            if _matches_any(key_event, "esc", "ctrl+c"):
                self._cancel_mode()
            elif _matches_any(key_event, "enter", "kp_enter"):
                self._handle_new_menu_key("enter")
            elif _is_plain_text_key(key_event):
                self._handle_new_menu_key(key_event.text)
            else:
                for k in ("p", "v", "h", "t", "s", "m", "!"):
                    if key_event.matches(k):
                        self._handle_new_menu_key(k)
                        return
            return
        if self.mode == "confirm_rm":
            if key_event.type == 1:
                self._confirm_rm_key(
                    "y"
                    if _matches_any(key_event, "y", "shift+y")
                    or key_event.text.lower() == "y"
                    else "n"
                )
            return
        if self.mode == "filter":
            if _matches_any(key_event, "esc", "ctrl+c"):
                self._cancel_mode()
            elif _matches_any(key_event, "enter", "kp_enter"):
                self.mode = "normal"
                self._open_selected()
            elif _matches_any(key_event, "down", "ctrl+n"):
                self._move(1)
            elif _matches_any(key_event, "up", "ctrl+p"):
                self._move(-1)
            elif key_event.matches("backspace"):
                self.filter_text = self.filter_text[:-1]
                self._rebuild_visible(snap_filter=True)
                self._draw()
            elif _matches_any(key_event, "ctrl+u", "ctrl+w"):
                self.filter_text = ""
                self._rebuild_visible()
                self._draw()
            elif _is_plain_text_key(key_event):
                self.on_text(key_event.text)
            return
        if self.mode == "prompt" and (pr := self._prompt) is not None:
            if _matches_any(key_event, "esc", "ctrl+c"):
                self._cancel_mode()
            elif _matches_any(key_event, "enter", "kp_enter"):
                self._submit_input()
            elif key_event.matches("backspace"):
                pr.text, pr.error = pr.text[:-1], ""
                self._draw()
            elif _matches_any(key_event, "ctrl+u", "ctrl+w"):
                pr.text = pr.error = ""
                self._draw()
            elif _is_plain_text_key(key_event):
                self.on_text(key_event.text)
            return
        for specs, delta in _KEY_MOVE_DELTAS:
            if _matches_any(key_event, *specs):
                self._move(delta)
                return
        if key_event.type != 1:
            return
        if _is_plain_text_key(key_event) and key_event.text in ("?", "/", "!"):
            self._normal_char_actions[key_event.text]()
            return
        for specs, fn in self._normal_key_actions:
            if _matches_any(key_event, *specs):
                fn()
                return

    def _has_footer(self) -> bool:
        return (
            self.mode != "normal"
            or bool(self.filter_text)
            or bool(self.status_note)
            or bool(self.snapshot.error)
        )

    def _render_footer(self, inner_cols: int) -> str:
        if self.mode == "help":
            return _styled(
                _truncate(" Press ?, F1, q, or Esc to close help", inner_cols), dim=True
            )
        if self.mode == "new_menu":
            items = self._create_menu_items(self._current_entry())
            parts = [
                f"[Enter/{k}] {lbl}" if idx == 0 else f"[{k}] {lbl}"
                for idx, (k, lbl) in enumerate(items)
            ]
            text = " New: " + " · ".join(parts) + "  (Esc)"
            if _wcswidth(text) > inner_cols:
                short = {
                    "split": "sp",
                    "vsplit": "v",
                    "hsplit": "h",
                    "session": "sess",
                    "machine": "mach",
                }
                text = " New: " + " ".join(
                    f"[{k}]{short.get(lbl, lbl)}" for k, lbl in items
                )
            return _styled(_truncate(text, inner_cols), fg="cyan", bold=True)
        if self.mode == "filter":
            no_match = bool(self.filter_text.strip()) and not self.visible_rows
            hint = "no matches · Esc clear" if no_match else "Enter open · Esc clear"
            text = f" / {self.filter_text}█  ({hint})"
            return _styled(
                _truncate(text, inner_cols),
                fg="red" if no_match else "cyan",
                bold=True,
            )
        if self.mode == "prompt" and (pr := self._prompt) is not None:
            body_text = f"{pr.label}{pr.sep}{pr.prefix}{pr.text}█"
            text = (
                f" {pr.error} | {body_text}"
                if pr.error
                else f" {body_text}  ({pr.hint})"
            )
            return _styled(
                _truncate(text, inner_cols),
                fg="red" if pr.error else "cyan",
                bold=True,
            )
        if self.mode == "confirm_rm" and self.pending_rm is not None:
            e = self.pending_rm
            if e.section == "machine":
                what = f"Remove machine {e.title!r}? (remote terminals keep running)"
            elif _is_task_entry(e) or e.section in ("osc", "pane"):
                is_task = _is_task_entry(e)
                label = e.title if is_task else (e.app or e.title)
                desc = (
                    f"{e.hc_id} ({_truncate(label, 32)})"
                    if label and label != e.hc_id
                    else e.hc_id
                )
                what = f"Kill {'task' if is_task else 'terminal'} {desc}?"
            elif e.live_count:
                what = f"Kill {e.live_count} terminal(s) and delete {e.session!r}?"
            elif e.state == "detached":
                what = f"Delete session {e.session!r}?"
            else:
                what = f"Close and delete open session {e.session!r}?"
            return _styled(
                _truncate(f" {what} [y/N]", inner_cols), fg="yellow", bold=True
            )
        if self.filter_text:
            return _styled(
                _truncate(f" [/{self.filter_text}] · Esc clear", inner_cols), dim=True
            )
        if self.status_note:
            note = (
                f" {_spinner(self._anim_frame)} {self.status_note}"
                if self._action_in_flight
                else f" {self.status_note}"
            )
            return _styled(
                _truncate(note, inner_cols),
                fg="cyan" if self._action_in_flight else None,
                dim=not self._action_in_flight,
            )
        if self.snapshot.error:
            return _styled(
                _truncate(f" err: {self.snapshot.error}", inner_cols), fg="red"
            )
        return ""

    def _write_frame(
        self,
        *,
        top_border: str,
        body: list[str],
        cols: int,
        rows: int,
        list_rows: int,
        show_footer: bool,
    ) -> None:
        inner_cols = max(1, cols - 2)
        vbar = _styled("│", dim=True)

        def _box_line(content: str) -> str:
            return f"{vbar}{content}\x1b[{cols}G{vbar}\x1b[K"

        max_body = max(0, rows - (4 if show_footer else 2))
        framed = [
            top_border,
            *(_box_line(line) for line in body[: min(list_rows, max_body)]),
        ]
        if show_footer:
            if len(framed) + 3 <= rows:
                framed.append(_styled(f"├{'─' * inner_cols}┤", dim=True))
            framed.append(_box_line(self._render_footer(inner_cols)))
        framed.append(_styled(f"╰{'─' * inner_cols}╯", dim=True))
        with _pending_update(self.write):
            self.cmd.clear_screen()
            self.cmd.set_cursor_position(0, 0)
            self.write("\r\n".join(framed[:rows]))
        self._sync_anim_timer()

    def _draw(self) -> None:
        raw_cols = max(4, int(self.screen_size.cols))
        raw_rows = max(HUB_MIN_ROWS, int(self.screen_size.rows))
        inner_cols = max(1, raw_cols - 2)
        show_footer = self._has_footer()
        chrome = 4 if show_footer else 2
        list_rows = max(1, raw_rows - chrome)
        frame = self._anim_frame

        if self.mode == "help":
            help_rows = (
                _SESSIONS_HELP_ROWS
                if self.view == HUB_VIEW_SESSIONS
                else _ACTIVITY_HELP_ROWS
            )
            help_label = (
                f"{_ICON_TERM} sessions · help"
                if self.view == HUB_VIEW_SESSIONS
                else f"{_ICON_ACTIVITY} activity · help"
            )
            self._sync_hub_height(4 + len(help_rows))
            body = [
                _styled(_truncate(f" {key_col}", inner_cols), fg="blue", bold=True)
                if not desc
                else _render_segments(
                    [
                        ("  ", "", False),
                        (f"{key_col:<14}", "cyan", True),
                        (desc, "", False),
                    ],
                    inner_cols,
                    selected=False,
                )
                for key_col, desc in help_rows[:list_rows]
            ]
            self._write_frame(
                top_border=_render_top_border(inner_cols=inner_cols, label=help_label),
                body=body,
                cols=raw_cols,
                rows=raw_rows,
                list_rows=list_rows,
                show_footer=True,
            )
            return

        if not self._has_snapshot:
            loading_label = (
                f"{_ICON_TERM} sessions"
                if self.view == HUB_VIEW_SESSIONS
                else f"{_ICON_ACTIVITY} activity"
            )
            self._write_frame(
                top_border=_render_top_border(
                    inner_cols=inner_cols, label=loading_label
                ),
                body=[
                    _styled(
                        _truncate(f" {_spinner(frame)} Loading…", inner_cols),
                        fg="cyan",
                    )
                ],
                cols=raw_cols,
                rows=raw_rows,
                list_rows=list_rows,
                show_footer=show_footer,
            )
            return

        act_count, has_urgent = self._activity_counts()
        top_border = _render_view_top_border(
            inner_cols=inner_cols,
            view=self.view,
            activity_count=act_count,
            has_urgent=has_urgent,
            frame=frame,
        )

        visible = self.visible_rows
        display_items: list[str | int] = []
        last_group, selected_row = "", 0
        for idx, vrow in enumerate(visible):
            if (group := vrow.entry.group) and group != last_group:
                last_group = group
                display_items.append(group)
            if idx == self.selected_idx:
                selected_row = len(display_items)
            display_items.append(idx)

        desired_rows = chrome + max(1, len(display_items))
        if self.mode == "filter" or self.filter_text:
            cur_rows = max(raw_rows, self._requested_rows or raw_rows)
            self._sync_hub_height(max(cur_rows, desired_rows))
        else:
            self._sync_hub_height(desired_rows)

        max_scroll = max(0, len(display_items) - list_rows)
        self.scroll_offset = max(0, min(self.scroll_offset, max_scroll))
        if selected_row < self.scroll_offset:
            self.scroll_offset = max(0, selected_row - 1)
        elif selected_row >= self.scroll_offset + list_rows:
            self.scroll_offset = min(max_scroll, selected_row - list_rows + 1)

        if not display_items:
            empty_msg = (
                "  No matches"
                if self.filter_text
                else "  No active agents or tasks"
                if self.view == HUB_VIEW_ACTIVITY
                else "  No sessions — press a or n to create one"
            )
            body = [_styled(_truncate(empty_msg, inner_cols), fg="gray")]
        else:
            body = [
                _styled(
                    _truncate(f" {item}", inner_cols),
                    fg=_GROUP_COLORS.get(item, "blue"),
                    bold=True,
                )
                if isinstance(item, str)
                else _render_entry_row(
                    visible[item],
                    inner_cols,
                    selected=(item == self.selected_idx),
                    frame=frame,
                )
                for item in display_items[
                    self.scroll_offset : self.scroll_offset + list_rows
                ]
            ]
        self._write_frame(
            top_border=top_border,
            body=body,
            cols=raw_cols,
            rows=raw_rows,
            list_rows=list_rows,
            show_footer=show_footer,
        )


def _parse_initial_view(args: Sequence[str]) -> str:
    for idx, arg in enumerate(args):
        if arg == "--view" and idx + 1 < len(args):
            return normalize_hub_view(args[idx + 1])
        if arg.startswith("--view="):
            return normalize_hub_view(arg.split("=", 1)[1])
    return HUB_VIEW_ACTIVITY


def main(args: list[str]) -> None:
    if _tui_loop is None:
        raise RuntimeError("kittens.tui.loop is required to run status.py")
    _tui_loop.Loop().loop(_StatusHandler(view=_parse_initial_view(args)))
