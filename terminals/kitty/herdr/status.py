from __future__ import annotations

import asyncio
import importlib
import importlib.util
import os
import sys
import unicodedata
from contextlib import nullcontext, suppress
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
    RECOVERABLE_ERRORS,
    SessionKey,
    StatusEntry,
    StatusSnapshot,
    decode_hub_message,
    encode_hub_action,
    hub_socket_address,
    parse_session_spec,
    random_session_name,
)

if TYPE_CHECKING:
    from collections.abc import Callable

_HOME = os.path.expanduser("~")
_HUB_STREAM_LIMIT = 4 * 1024 * 1024
_RECONNECT_INITIAL_SECONDS = 0.02
_RECONNECT_MAX_SECONDS = 1.0
_INITIAL_REFRESH_WAIT_SECONDS = 0.12
_URGENT_ACTIONS = frozenset({"back", "quit_daemon"})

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
    "SESSIONS": "blue",
}
_ICON_LOCAL, _ICON_REMOTE = "\U000f0322", "\U000f048b"
_ICON_TERM = "\ue795"
_ICON_EXPANDED, _ICON_COLLAPSED = "\uf47c", "\uf460"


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
    child_count: int = 0
    parent_cwd: str = ""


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


def _short_cwd(cwd: str) -> str:
    if not cwd:
        return ""
    path = cwd.rstrip("/") or "/"
    if path == _HOME or path.startswith(_HOME + "/"):
        short = "~" + path[len(_HOME) :]
        parts = short.split("/")
        return "…/" + "/".join(parts[-2:]) if len(parts) > 3 else short
    parts = [p for p in path.split("/") if p]
    return "…/" + "/".join(parts[-2:]) if len(parts) > 2 else path


def matches_filter(query: str, *fields: str) -> bool:
    tokens = query.strip().lower().split()
    if not tokens:
        return True
    haystack = " ".join(f for f in fields if f).lower()
    for tok in tokens:
        if tok in haystack:
            continue
        it = iter(haystack)
        if not all(ch in it for ch in tok):
            return False
    return True


def _entry_matches_filter(
    entry: StatusEntry, query: str, *, machine_name: str = ""
) -> bool:
    return matches_filter(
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
    collapsed_machines: set[str],
    expanded_sessions: set[str],
    filter_query: str = "",
) -> list[_VisibleRow]:
    query = filter_query.strip()
    rows: list[_VisibleRow] = []
    entries = snapshot.entries
    i = 0
    while i < len(entries):
        entry = entries[i]
        if entry.section != "machine":
            if not query or _entry_matches_filter(entry, query):
                rows.append(_VisibleRow(entry=entry))
            i += 1
            continue

        j = i + 1
        while j < len(entries) and entries[j].section == "session":
            j += 1
        sess_rows = entries[i + 1 : j]

        if not query:
            m_expanded = entry.title not in collapsed_machines
            rows.append(
                _VisibleRow(
                    entry=entry,
                    expanded=m_expanded,
                    child_count=len(sess_rows),
                )
            )
            if m_expanded:
                for s_entry in sess_rows:
                    panes = snapshot.session_panes.get(s_entry.session) or []
                    s_expanded = s_entry.session in expanded_sessions and bool(panes)
                    rows.append(
                        _VisibleRow(
                            entry=s_entry,
                            parent_key=entry.key,
                            expanded=s_expanded,
                            child_count=len(panes),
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
            i = j
            continue

        m_direct = _entry_matches_filter(entry, query, machine_name=entry.title)
        matched_sessions: list[tuple[StatusEntry, list[StatusEntry], bool]] = []
        for s_entry in sess_rows:
            panes = snapshot.session_panes.get(s_entry.session) or []
            s_direct = _entry_matches_filter(s_entry, query, machine_name=entry.title)
            matched_panes = [
                p
                for p in panes
                if _entry_matches_filter(p, query, machine_name=entry.title)
            ]
            if matched_panes:
                matched_sessions.append((s_entry, matched_panes, True))
            elif m_direct or s_direct:
                s_expanded = s_entry.session in expanded_sessions and bool(panes)
                matched_sessions.append(
                    (s_entry, panes if s_expanded else [], s_expanded)
                )

        if m_direct or matched_sessions:
            m_expanded = bool(matched_sessions)
            rows.append(
                _VisibleRow(
                    entry=entry,
                    expanded=m_expanded,
                    child_count=len(matched_sessions),
                )
            )
            for s_entry, visible_panes, s_expanded in matched_sessions:
                all_panes = snapshot.session_panes.get(s_entry.session) or []
                rows.append(
                    _VisibleRow(
                        entry=s_entry,
                        parent_key=entry.key,
                        expanded=s_expanded,
                        child_count=len(visible_panes)
                        if s_expanded
                        else len(all_panes),
                    )
                )
                if s_expanded:
                    for p_entry in visible_panes:
                        rows.append(
                            _VisibleRow(
                                entry=p_entry,
                                parent_key=s_entry.key,
                                parent_cwd=s_entry.cwd,
                            )
                        )
        i = j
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
            response_timeout=10.0,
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
        is_task = entry.section == "task" or (
            entry.section == "pane" and entry.kind == "task"
        )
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
        chevron = (
            (_ICON_EXPANDED if row.expanded else _ICON_COLLAPSED) + " "
            if row.child_count
            else "  "
        )
        if entry.title == "local":
            icon, color, bold = _ICON_LOCAL, "green", False
        else:
            color, bold = _MACHINE_COLOR.get(entry.state, ("gray", False))
            icon = _ICON_REMOTE
        segs: list[tuple[str, str, bool]] = [
            (" " + chevron, "gray", False),
            (f"{icon} {entry.title}", color, bold),
        ]
        if not row.expanded and row.child_count:
            segs.append((f"  ({row.child_count})", "gray", False))
        if entry.msg:
            segs.append(("  " + entry.msg, "gray", False))
        return _render_segments(segs, cols, selected=selected)

    if entry.section == "session":
        chevron = (
            (_ICON_EXPANDED if row.expanded else _ICON_COLLAPSED) + " "
            if row.child_count
            else "  "
        )
        is_open = entry.state == "open"
        sym, color = ("●", "green") if is_open else ("○", "gray")
        segs = [
            (" │ " + chevron, "gray", False),
            (f"{sym} ", color, False),
            (entry.session.rsplit(":", 1)[-1], "" if is_open else "gray", is_open),
        ]
        if entry.status_counts:
            segs.append(("  ", "", False))
            for i, (st, cnt) in enumerate(entry.status_counts):
                s_sym, s_fg, s_bold = _OSC_STYLE.get(st, ("·", "gray", False))
                segs.append((f"{' ' if i else ''}{s_sym}×{cnt}", s_fg, s_bold))
        if not row.expanded and row.child_count:
            segs.append((f"  ({row.child_count})", "gray", False))
        elif entry.title:
            segs.append(("  " + entry.title, "gray", False))
        if short_dir := _short_cwd(entry.cwd):
            segs.append(("  " + short_dir, "gray", False))
        return _render_segments(segs, cols, selected=selected)

    if entry.section == "pane":
        if entry.kind == "task":
            sym, color, bold = _TASK_STYLE.get(entry.state, ("\uf00c", "green", False))
        elif entry.is_open:
            sym, color, bold = _ICON_TERM, "green", False
        else:
            sym, color, bold = "○", "gray", False
        segs = [
            (" │ │   ", "gray", False),
            (f"{sym} ", color, bold),
        ]
        if entry.kind == "task":
            segs.append(("$ ", "gray", False))
        segs.append(
            (
                entry.title or entry.hc_id,
                "" if (entry.is_open or entry.kind == "task") else "gray",
                False,
            )
        )
        if entry.kind == "task" and entry.state == "failed":
            segs.append((f"  failed({entry.exit_code})", "red", True))
        short_dir = _short_cwd(entry.cwd)
        parent_short = _short_cwd(row.parent_cwd)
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
            if short_dir := _short_cwd(entry.cwd):
                segs.append(("  " + short_dir, "gray", False))
        return _render_segments(segs, cols, selected=selected)

    sym, color, bold = _TASK_STYLE.get(entry.state, ("\uf00c", "green", False))
    segs = [
        ("  ", "", False),
        (f"{sym} ", color, bold),
        ("$ ", "gray", False),
        (entry.title or entry.hc_id, "", False),
    ]
    if entry.state == "failed":
        segs.append((f"  failed({entry.exit_code})", "red", True))
    if pill := _session_pill(entry.session, is_open=entry.is_open):
        segs.append(pill)
    if short_dir := _short_cwd(entry.cwd):
        segs.append(("  " + short_dir, "gray", False))
    return _render_segments(segs, cols, selected=selected)


_HELP_ROWS: tuple[tuple[str, str], ...] = (
    ("NAVIGATION", ""),
    ("j / k  ↑ / ↓", "Move cursor"),
    ("g / G", "Jump to top / bottom"),
    ("/", "Live filter sessions, panes & agents"),
    ("l / →", "Expand node (or enter child / open leaf)"),
    ("h / ←", "Collapse node (or jump to parent)"),
    ("Space / Tab", "Toggle fold on machine or session"),
    ("ACTIONS", ""),
    ("Enter / o", "Open session or focus / attach pane"),
    ("n / a", "New session on current machine"),
    ("r", "Rename session"),
    ("x / d", "Kill terminal / task or delete session / machine"),
    ("R", "Refresh now"),
    ("q / Esc / ^D", "Hide Hub / back to last session"),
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
        self.collapsed_machines: set[str] = set()
        self.expanded_sessions: set[str] = set()
        self.visible_rows: list[_VisibleRow] = []
        self.selected_idx = 0
        self.scroll_offset = 0
        self.status_note = ""
        # "normal" | "filter" | "new" | "rename" | "confirm_rm" | "help"
        self.mode = "normal"
        self.filter_text = ""
        self.input_text = ""
        self.input_error = ""
        self.new_machine: str | None = None
        self.pending_rm: StatusEntry | None = None
        self.pending_rename: SessionKey | None = None
        self._closing = False
        self._has_snapshot = False
        self._action_in_flight = False
        self._reader_task: asyncio.Task[None] | None = None
        self._refresh_task: asyncio.Task[None] | None = None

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
        for attr in ("_refresh_task", "_reader_task"):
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

    def _rebuild_visible(self, *, preserve_key: str | None = None) -> None:
        target_key = preserve_key
        if target_key is None:
            prev = self._current_entry()
            target_key = prev.key if prev is not None else None
        self.visible_rows = _build_visible_rows(
            self.snapshot,
            self.collapsed_machines,
            self.expanded_sessions,
            self.filter_text,
        )
        rows = self.visible_rows
        found = target_key is not None and self._select_key(target_key)
        if not found and self.filter_text:
            self.selected_idx = 0
            self.scroll_offset = 0
        else:
            self.selected_idx = (
                max(0, min(self.selected_idx, len(rows) - 1)) if rows else 0
            )

    def _redraw_preserving(self, key: str) -> None:
        self._rebuild_visible(preserve_key=key)
        self._draw()

    def _reset_transient_state(self) -> None:
        self.mode = "normal"
        self.filter_text = ""
        self.input_text = ""
        self.input_error = ""
        self.new_machine = None
        self.pending_rm = None
        self.pending_rename = None

    def _apply_snapshot(self, snap: StatusSnapshot, *, shown: bool = False) -> None:
        if self._closing:
            return
        self._has_snapshot = True
        if self._refresh_task is not None:
            self._refresh_task.cancel()
            self._refresh_task = None
        self.snapshot = snap
        if shown:
            self._reset_transient_state()
            self.status_note = ""
        self._rebuild_visible()
        if shown and self.visible_rows:
            first = self.visible_rows[0].entry
            if first.group == "NEEDS ATTENTION" and not first.seen:
                self.selected_idx = 0
                self.scroll_offset = 0
        self._draw()

    def _finish_action(
        self, err: str | None, *, ok_note: str, track_busy: bool = True
    ) -> None:
        if track_busy:
            self._action_in_flight = False
        if self._closing:
            return
        if err or ok_note or track_busy:
            self.status_note = err if err else ok_note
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
        if not is_urgent and self._action_in_flight:
            return
        if not is_urgent:
            self._action_in_flight = True
        if action == "back":
            self._reset_transient_state()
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
        elif self.filter_text:
            self.filter_text = ""
            self._rebuild_visible()
            self._draw()
        else:
            self._run_action({"action": "back"})

    def on_eot(self) -> None:
        self._run_action({"action": "back"})

    def _cancel_mode(self) -> None:
        was_filter = self.mode == "filter"
        self.mode = "normal"
        self.input_text = self.input_error = ""
        self.new_machine = None
        self.pending_rm = self.pending_rename = None
        if was_filter:
            self.filter_text = ""
            self._rebuild_visible()
        self._draw()

    def _start_filter(self) -> None:
        self.mode = "filter"
        self.status_note = ""
        self._draw()

    def _start_new_session(self, machine: str | None) -> None:
        self.new_machine = machine
        self.input_text = random_session_name()
        self.input_error = ""
        self.mode = "new"
        self._draw()

    def _new_session_from_selected(self) -> None:
        entry = self._current_entry()
        if entry is None:
            self._start_new_session(None)
            return
        if entry.section == "machine":
            if entry.state != "connected":
                self.status_note = f"{entry.title}: {entry.state}"
                self._draw()
                return
            self._start_new_session(None if entry.title == "local" else entry.title)
            return
        if entry.session:
            with suppress(ValueError):
                self._start_new_session(parse_session_spec(entry.session).machine)
                return
        self._start_new_session(None)

    def _start_rename_session(self) -> None:
        entry = self._current_entry()
        if entry is None or not entry.session:
            return
        try:
            key = parse_session_spec(entry.session)
        except ValueError:
            return
        self.pending_rename = key
        self.input_text, self.input_error, self.mode = key.name, "", "rename"
        self._draw()

    def _submit_input(self) -> None:
        raw = self.input_text.strip()
        if not raw or ":" in raw or "\n" in raw or "\r" in raw:
            self.input_error = "Invalid session name: cannot be empty or contain ':'."
            self._draw()
            return
        if self.mode == "new":
            key = SessionKey(self.new_machine, raw)
            self.mode = "normal"
            self.input_text = self.input_error = ""
            self.new_machine = None
            self._run_action(
                {"action": "open", "session": key.display},
                busy_note=f"opening {key.display}…",
            )
            return
        old_key = self.pending_rename
        if old_key is None:
            self._cancel_mode()
            return
        new_key = SessionKey(old_key.machine, raw)
        if new_key == old_key:
            self._cancel_mode()
            return
        if any(
            e.section == "session" and e.session == new_key.display
            for e in self.snapshot.entries
        ):
            self.input_error = f"Session {new_key.display!r} already exists."
            self._draw()
            return
        self.mode = "normal"
        self.input_text = self.input_error = ""
        self.pending_rename = None
        if old_key.display in self.expanded_sessions:
            self.expanded_sessions.discard(old_key.display)
            self.expanded_sessions.add(new_key.display)
        self._run_action(
            {
                "action": "rename",
                "session": old_key.display,
                "new_name": new_key.name,
            },
            ok_note=f"renamed to {new_key.display}",
            busy_note=f"renaming {old_key.display}…",
        )

    def _remove_selected(self) -> None:
        entry = self._current_entry()
        if entry is None:
            return
        is_finished_task = (
            (
                entry.section == "task"
                or (entry.section == "pane" and entry.kind == "task")
            )
            and entry.state in ("finished", "failed")
            and bool(entry.hc_id)
        )
        if is_finished_task:
            self._run_action(
                {"action": "rm_terminal", "hc_id": entry.hc_id},
                ok_note=f"removed {entry.hc_id}",
                busy_note=f"removing {entry.hc_id}…",
            )
            return
        if entry.section == "machine":
            if entry.title == "local":
                self.status_note = "cannot remove local machine"
                self._draw()
                return
            self.pending_rm, self.mode = entry, "confirm_rm"
            self._draw()
            return
        if entry.section == "session" or (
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
            self.expanded_sessions.discard(entry.session)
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
        if entry.section == "machine":
            if entry.title in self.collapsed_machines:
                self.collapsed_machines.discard(entry.title)
            else:
                self.collapsed_machines.add(entry.title)
            self._redraw_preserving(entry.key)
        elif entry.section == "session":
            if entry.session in self.expanded_sessions:
                self.expanded_sessions.discard(entry.session)
            elif self.snapshot.session_panes.get(entry.session):
                self.expanded_sessions.add(entry.session)
            self._redraw_preserving(entry.key)

    def _expand_or_enter_node(self) -> None:
        row = self._current_row()
        if row is None:
            return
        entry = row.entry
        if entry.section == "machine":
            if entry.title in self.collapsed_machines:
                self.collapsed_machines.discard(entry.title)
                self._redraw_preserving(entry.key)
            elif row.child_count and self.selected_idx + 1 < len(self.visible_rows):
                self._move(1)
            return
        if entry.section == "session":
            if not self.snapshot.session_panes.get(entry.session):
                return
            if entry.session not in self.expanded_sessions:
                self.expanded_sessions.add(entry.session)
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
        if entry.section == "machine":
            if entry.title not in self.collapsed_machines and row.child_count:
                self.collapsed_machines.add(entry.title)
                self._redraw_preserving(entry.key)
            return
        if entry.section == "session" and entry.session in self.expanded_sessions:
            self.expanded_sessions.discard(entry.session)
            self._redraw_preserving(entry.key)
            return
        if row.parent_key and self._select_key(row.parent_key):
            self.status_note = ""
            self._draw()

    def _enter_selected(self) -> None:
        row = self._current_row()
        if row is None:
            return
        entry = row.entry
        if entry.section == "machine":
            if entry.state != "connected" and not row.child_count:
                self._connect_machine(entry.title)
                return
            self._toggle_fold()
            return
        self._open_selected()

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

    def on_key(self, key_event: Any) -> None:
        self.on_key_event(key_event)

    def _handle_normal_char(self, ch: str) -> bool:
        move_deltas = {"j": 1, "k": -1, "g": -10_000, "G": 10_000}
        if ch in move_deltas:
            self._move(move_deltas[ch])
            return True
        actions: dict[str, Callable[[], None]] = {
            "?": self._toggle_help,
            "/": self._start_filter,
            "q": lambda: self._run_action({"action": "back"}),
            "Q": lambda: self._run_action({"action": "quit_daemon"}),
            "o": self._open_selected,
            " ": self._toggle_fold,
            "l": self._expand_or_enter_node,
            "h": self._collapse_or_parent,
            "n": self._new_session_from_selected,
            "a": self._new_session_from_selected,
            "r": self._start_rename_session,
            "R": lambda: self._run_action({"action": "refresh"}, ok_note="refreshed"),
            "x": self._remove_selected,
            "d": self._remove_selected,
        }
        if fn := actions.get(ch):
            fn()
            return True
        return False

    def on_text(self, text: str, _in_bracketed_paste: bool = False) -> None:
        if not _in_bracketed_paste and text == "\x1b":
            if self.mode != "normal":
                self._cancel_mode()
            else:
                self._on_escape_normal()
            return
        printable = "".join(c for c in text if c.isprintable())
        if not printable:
            return
        if self.mode == "filter":
            self.filter_text += printable
            self._rebuild_visible()
            self._draw()
            return
        if self.mode in ("new", "rename"):
            self.input_text += printable
            self.input_error = ""
            self._draw()
            return
        if _in_bracketed_paste:
            return
        if self.mode == "help":
            if any(c in ("?", "q") for c in printable):
                self._cancel_mode()
            return
        if self.mode == "confirm_rm":
            self._confirm_rm_key(printable[0])
            return
        for idx, ch in enumerate(printable):
            if self.mode != "normal":
                if rest := printable[idx:]:
                    self.on_text(rest, _in_bracketed_paste)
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
                or any(
                    key_event.matches(k)
                    for k in ("f1", "esc", "ctrl+c", "q", "enter", "kp_enter", "?")
                )
            ):
                self._cancel_mode()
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
                self._enter_selected()
            elif key_event.matches("down") or key_event.matches("ctrl+n"):
                self._move(1)
            elif key_event.matches("up") or key_event.matches("ctrl+p"):
                self._move(-1)
            elif key_event.matches("backspace"):
                self.filter_text = self.filter_text[:-1]
                self._rebuild_visible()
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
        if self.mode in ("new", "rename"):
            if key_event.matches("esc") or key_event.matches("ctrl+c"):
                self._cancel_mode()
            elif key_event.matches("enter") or key_event.matches("kp_enter"):
                self._submit_input()
            elif key_event.matches("backspace"):
                self.input_text, self.input_error = self.input_text[:-1], ""
                self._draw()
            elif key_event.matches("ctrl+u") or key_event.matches("ctrl+w"):
                self.input_text = self.input_error = ""
                self._draw()
            elif key_event.text and not (
                key_event.ctrl or key_event.alt or key_event.super
            ):
                self.on_text(key_event.text)
            return
        for specs, delta in (
            (("down", "j"), 1),
            (("up", "k"), -1),
            (("g",), -10_000),
            (("shift+g",), 10_000),
        ):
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
        press_actions: tuple[tuple[tuple[str, ...], Callable[[], None]], ...] = (
            (("f1", "?"), self._toggle_help),
            (("esc",), self._on_escape_normal),
            (("ctrl+c", "q"), lambda: self._run_action({"action": "back"})),
            (("shift+q",), lambda: self._run_action({"action": "quit_daemon"})),
            (("enter", "kp_enter"), self._enter_selected),
            (("o",), self._open_selected),
            (("space", "tab"), self._toggle_fold),
            (("right", "l"), self._expand_or_enter_node),
            (("left", "h"), self._collapse_or_parent),
            (("n", "a"), self._new_session_from_selected),
            (("r",), self._start_rename_session),
            (
                ("shift+r",),
                lambda: self._run_action({"action": "refresh"}, ok_note="refreshed"),
            ),
            (("x", "d"), self._remove_selected),
        )
        for keys, fn in press_actions:
            if any(key_event.matches(k) for k in keys):
                fn()
                return

    def _render_footer(self, inner_cols: int) -> str:
        if self.mode == "help":
            return _styled(
                _truncate(" Press ?, F1, q, or Esc to close help", inner_cols), dim=True
            )
        if self.mode == "filter":
            no_match = bool(self.filter_text.strip()) and not self.visible_rows
            hint = (
                "no matches · Esc clear"
                if no_match
                else "Enter open · ↑/↓ select · Esc clear"
            )
            text = f" / {self.filter_text}█  ({hint})"
            return _styled(
                _truncate(text, inner_cols),
                fg="red" if no_match else "cyan",
                bold=True,
            )
        if self.mode in ("new", "rename"):
            if self.mode == "new":
                pref = f"{self.new_machine}:" if self.new_machine else ""
                label = f"New ({self.new_machine or 'local'})"
                ok_hint = "Enter create · Esc cancel"
            else:
                rk = self.pending_rename
                pref = f"{rk.machine}:" if rk and rk.machine else ""
                label = f"Rename {rk.display}" if rk else "Rename"
                ok_hint = "Enter save · Esc cancel"
            text = (
                f" {self.input_error} | {label}: {pref}{self.input_text}█"
                if self.input_error
                else f" {label}: {pref}{self.input_text}█  ({ok_hint})"
            )
            return _styled(
                _truncate(text, inner_cols),
                fg="red" if self.input_error else "cyan",
                bold=True,
            )
        if self.mode == "confirm_rm" and self.pending_rm is not None:
            e = self.pending_rm
            if e.section == "machine":
                what = f"Remove machine {e.title!r}? (remote terminals keep running)"
            elif e.section == "task" or (e.section == "pane" and e.kind == "task"):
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
            footer = f" [/{self.filter_text}] · Esc clear · ? help"
        elif self.status_note:
            footer = f" [{self.status_note}] · ? help"
        elif self.snapshot.error:
            footer = f" [err: {self.snapshot.error}] · ? help"
        else:
            footer = " / filter · ? / F1 help"
        cur = self._current_entry()
        if cur is not None and cur.hc_id:
            right = f"{cur.hc_id} "
            right_w = _wcswidth(right)
            if inner_cols > right_w + 14:
                left = _truncate(footer, inner_cols - right_w - 2)
                pad = max(1, inner_cols - _wcswidth(left) - right_w)
                return _styled(left + (" " * pad) + right, dim=True)
        return _styled(_truncate(footer, inner_cols), dim=True)

    def _write_frame(
        self,
        *,
        label: str,
        body: list[str],
        cols: int,
        rows: int,
        list_rows: int,
    ) -> None:
        inner_cols = max(1, cols - 2)
        vbar = _styled("│", dim=True)

        def _box_line(content: str) -> str:
            return f"{vbar}{content}\x1b[{cols}G{vbar}\x1b[K"

        framed = [_render_top_border(inner_cols=inner_cols, label=label)]
        framed.extend(_box_line(line) for line in body[:list_rows])
        while len(framed) < list_rows + 1:
            framed.append(_box_line(""))
        framed.extend(
            [
                _styled(f"├{'─' * inner_cols}┤", dim=True),
                _box_line(self._render_footer(inner_cols)),
                _styled(f"╰{'─' * inner_cols}╯", dim=True),
            ]
        )
        with _pending_update(self.write):
            self.cmd.clear_screen()
            self.cmd.set_cursor_position(0, 0)
            self.write("\r\n".join(framed[:rows]))

    def _draw(self) -> None:
        raw_cols = max(4, int(self.screen_size.cols))
        raw_rows = max(5, int(self.screen_size.rows))
        inner_cols = max(1, raw_cols - 2)
        list_rows = max(1, raw_rows - 4)

        if self.mode == "help":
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
                label="herdr · help",
                body=body,
                cols=raw_cols,
                rows=raw_rows,
                list_rows=list_rows,
            )
            return

        if not self._has_snapshot:
            self._write_frame(
                label="herdr",
                body=[_styled(_truncate(" Loading…", inner_cols), dim=True)],
                cols=raw_cols,
                rows=raw_rows,
                list_rows=list_rows,
            )
            return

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

        if selected_row < self.scroll_offset:
            self.scroll_offset = max(0, selected_row - 1)
        elif selected_row >= self.scroll_offset + list_rows:
            self.scroll_offset = selected_row - list_rows + 1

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
            label="herdr",
            body=body,
            cols=raw_cols,
            rows=raw_rows,
            list_rows=list_rows,
        )


def main(_args: list[str]) -> None:
    if _tui_loop is None:
        raise RuntimeError("kittens.tui.loop is required to run status.py")
    _tui_loop.Loop().loop(_StatusHandler())
