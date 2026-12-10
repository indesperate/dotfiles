from __future__ import annotations

import threading
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from ..common import RECOVERABLE_ERRORS, encode_bar_state_dcs

if TYPE_CHECKING:
    from collections.abc import Callable

    from ..engine import HerdrEngine

_BAR_DEBOUNCE_SECONDS = 0.02
_BAR_STATUS_STATES = frozenset({"blocked", "error", "done", "working"})


def _progress_status(win: Any) -> tuple[str, str] | None:
    prog = getattr(win, "progress", None)
    state = getattr(prog, "state", None) if prog is not None else None
    pname = str(getattr(state, "name", "") or "")
    if pname == "error":
        return "error", ""
    if pname == "indeterminate":
        return "working", ""
    if pname == "paused":
        return "blocked", f"{int(getattr(prog, 'percent', 0))}%"
    if pname == "set":
        return "working", f"{int(getattr(prog, 'percent', 0))}%"
    return None


def _tab_status_info(
    tab: Any, boss: Any, is_float: Callable[[Any], bool]
) -> tuple[str, str]:
    items: list[tuple[Any, Any]] = []
    for win in tab:
        if is_float(win):
            continue
        ps = getattr(win, "program_status", None)
        if ps is None:
            continue
        rec = ps.most_urgent()
        if rec is not None:
            items.append((rec, ps.rank(rec)))
    if items:
        best = max(items, key=lambda item: item[1])[0]
        raw_state = getattr(best, "state", "")
        state = str(getattr(raw_state, "value", raw_state) or "")
        if state in _BAR_STATUS_STATES:
            count = sum(1 for rec, _ in items if rec.state == best.state)
            extras = [str(count)] if count > 1 else []
            if state == "working" and best.progress is not None:
                extras.append(f"{best.progress}%")
            return state, " ".join(extras)

    last_wid = getattr(tab, "last_focused_window_with_progress_id", 0)
    if last_wid:
        pwin = boss.window_id_map.get(last_wid)
        if (
            pwin is not None
            and not is_float(pwin)
            and (st := _progress_status(pwin)) is not None
        ):
            return st
    for win in tab:
        if is_float(win):
            continue
        if (st := _progress_status(win)) is not None:
            return st
    return "", ""


def _tab_display_title(tab: Any, is_float: Callable[[Any], bool]) -> str:
    if name := str(getattr(tab, "name", "") or "").strip():
        return name
    windows = getattr(tab, "windows", None)
    active_win = (
        getattr(windows, "active_main_window", None) if windows is not None else None
    ) or getattr(tab, "active_window", None)
    if (
        active_win is not None
        and not is_float(active_win)
        and (title := str(getattr(active_win, "title", "") or "").strip())
    ):
        return title
    for win in tab:
        if is_float(win):
            continue
        if title := str(getattr(win, "title", "") or "").strip():
            return title
    return ""


class BarBridge:
    """Coordinates Boss-side state pushes and OSC actions for top os-window-dock bars."""

    def __init__(self, engine: HerdrEngine) -> None:
        self._engine = engine
        self._lock = threading.Lock()
        self._ready_wids: set[int] = set()
        self._global_counts: tuple[int, int, int, int] = (0, 0, 0, 0)
        self._dirty_from_counts = False
        self._debounce_timer: int | None = None
        self._pending_os_wids: set[int] = set()
        self._pending_all = False

    def has_live_bars(self) -> bool:
        # Read-only check safe to call from the herdr-events background thread.
        with self._lock:
            return bool(self._ready_wids)

    def discard_ready_wid(self, wid: int) -> None:
        with self._lock:
            self._ready_wids.discard(wid)

    def on_snapshot_counts(self, counts: tuple[int, int, int, int]) -> None:
        # Called from the herdr-hub background thread after each snapshot build.
        with self._lock:
            changed = counts != self._global_counts
            self._global_counts = counts
            should_wake = changed and bool(self._ready_wids)
            if should_wake:
                self._dirty_from_counts = True
        if should_wake and not self._engine._shutting_down:
            self._engine.subscriber.wake()

    def _write_to_bar(self, wid: int, data: bytes) -> bool:
        ok = bool(self._engine.boss.child_monitor.needs_write(wid, data))
        if not ok:
            self.discard_ready_wid(wid)
        return ok

    def build_payload_for_tm(self, tm: Any) -> dict[str, Any]:
        eng = self._engine
        is_float = eng.hub.is_float_window
        key = eng.tm_session_key(tm)
        active_tab = getattr(tm, "active_tab", None)
        tabs: list[dict[str, Any]] = []
        for tab in tm.tabs:
            status, status_text = _tab_status_info(tab, eng.boss, is_float)
            layout = getattr(tab, "current_layout", None)
            layout_name = str(
                getattr(tab, "_current_layout_name", "")
                or getattr(layout, "name", "")
                or ""
            )
            tabs.append(
                {
                    "tab_id": int(tab.id),
                    "title": _tab_display_title(tab, is_float),
                    "active": tab is active_tab,
                    "status": status,
                    "status_text": status_text,
                    "zoomed": layout_name == "stack",
                    "needs_attention": bool(getattr(tab, "needs_attention", False)),
                }
            )
        with self._lock:
            errors, blocked, working, done = self._global_counts
        hub_win = eng.hub.find_float_in_tm(tm)
        hub_open = hub_win is not None and eng.hub.is_float_visible(hub_win)
        return {
            "session": key.display if key is not None else "",
            "tabs": tabs,
            "errors": errors,
            "blocked": blocked,
            "working": working,
            "done": done,
            "hub_open": hub_open,
        }

    def push_for_tm(self, tm: Any) -> None:
        if self._engine._shutting_down or tm is None:
            return
        bar_win = self._engine.hub.find_bar_in_tm(tm)
        if bar_win is None:
            return
        bar_wid = int(bar_win.id)
        with self._lock:
            if bar_wid not in self._ready_wids:
                return
        self._write_to_bar(bar_wid, encode_bar_state_dcs(self.build_payload_for_tm(tm)))

    def push_all(self) -> None:
        if self._engine._shutting_down:
            return
        for tm in list(self._engine.boss.all_tab_managers):
            self.push_for_tm(tm)

    def schedule_push(self, tm: Any = None) -> None:
        eng = self._engine
        if eng._shutting_down:
            return
        if tm is None:
            self._pending_all = True
        else:
            self._pending_os_wids.add(int(tm.os_window_id))
        if self._debounce_timer is not None:
            return

        def _fire(_timer_id: int | None) -> None:
            self._debounce_timer = None
            push_all = self._pending_all
            os_wids = list(self._pending_os_wids)
            self._pending_all = False
            self._pending_os_wids.clear()
            if eng._shutting_down:
                return
            if push_all:
                self.push_all()
                return
            for os_wid in os_wids:
                if (target := eng.boss.os_window_map.get(os_wid)) is not None:
                    self.push_for_tm(target)

        self._debounce_timer = eng._schedule_timer(_BAR_DEBOUNCE_SECONDS, _fire)

    def flush_updates(self) -> None:
        with self._lock:
            dirty = self._dirty_from_counts
            self._dirty_from_counts = False
        if dirty:
            self.push_all()

    def on_ready(self, bar_win: Any) -> None:
        bar_wid = int(bar_win.id)
        self._engine.hub.note_bar_ready(int(bar_win.os_window_id))
        with self._lock:
            self._ready_wids.add(bar_wid)
        if (tm := self._engine._window_tm(bar_win)) is not None:
            self.push_for_tm(tm)

    def _dismiss_overlays(self) -> None:
        self._engine.hub.hide_all_floats()
        self._engine.hub.close_all_peeks()

    def handle_osc(self, bar_win: Any, payload: dict[str, Any]) -> None:
        action = payload.get("action")
        if action == "bar_ready":
            self.on_ready(bar_win)
            return
        eng = self._engine
        tm = eng._window_tm(bar_win)
        if tm is None:
            return
        os_wid = int(tm.os_window_id)

        if action == "toggle_hub":
            raw_view = payload.get("view")
            eng.toggle_hub(
                toggle=True,
                view=str(raw_view) if raw_view else None,
                source_window_id=int(bar_win.id),
            )
            return

        if action == "focus_tab":
            tab_id = int(payload.get("tab_id") or 0)
            target = next((t for t in tm.tabs if int(t.id) == tab_id), None)
            if target is not None:
                self._dismiss_overlays()
                tm.set_active_tab(target)
                eng.boss.focus_os_window(os_wid)
                self.schedule_push(tm)
            return

        if action == "cycle_tab":
            tabs = list(tm.tabs)
            if len(tabs) > 1:
                delta = int(payload.get("delta") or 1)
                cur_idx = next((i for i, t in enumerate(tabs) if t is tm.active_tab), 0)
                self._dismiss_overlays()
                tm.set_active_tab(tabs[(cur_idx + delta) % len(tabs)])
                eng.boss.focus_os_window(os_wid)
                self.schedule_push(tm)
            return

        if action == "new_tab":
            self._dismiss_overlays()
            key = eng.tm_session_key(tm)
            if key is not None:
                try:
                    new_win = eng._spawn_in_session(key, location="tab")
                except RECOVERABLE_ERRORS as exc:
                    eng.boss.show_error("herdr-core (new_tab)", str(exc))
                    return
                if new_win is not None:
                    eng.boss.focus_os_window(os_wid)
            else:
                eng.boss.focus_os_window(os_wid)
                with suppress(AttributeError, RuntimeError):
                    eng.boss.new_tab()
            self.schedule_push(tm)
            return

        if action == "close_tab":
            tab_id = int(payload.get("tab_id") or 0)
            target = next((t for t in tm.tabs if int(t.id) == tab_id), None)
            if target is not None:
                self._dismiss_overlays()
                hc_ids = [
                    hc_id
                    for w in list(target)
                    if not eng.hub.is_float_window(w) and (hc_id := eng.window_hc_id(w))
                ]
                if hc_ids:
                    try:
                        eng.remove_terminals(hc_ids)
                    except RECOVERABLE_ERRORS as exc:
                        eng.boss.show_error("herdr-core (close_tab)", str(exc))
                else:
                    eng.boss.close_tab(target)
                self.schedule_push(tm)
            return

    def shutdown(self) -> None:
        self._engine._cancel_timer(self._debounce_timer)
        self._debounce_timer = None
        self._pending_os_wids.clear()
        self._pending_all = False
        with self._lock:
            self._ready_wids.clear()
            self._dirty_from_counts = False
