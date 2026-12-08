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
    HUB_MAX_ROWS,
    HUB_MIN_ROWS,
    OSC_UNSEEN_STATES,
    RECOVERABLE_ERRORS,
    SessionKey,
    StatusEntry,
    StatusSnapshot,
    decode_hub_message,
    encode_hub_action,
    hub_socket_address,
    parse_machine_add_spec,
    parse_session_spec,
    random_session_name,
    short_cwd,
    validate_session_name,
)

if TYPE_CHECKING:
    from collections.abc import Callable

_HUB_STREAM_LIMIT = 4 * 1024 * 1024
_RECONNECT_INITIAL_SECONDS = 0.02
_RECONNECT_MAX_SECONDS = 1.0
_INITIAL_REFRESH_WAIT_SECONDS = 0.12
_URGENT_ACTIONS = frozenset({"back", "quit_daemon"})
_HUB_HIDING_ACTIONS = frozenset(
    {
        "back",
        "quit_daemon",
        "open",
        "focus",
        "attach_orphan",
        "new_session",
        "new_tab",
        "new_split",
        "run_task",
    }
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
    "working": ("\uf110", "cyan", False),
    "seen": ("\uea70", "gray", False),
    "idle": ("·", "gray", False),
}
_TASK_STYLE: dict[str, tuple[str, str, bool]] = {
    "failed": ("\uea87", "red", True),
    "running": ("\uf110", "cyan", False),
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
    "MACHINES": "gray",
}
_ACTIVITY_SECTIONS = frozenset({"osc", "task"})
_ICON_LOCAL, _ICON_REMOTE = "\U000f0322", "\U000f048b"
_ICON_TERM = "\ue795"
_ICON_AGENT = "\U000f06a9"
_ICON_EXPANDED, _ICON_COLLAPSED = "\uf47c", "\uf460"
_ACTIVE_PANE_OSC_STATES = frozenset({"blocked", "error", "working", "done"})
_CMD_WRAPPERS = frozenset(
    {"env", "sudo", "doas", "time", "nice", "nohup", "exec", "command"}
)
_PROGRAM_ICONS: dict[str, tuple[str, str]] = {
    # Coding agents
    "claude": (_ICON_AGENT, "magenta"),
    "codex": (_ICON_AGENT, "cyan"),
    "pi": (_ICON_AGENT, "magenta"),
    "opencode": (_ICON_AGENT, "cyan"),
    "gemini": ("\U000f0674", "blue"),
    "aider": (_ICON_AGENT, "green"),
    "amp": (_ICON_AGENT, "magenta"),
    "goose": (_ICON_AGENT, "magenta"),
    "copilot": (_ICON_AGENT, "cyan"),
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
    "tig": ("\ue702", "yellow"),
    "gh": ("\ue709", "cyan"),
    "jj": ("\ue702", "yellow"),
    # Languages & build tools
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
    # Monitors / files / docs / search / db / web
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
    parent_key: str = ""
    expanded: bool = False
    has_children: bool = False
    parent_cwd: str = ""
    match_score: int = 2
    group: str = ""


def _is_task_entry(entry: StatusEntry) -> bool:
    return entry.section == "task" or (entry.section == "pane" and entry.kind == "task")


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
    collapsed_sessions: set[str],
    filter_query: str = "",
    *,
    tab: str | None = None,
) -> list[_VisibleRow]:
    query = filter_query.strip()
    rows: list[_VisibleRow] = []
    entries = snapshot.entries

    if tab in (None, "activity"):
        for entry in entries:
            if entry.section in _ACTIVITY_SECTIONS:
                score = _entry_filter_score(entry, query) if query else 2
                if score:
                    rows.append(
                        _VisibleRow(
                            entry=entry,
                            match_score=score,
                            group=entry.group,
                        )
                    )
        if tab == "activity":
            return rows

    remote_machines: list[StatusEntry] = []
    sessions: list[StatusEntry] = []
    remote_session_counts: dict[str, int] = {}
    for entry in entries:
        if entry.section == "machine":
            if entry.title != "local":
                remote_machines.append(entry)
        elif entry.section == "session":
            sessions.append(entry)
            if ":" in entry.session:
                mach = entry.session.split(":", 1)[0]
                remote_session_counts[mach] = remote_session_counts.get(mach, 0) + 1
        elif entry.section not in _ACTIVITY_SECTIONS:
            score = _entry_filter_score(entry, query) if query else 2
            if score:
                rows.append(_VisibleRow(entry=entry, match_score=score))

    for s_entry in sessions:
        panes = snapshot.session_panes.get(s_entry.session) or []
        if not query:
            s_expanded = s_entry.session not in collapsed_sessions and bool(panes)
            rows.append(
                _VisibleRow(
                    entry=s_entry,
                    expanded=s_expanded,
                    has_children=bool(panes),
                )
            )
            if s_expanded:
                for p_entry in panes:
                    rows.append(
                        _VisibleRow(
                            entry=p_entry,
                            parent_key=s_entry.key,
                            parent_cwd=s_entry.cwd,
                        )
                    )
            continue

        m_name = s_entry.session.split(":", 1)[0] if ":" in s_entry.session else "local"
        s_score = _entry_filter_score(s_entry, query, machine_name=m_name)
        matched_panes = [
            (p, p_score)
            for p in panes
            if (p_score := _entry_filter_score(p, query, machine_name=m_name))
        ]
        if matched_panes:
            rows.append(
                _VisibleRow(
                    entry=s_entry,
                    expanded=True,
                    has_children=True,
                    match_score=s_score,
                )
            )
            for p_entry, p_score in matched_panes:
                rows.append(
                    _VisibleRow(
                        entry=p_entry,
                        parent_key=s_entry.key,
                        parent_cwd=s_entry.cwd,
                        match_score=p_score,
                    )
                )
        elif s_score:
            s_expanded = s_entry.session not in collapsed_sessions and bool(panes)
            rows.append(
                _VisibleRow(
                    entry=s_entry,
                    expanded=s_expanded,
                    has_children=bool(panes),
                    match_score=s_score,
                )
            )
            if s_expanded:
                for p_entry in panes:
                    rows.append(
                        _VisibleRow(
                            entry=p_entry,
                            parent_key=s_entry.key,
                            parent_cwd=s_entry.cwd,
                            match_score=0,
                        )
                    )

    for m_entry in remote_machines:
        m_score = (
            _entry_filter_score(m_entry, query, machine_name=m_entry.title)
            if query
            else 2
        )
        if m_score:
            rows.append(
                _VisibleRow(
                    entry=m_entry,
                    has_children=bool(remote_session_counts.get(m_entry.title)),
                    match_score=m_score,
                    group="MACHINES",
                )
            )
    return rows


def _dispatch_hub_action(payload: dict[str, Any]) -> str | None:
    listen_on = os.environ.get("KITTY_LISTEN_ON", "")
    if not listen_on:
        return "KITTY_LISTEN_ON is not set (enable listen_on in kitty.conf)"
    try:
        rc = importlib.import_module("kitty.remote_control")
    except ImportError as exc:
        return f"kitty.remote_control unavailable: {exc}"

    encoded = encode_hub_action(payload)
    cmd = rc.create_basic_command(
        "action",
        {"action": f"kitten launch_wrapper.py hub-action {encoded}"},
        no_response=False,
    )
    try:
        resp = rc.do_io(
            listen_on,
            cmd,
            no_response=False,
            response_timeout=20.0,
            encrypter=rc.NoEncryption(),
        )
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


def _render_entry_row(row: _VisibleRow, cols: int, *, selected: bool) -> str:
    entry = row.entry

    if entry.section == "machine":
        if entry.title == "local":
            icon, color, bold = _ICON_LOCAL, "green", False
        else:
            color, bold = _MACHINE_COLOR.get(entry.state, ("gray", False))
            icon = _ICON_REMOTE
        segs: list[tuple[str, str, bool]] = [
            ("  ", "", False),
            (f"{icon} {entry.title}", color, bold),
        ]
        msg = entry.msg or (
            "no sessions" if entry.state == "connected" and not row.has_children else ""
        )
        if msg:
            segs.append(("  " + msg, "gray", False))
        return _render_segments(segs, cols, selected=selected)

    if entry.section == "session":
        chevron = (
            (_ICON_EXPANDED if row.expanded else _ICON_COLLAPSED) + " "
            if row.has_children
            else "  "
        )
        is_open = entry.state == "open"
        segs = [(" " + chevron, "gray", False)]
        if ":" in entry.session:
            mach, sname = entry.session.split(":", 1)
            segs.append(
                (f"{_ICON_REMOTE} {mach}:", "cyan" if is_open else "gray", False)
            )
            segs.append((sname, "" if is_open else "gray", is_open))
        else:
            segs.append((entry.session, "" if is_open else "gray", is_open))
        if entry.status_counts:
            segs.append(("  ", "", False))
            for i, (st, cnt) in enumerate(entry.status_counts):
                s_sym, s_fg, s_bold = _OSC_STYLE.get(st, ("·", "gray", False))
                segs.append((f"{' ' if i else ''}{s_sym}×{cnt}", s_fg, s_bold))
        if entry.title:
            segs.append(("  " + entry.title, "gray", False))
        if short_dir := short_cwd(entry.cwd):
            segs.append(("  " + short_dir, "gray", False))
        return _render_segments(segs, cols, selected=selected)

    if entry.section == "pane":
        segs = [("     ", "", False)]
        if entry.kind == "task":
            sym, color, bold = _TASK_STYLE.get(entry.state, ("\uf00c", "green", False))
            prog_icon, prog_color = _program_icon(
                title=entry.title, fallback=("$", "gray")
            )
            segs.append((f"{sym} ", color, bold))
            segs.append(
                (f"{prog_icon} ", prog_color if entry.is_open else "gray", False)
            )
        else:
            prog_icon, prog_color = _program_icon(entry.app, entry.title)
            if entry.state in _ACTIVE_PANE_OSC_STATES:
                sym, s_color, s_bold = _OSC_STYLE[entry.state]
                segs.append((f"{sym} ", s_color, s_bold))
            segs.append(
                (f"{prog_icon} ", prog_color if entry.is_open else "gray", False)
            )
        segs.append(
            (
                entry.title or entry.hc_id,
                "" if (entry.is_open or entry.kind == "task") else "gray",
                False,
            )
        )
        if entry.kind == "task" and entry.state == "failed":
            segs.append((f"  failed({entry.exit_code})", "red", True))
        if (
            entry.tab_title
            and entry.tab_title != entry.title
            and entry.tab_title not in entry.title
        ):
            segs.append((f"  [{entry.tab_title}]", "gray", False))
        short_dir = short_cwd(entry.cwd)
        parent_short = short_cwd(row.parent_cwd)
        if (
            short_dir
            and short_dir != parent_short
            and short_dir not in entry.title
            and entry.cwd not in entry.title
        ):
            segs.append(("  " + short_dir, "gray", False))
        return _render_segments(segs, cols, selected=selected)

    if entry.section == "osc":
        sym, color, bold = (
            _OSC_STYLE["seen"]
            if entry.seen
            else _OSC_STYLE.get(entry.state, ("·", "gray", False))
        )
        indent = (
            "  " * (entry.record_id.count("/") + 1) + "└ " if entry.record_id else ""
        )
        segs = [("  " + indent, "gray", False), (f"{sym} ", color, bold)]
        primary = entry.record_id.rsplit("/", 1)[-1] if entry.record_id else entry.app
        title = entry.title or (entry.tab_title if not entry.app else "")
        text_fg = "gray" if entry.seen else ""
        if not entry.record_id:
            prog_icon, prog_color = _program_icon(entry.app, title)
            segs.append((f"{prog_icon} ", "gray" if entry.seen else prog_color, False))
        if primary:
            segs.append((primary, text_fg, not entry.seen and not entry.record_id))
        if title:
            segs.append((("  " if primary else "") + title, text_fg, False))
        if not entry.seen:
            if entry.state == "blocked" and entry.kind:
                segs.append((f"  ({entry.kind})", "yellow", True))
            elif entry.state in ("working", "blocked") and entry.progress is not None:
                segs.append((f"  {entry.progress}%", color, False))
        if entry.msg:
            segs.append((f"  — {entry.msg}", text_fg, False))
        if not entry.record_id:
            if pill := _session_pill(entry.session, is_open=entry.is_open):
                segs.append(pill)
            if short_dir := short_cwd(entry.cwd):
                segs.append(("  " + short_dir, "gray", False))
        return _render_segments(segs, cols, selected=selected)

    sym, color, bold = _TASK_STYLE.get(entry.state, ("\uf00c", "green", False))
    prog_icon, prog_color = _program_icon(title=entry.title, fallback=("$", "gray"))
    segs = [
        ("  ", "", False),
        (f"{sym} ", color, bold),
        (f"{prog_icon} ", prog_color, False),
        (entry.title or entry.hc_id, "", False),
    ]
    if entry.state == "failed":
        segs.append((f"  failed({entry.exit_code})", "red", True))
    if pill := _session_pill(entry.session, is_open=entry.is_open):
        segs.append(pill)
    if short_dir := short_cwd(entry.cwd):
        segs.append(("  " + short_dir, "gray", False))
    return _render_segments(segs, cols, selected=selected)


_HELP_ROWS: tuple[tuple[str, str], ...] = (
    ("NAVIGATION", ""),
    ("j / k  ↑ / ↓", "Move cursor"),
    ("Tab / 1 / 2", "Switch between Activity and Sessions tabs"),
    ("g / G", "Jump to top / bottom"),
    ("/", "Live filter sessions, panes & agents"),
    ("h / l  Space", "Collapse / expand session panes"),
    ("CREATE (CONTEXT-AWARE)", ""),
    ("a", "Quick add (session / tab / auto split)"),
    ("n", "New menu (p split · v/h · t tab · s sess · m mach · ! task)"),
    ("!", "Run tracked task in current machine / session / CWD"),
    ("ACTIONS", ""),
    ("Enter / o", "Open session, focus/attach pane, or connect/new on machine"),
    ("D", "Detach open session (save layout, keep hc alive)"),
    ("r", "Rename session or open pane tab"),
    ("m", "Mark done / error agent alert seen in-place"),
    ("c", "Interrupt live terminal, task, or agent (Esc / ^C)"),
    ("x / d", "Kill terminal / task or remove session / machine"),
    ("R", "Refresh snapshot"),
    ("q / Esc / ^D", "Clear filter / hide Hub"),
    ("Q", "Quit kitty-herdr daemon"),
    ("? / F1", "Toggle this help"),
)


def _render_top_border(*, inner_cols: int, label: str = "herdr") -> str:
    title = _truncate(f" {label} ", max(1, inner_cols - 2))
    avail = max(0, inner_cols - _wcswidth(title))
    left_fill = avail // 2
    right_fill = avail - left_fill
    return (
        _styled(f"╭{'─' * left_fill}", dim=True)
        + _styled(title, fg="cyan", bold=True)
        + _styled(f"{'─' * right_fill}╮", dim=True)
    )


def _render_tabs_top_border(
    *,
    inner_cols: int,
    active_tab: str,
    activity_count: int,
    has_urgent: bool,
) -> str:
    act_label = f"[1] activity ({activity_count})" if activity_count else "[1] activity"
    sess_label = "[2] sessions"
    plain = f"  {act_label} · {sess_label}  "
    if _wcswidth(plain) > inner_cols:
        return _render_top_border(inner_cols=inner_cols, label=f"herdr · {active_tab}")
    avail = max(0, inner_cols - _wcswidth(plain))
    left_fill = avail // 2
    right_fill = avail - left_fill
    act_fg = (
        "cyan" if active_tab == "activity" else ("yellow" if has_urgent else "gray")
    )
    act_bold = active_tab == "activity" or has_urgent
    sess_fg = "cyan" if active_tab == "sessions" else "gray"
    sess_bold = active_tab == "sessions"
    return (
        _styled(f"╭{'─' * left_fill}", dim=True)
        + "  "
        + _styled(act_label, fg=act_fg, bold=act_bold)
        + _styled(" · ", dim=True)
        + _styled(sess_label, fg=sess_fg, bold=sess_bold)
        + "  "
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
    ) -> None:
        self._socket_addr = socket_addr
        self._dispatcher = dispatcher or _dispatch_hub_action
        self.snapshot = StatusSnapshot(entries=[], session_panes={})
        self.collapsed_sessions: set[str] = set()
        self.active_tab = "sessions"  # "activity" | "sessions"
        self._tab_selected_key: dict[str, str] = {}
        self._tab_scroll: dict[str, int] = {}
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
        self._pending_urgent_snap = False
        self._action_in_flight = False
        self._requested_rows: int | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._refresh_task: asyncio.Task[None] | None = None
        self._resize_task: asyncio.Task[None] | None = None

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
        for attr in ("_refresh_task", "_reader_task", "_resize_task"):
            task = getattr(self, attr)
            if task is not None:
                task.cancel()
                setattr(self, attr, None)
        self.cmd.set_cursor_visible(True)
        self.cmd.set_line_wrapping(True)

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
                self.status_note = err
                self._draw()

        self._refresh_task = self.asyncio_loop.create_task(_kick())

    async def _socket_reader_loop(self) -> None:
        try:
            addr = self._resolve_socket_addr()
        except RuntimeError as exc:
            self.status_note = str(exc)
            self._draw()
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
                        snap, shown = decode_hub_message(raw_line)
                    except (TypeError, ValueError, KeyError):
                        continue
                    self._apply_snapshot(snap, shown=shown)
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

    def _activity_counts(self) -> tuple[int, bool, bool]:
        total = 0
        has_urgent = False
        has_active = False
        for e in self.snapshot.entries:
            if e.section in _ACTIVITY_SECTIONS:
                total += 1
                if e.group == "NEEDS ATTENTION" and not e.seen:
                    has_urgent = True
                if not e.seen:
                    has_active = True
        return total, has_urgent, has_active

    def _switch_tab(self, target: str | None = None, *, draw: bool = True) -> None:
        nxt = (
            target
            if target in ("activity", "sessions")
            else ("sessions" if self.active_tab == "activity" else "activity")
        )
        if nxt == self.active_tab:
            return
        if (cur := self._current_entry()) is not None:
            self._tab_selected_key[self.active_tab] = cur.key
        self._tab_scroll[self.active_tab] = self.scroll_offset
        self.active_tab = nxt
        self.status_note = ""
        self.scroll_offset = self._tab_scroll.get(nxt, 0)
        self._rebuild_visible(preserve_key=self._tab_selected_key.get(nxt))
        if draw:
            self._draw()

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
            self.collapsed_sessions,
            self.filter_text,
            tab=self.active_tab,
        )
        if snap_filter and self.filter_text.strip():
            best_here = max((r.match_score for r in self.visible_rows), default=0)
            if best_here < 2:
                other = "sessions" if self.active_tab == "activity" else "activity"
                alt_rows = _build_visible_rows(
                    self.snapshot,
                    self.collapsed_sessions,
                    self.filter_text,
                    tab=other,
                )
                if max((r.match_score for r in alt_rows), default=0) > best_here:
                    self.active_tab = other
                    self.visible_rows = alt_rows
                    target_key = None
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

    def _redraw_preserving(self, key: str) -> None:
        self._rebuild_visible(preserve_key=key)
        self._draw()

    def _reset_transient_state(self, *, clear_filter: bool = True) -> None:
        self.mode = "normal"
        if clear_filter:
            self.filter_text = ""
        self._prompt = None
        self.pending_rm = None

    def _sync_hub_height(self, desired_rows: int) -> None:
        clamped = max(HUB_MIN_ROWS, min(HUB_MAX_ROWS, desired_rows))
        if self._closing or not self._has_snapshot or self._requested_rows == clamped:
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

        async def _send() -> None:
            with suppress(asyncio.CancelledError, *RECOVERABLE_ERRORS):
                await loop.run_in_executor(
                    None,
                    self._dispatcher,
                    {"action": "resize_hub", "rows": clamped},
                )

        self._resize_task = loop.create_task(_send())

    def _apply_snapshot(self, snap: StatusSnapshot, *, shown: bool = False) -> None:
        if self._closing:
            return
        self._has_snapshot = True
        if self._refresh_task is not None:
            self._refresh_task.cancel()
            self._refresh_task = None
        self.snapshot = snap
        _, has_urgent, has_active = self._activity_counts()
        if shown:
            self._reset_transient_state(clear_filter=True)
            self._requested_rows = None
            self.status_note = ""
            self._pending_urgent_snap = True
            self.active_tab = "activity" if (has_urgent or has_active) else "sessions"
        self._rebuild_visible()
        if self._pending_urgent_snap:
            desired_tab = "activity" if (has_urgent or has_active) else "sessions"
            if self.active_tab != desired_tab:
                self.active_tab = desired_tab
                self._rebuild_visible()
            if has_urgent:
                self.selected_idx = 0
                self.scroll_offset = 0
            if not shown:
                self._pending_urgent_snap = False
        self._draw()

    def _finish_action(
        self, err: str | None, *, ok_note: str, track_busy: bool = True
    ) -> None:
        if track_busy:
            self._action_in_flight = False
        if self._closing:
            return
        if err or ok_note or track_busy:
            self.status_note = err or ok_note
            self._draw()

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
        if action in _HUB_HIDING_ACTIONS and self._resize_task is not None:
            self._resize_task.cancel()
            self._resize_task = None
        if action == "back":
            self._reset_transient_state(clear_filter=True)
        if busy_note:
            self.status_note = busy_note
            self._draw()

        async def _runner() -> None:
            try:
                err = await self.asyncio_loop.run_in_executor(
                    None, self._dispatcher, payload
                )
            except RECOVERABLE_ERRORS as exc:
                err = str(exc)
            self._finish_action(err, ok_note=ok_note, track_busy=not is_urgent)

        self.asyncio_loop.create_task(_runner())

    def _move(self, delta: int) -> None:
        rows = self.visible_rows
        if rows:
            self.selected_idx = max(0, min(len(rows) - 1, self.selected_idx + delta))
            self.status_note = ""
            self._draw()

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
        self.status_note = ""
        self._draw()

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
        self.mode = "new_menu"
        self.status_note = ""
        self._draw()

    def _quick_add_selected(self) -> None:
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
                self.status_note = f"{entry.title}: {entry.state}"
                self._draw()
                return
            self._start_new_session(None if entry.title == "local" else entry.title)
            return
        machine: str | None = None
        if entry is not None and entry.session:
            with suppress(ValueError):
                machine = parse_session_spec(entry.session).machine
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
                self.status_note = f"{cur.title}: {cur.state}"
                self._draw()
                return
            target["machine"] = None if cur.title == "local" else cur.title
        elif cur is not None and cur.session:
            with suppress(ValueError):
                target["machine"] = parse_session_spec(cur.session).machine
            target.update(session=cur.session, window_id=cur.window_id, cwd=cur.cwd)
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
            self._switch_tab("sessions", draw=False)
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
        if pr.kind == "new_session":
            try:
                name = validate_session_name(pr.text)
            except ValueError:
                self._fail_prompt(
                    "Invalid session name: cannot be empty or contain ':'."
                )
                return
            key = SessionKey(pr.ctx, name)
            self._reset_transient_state(clear_filter=False)
            self._run_action(
                {"action": "open", "session": key.display},
                busy_note=f"opening {key.display}…",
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
        except ValueError:
            self._fail_prompt("Invalid session name: cannot be empty or contain ':'.")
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
        if old_key.display in self.collapsed_sessions:
            self.collapsed_sessions.discard(old_key.display)
            self.collapsed_sessions.add(new_key.display)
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
        entry = self._current_entry()
        if entry is None or not entry.session:
            self.status_note = "select an open session to detach"
            self._draw()
            return
        is_open = (entry.section == "session" and entry.state == "open") or any(
            e.section == "session" and e.session == entry.session and e.state == "open"
            for e in self.snapshot.entries
        )
        if not is_open:
            self.status_note = f"{entry.session} is already detached"
            self._draw()
            return
        self._run_action(
            {"action": "detach", "session": entry.session},
            ok_note=f"detached {entry.session}",
            busy_note=f"detaching {entry.session}…",
        )

    def _mark_seen_selected(self) -> None:
        entry = self._current_entry()
        if entry is None or entry.section != "osc" or not entry.hc_id:
            self.status_note = "select an agent alert to mark seen"
            self._draw()
            return
        if entry.seen:
            self.status_note = "already seen"
            self._draw()
            return
        if entry.state not in OSC_UNSEEN_STATES:
            self.status_note = "only done/error alerts can be marked seen"
            self._draw()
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
            self.status_note = "select a terminal, task, or agent"
            self._draw()
            return
        if _is_task_entry(entry) and entry.state in ("finished", "failed"):
            self.status_note = f"{entry.hc_id} already finished"
            self._draw()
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
        if entry.section == "machine" and entry.title == "local":
            self.status_note = "cannot remove local machine"
            self._draw()
            return
        if entry.section in ("machine", "session") or (
            entry.section in ("task", "osc", "pane") and entry.hc_id
        ):
            self.pending_rm, self.mode = entry, "confirm_rm"
            self._draw()

    def _confirm_rm_key(self, ch: str) -> None:
        entry, self.pending_rm, self.mode = self.pending_rm, None, "normal"
        if ch.lower() != "y" or entry is None:
            self.status_note = "cancelled"
            self._draw()
            return
        if entry.section == "session":
            self.collapsed_sessions.discard(entry.session)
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

    def _toggle_fold(self) -> None:
        row = self._current_row()
        if row is None:
            return
        entry = row.entry
        if entry.section == "session":
            if entry.session in self.collapsed_sessions:
                self.collapsed_sessions.discard(entry.session)
            elif self.snapshot.session_panes.get(entry.session):
                self.collapsed_sessions.add(entry.session)
            self._redraw_preserving(entry.key)

    def _expand_or_enter_node(self) -> None:
        row = self._current_row()
        if row is None:
            return
        entry = row.entry
        if entry.section == "machine":
            return
        if entry.section == "session":
            if not self.snapshot.session_panes.get(entry.session):
                return
            if entry.session in self.collapsed_sessions:
                self.collapsed_sessions.discard(entry.session)
                self._redraw_preserving(entry.key)
            elif self.selected_idx + 1 < len(self.visible_rows):
                self._move(1)
            return
        self._open_selected()

    def _collapse_or_parent(self) -> None:
        row = self._current_row()
        if row is None:
            return
        entry = row.entry
        if (
            entry.section == "session"
            and entry.session not in self.collapsed_sessions
            and row.has_children
        ):
            self.collapsed_sessions.add(entry.session)
            self._redraw_preserving(entry.key)
            return
        if row.parent_key and self._select_key(row.parent_key):
            self.status_note = ""
            self._draw()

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
            self.status_note = "no action for item"
            self._draw()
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
        actions: dict[str, Callable[[], None]] = {
            "?": self._toggle_help,
            "/": self._start_filter,
            "!": self._start_run_task,
            "1": lambda: self._switch_tab("activity"),
            "2": lambda: self._switch_tab("sessions"),
            "q": lambda: self._run_action({"action": "back"}),
            "Q": lambda: self._run_action({"action": "quit_daemon"}),
            "o": self._open_selected,
            " ": self._toggle_fold,
            "l": self._expand_or_enter_node,
            "h": self._collapse_or_parent,
            "a": self._quick_add_selected,
            "n": self._start_new_menu,
            "r": self._start_rename,
            "D": self._detach_selected,
            "m": self._mark_seen_selected,
            "c": self._interrupt_selected,
            "R": self._refresh_now,
            "x": self._remove_selected,
            "d": self._remove_selected,
        }
        if fn := actions.get(ch):
            fn()
            return True
        return False

    def on_text(self, text: str, _in_bracketed_paste: bool = False) -> None:
        self._pending_urgent_snap = False
        if not _in_bracketed_paste and text == "\x1b":
            self.on_interrupt()
            return
        if (
            not _in_bracketed_paste
            and text == "\t"
            and self.mode in ("normal", "filter")
        ):
            self._switch_tab()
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
        self._pending_urgent_snap = False
        if self.mode == "help":
            if key_event.type == 1 and (
                key_event.text == "?"
                or any(
                    key_event.matches(k)
                    for k in ("f1", "esc", "ctrl+c", "q", "enter", "kp_enter", "?")
                )
            ):
                self._cancel_mode()
            return
        if self.mode == "new_menu":
            if key_event.type != 1:
                return
            if key_event.matches("esc") or key_event.matches("ctrl+c"):
                self._cancel_mode()
            elif key_event.matches("enter") or key_event.matches("kp_enter"):
                self._handle_new_menu_key("enter")
            elif key_event.text and not (
                key_event.ctrl or key_event.alt or key_event.super
            ):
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
                    if key_event.matches("y")
                    or key_event.matches("shift+y")
                    or key_event.text.lower() == "y"
                    else "n"
                )
            return
        if self.mode == "filter":
            if key_event.matches("esc") or key_event.matches("ctrl+c"):
                self._cancel_mode()
            elif key_event.matches("enter") or key_event.matches("kp_enter"):
                self.mode = "normal"
                self._open_selected()
            elif key_event.matches("tab") or key_event.matches("shift+tab"):
                self._switch_tab()
            elif key_event.matches("down") or key_event.matches("ctrl+n"):
                self._move(1)
            elif key_event.matches("up") or key_event.matches("ctrl+p"):
                self._move(-1)
            elif key_event.matches("backspace"):
                self.filter_text = self.filter_text[:-1]
                self._rebuild_visible(snap_filter=True)
                self._draw()
            elif key_event.matches("ctrl+u") or key_event.matches("ctrl+w"):
                self.filter_text = ""
                self._rebuild_visible()
                self._draw()
            elif key_event.text and not (
                key_event.ctrl or key_event.alt or key_event.super
            ):
                self.on_text(key_event.text)
            return
        if self.mode == "prompt" and (pr := self._prompt) is not None:
            if key_event.matches("esc") or key_event.matches("ctrl+c"):
                self._cancel_mode()
            elif key_event.matches("enter") or key_event.matches("kp_enter"):
                self._submit_input()
            elif key_event.matches("backspace"):
                pr.text, pr.error = pr.text[:-1], ""
                self._draw()
            elif key_event.matches("ctrl+u") or key_event.matches("ctrl+w"):
                pr.text = pr.error = ""
                self._draw()
            elif key_event.text and not (
                key_event.ctrl or key_event.alt or key_event.super
            ):
                self.on_text(key_event.text)
            return
        for specs, delta in _KEY_MOVE_DELTAS:
            if any(key_event.matches(s) for s in specs):
                self._move(delta)
                return
        if key_event.type != 1:
            return
        if key_event.text == "?":
            self._toggle_help()
            return
        if key_event.text == "/" or key_event.matches("/"):
            self._start_filter()
            return
        if key_event.text == "!" or key_event.matches("!"):
            self._start_run_task()
            return
        press_actions: tuple[tuple[tuple[str, ...], Callable[[], None]], ...] = (
            (("f1", "?"), self._toggle_help),
            (("esc",), self._on_escape_normal),
            (("ctrl+c", "q"), lambda: self._run_action({"action": "back"})),
            (("shift+q",), lambda: self._run_action({"action": "quit_daemon"})),
            (("tab", "shift+tab"), self._switch_tab),
            (("1",), lambda: self._switch_tab("activity")),
            (("2",), lambda: self._switch_tab("sessions")),
            (("enter", "kp_enter", "o"), self._open_selected),
            (("space",), self._toggle_fold),
            (("right", "l"), self._expand_or_enter_node),
            (("left", "h"), self._collapse_or_parent),
            (("a",), self._quick_add_selected),
            (("n",), self._start_new_menu),
            (("r",), self._start_rename),
            (("shift+d",), self._detach_selected),
            (("m",), self._mark_seen_selected),
            (("c",), self._interrupt_selected),
            (("shift+r",), self._refresh_now),
            (("x", "d"), self._remove_selected),
        )
        for keys, fn in press_actions:
            if any(key_event.matches(k) for k in keys):
                fn()
                return

    def _has_footer(self) -> bool:
        return (
            self.mode in ("help", "new_menu", "filter", "prompt", "confirm_rm")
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
            hint = (
                "no matches · Esc clear"
                if no_match
                else "Enter open · Tab switch · Esc clear"
            )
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
            elif _is_task_entry(e):
                desc = (
                    f"{e.hc_id} ({_truncate(e.title, 32)})"
                    if e.title and e.title != e.hc_id
                    else e.hc_id
                )
                what = f"Kill task {desc}?"
            elif e.section in ("osc", "pane"):
                label = e.app or e.title
                desc = (
                    f"{e.hc_id} ({_truncate(label, 32)})"
                    if label and label != e.hc_id
                    else e.hc_id
                )
                what = f"Kill terminal {desc}?"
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
            return _styled(_truncate(f" {self.status_note}", inner_cols), dim=True)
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

        framed = [top_border]
        framed.extend(_box_line(line) for line in body[:list_rows])
        while len(framed) < list_rows + 1:
            framed.append(_box_line(""))
        if show_footer:
            framed.append(_styled(f"├{'─' * inner_cols}┤", dim=True))
            framed.append(_box_line(self._render_footer(inner_cols)))
        framed.append(_styled(f"╰{'─' * inner_cols}╯", dim=True))
        with _pending_update(self.write):
            self.cmd.clear_screen()
            self.cmd.set_cursor_position(0, 0)
            self.write("\r\n".join(framed[:rows]))

    def _draw(self) -> None:
        raw_cols = max(4, int(self.screen_size.cols))
        raw_rows = max(5, int(self.screen_size.rows))
        inner_cols = max(1, raw_cols - 2)
        show_footer = self._has_footer()
        chrome = 4 if show_footer else 2
        list_rows = max(1, raw_rows - chrome)

        if self.mode == "help":
            self._sync_hub_height(4 + len(_HELP_ROWS))
            body = [
                _styled(_truncate(f" {key_col}", inner_cols), fg="blue", bold=True)
                if not desc
                else _render_segments(
                    [
                        ("  ", "", False),
                        (f"{key_col:<16}", "cyan", True),
                        (desc, "", False),
                    ],
                    inner_cols,
                    selected=False,
                )
                for key_col, desc in _HELP_ROWS[:list_rows]
            ]
            self._write_frame(
                top_border=_render_top_border(
                    inner_cols=inner_cols, label="herdr · help"
                ),
                body=body,
                cols=raw_cols,
                rows=raw_rows,
                list_rows=list_rows,
                show_footer=True,
            )
            return

        if not self._has_snapshot:
            self._write_frame(
                top_border=_render_top_border(inner_cols=inner_cols, label="herdr"),
                body=[_styled(_truncate(" Loading…", inner_cols), dim=True)],
                cols=raw_cols,
                rows=raw_rows,
                list_rows=list_rows,
                show_footer=show_footer,
            )
            return

        act_count, has_urgent, _ = self._activity_counts()
        top_border = _render_tabs_top_border(
            inner_cols=inner_cols,
            active_tab=self.active_tab,
            activity_count=act_count,
            has_urgent=has_urgent,
        )

        visible = self.visible_rows
        display_items: list[str | int] = []
        last_group, selected_row = "", 0
        for idx, vrow in enumerate(visible):
            if (group := vrow.group) and group != last_group:
                last_group = group
                display_items.append(group)
            if idx == self.selected_idx:
                selected_row = len(display_items)
            display_items.append(idx)

        if self.mode == "normal" and not self.filter_text:
            desired_rows = 4 + max(5, len(display_items))
            self._sync_hub_height(desired_rows)

        if selected_row < self.scroll_offset:
            self.scroll_offset = max(0, selected_row - 1)
        elif selected_row >= self.scroll_offset + list_rows:
            self.scroll_offset = selected_row - list_rows + 1

        if not display_items:
            empty_msg = (
                "  No matches"
                if self.filter_text
                else "  No active agents or tasks — press Tab or 2 for sessions"
                if self.active_tab == "activity"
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


def main(_args: list[str]) -> None:
    if _tui_loop is None:
        raise RuntimeError("kittens.tui.loop is required to run status.py")
    _tui_loop.Loop().loop(_StatusHandler())
