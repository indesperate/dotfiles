from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from .common import (
    RECOVERABLE_ERRORS,
    SessionKey,
    SessionSnapshot,
    StatusSnapshot,
    TabInfo,
    addr_machine,
    encode_hub_hidden_dcs,
    encode_hub_reply_dcs,
    encode_hub_snapshot_dcs,
    listing_machine_states,
    listing_terms_by_addr,
    log_kitty_error,
    normalize_hub_view,
    parse_session_spec,
    tab_info_from_snap,
    term_is_restorable,
    term_session_name,
)
from .snapshot import build_status_snapshot

if TYPE_CHECKING:
    from .engine import HerdrEngine

_HUB_DEBOUNCE_SECONDS = 0.05
_DETACHED_SNAPS_TTL_SECONDS = 10.0


class HubBridge:
    """Handles Hub IPC, snapshot pushing, Peek Float launching, and Hub actions."""

    def __init__(self, engine: HerdrEngine) -> None:
        self._engine = engine
        self._hub_debounce_timer: int | None = None
        self._last_hub_push_at = 0.0
        self._hub_state_lock = threading.Lock()
        self._ready_hub_wids: set[int] = set()
        self._hub_last_snapshot: StatusSnapshot | None = None
        self._hub_immediate_push = False
        self._detached_snaps_cache: dict[
            str | None, tuple[float, dict[str, SessionSnapshot]]
        ] = {}
        self._hub_push_lock = threading.Lock()
        self._hub_push_in_flight = False
        self._hub_push_pending = False
        self._hub_push_shown = False
        self._hub_push_view: str | None = None
        self._hub_push_target_wid: int | None = None
        self._hub_push_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="herdr-hub"
        )

    @property
    def last_push_at(self) -> float:
        return self._last_hub_push_at

    def is_busy(self) -> bool:
        with self._hub_push_lock:
            return self._hub_push_in_flight or self._hub_push_pending

    def is_push_in_flight(self) -> bool:
        with self._hub_push_lock:
            return self._hub_push_in_flight

    def has_cached_snapshot(self) -> bool:
        with self._hub_state_lock:
            return self._hub_last_snapshot is not None

    def discard_ready_wid(self, wid: int) -> None:
        with self._hub_state_lock:
            self._ready_hub_wids.discard(wid)

    def invalidate_detached_cache(self, machine: str | None) -> None:
        self._detached_snaps_cache.pop(machine, None)

    def consume_immediate_push(self) -> bool:
        with self._hub_push_lock:
            val = self._hub_immediate_push
            self._hub_immediate_push = False
        return val

    def _write_to_hub_window(self, wid: int, data: bytes) -> bool:
        ok = bool(self._engine.boss.child_monitor.needs_write(wid, data))
        if not ok:
            with self._hub_state_lock:
                self._ready_hub_wids.discard(wid)
        return ok

    def _hub_session_for_wid(self, hub_wid: int | None) -> str:
        if hub_wid is None:
            return ""
        eng = self._engine
        win = eng.boss.window_id_map.get(hub_wid)
        tm = eng._window_tm(win) if win is not None else None
        key = eng.tm_session_key(tm) if tm is not None else None
        return key.display if key is not None else ""

    def _collect_hub_sessions(self) -> dict[int, str]:
        with self._hub_state_lock:
            wids = list(self._ready_hub_wids)
        return {wid: sess for wid in wids if (sess := self._hub_session_for_wid(wid))}

    def _send_shown(
        self, hub_wid: int, cached: StatusSnapshot | None, view: str
    ) -> None:
        # Replay the cached snapshot instantly; fall back to a fresh shown push.
        cur_sess = self._hub_session_for_wid(hub_wid)
        if cached is not None and self._write_to_hub_window(
            hub_wid,
            encode_hub_snapshot_dcs(
                cached, shown=True, view=view, current_session=cur_sess
            ),
        ):
            self.push_hub_snapshot()
        else:
            self.push_hub_snapshot(shown=True, view=view, target_wid=hub_wid)

    def notify_hub_shown(self, hub_win: Any, *, needs_shown: bool, view: str) -> None:
        hub_wid = int(hub_win.id)
        with self._hub_state_lock:
            is_ready = hub_wid in self._ready_hub_wids
            cached = self._hub_last_snapshot
        if not is_ready or not needs_shown:
            # Still booting (on_hub_ready sends shown=True) or already visible on this view.
            self.push_hub_snapshot()
            return
        self._send_shown(hub_wid, cached, view)

    def notify_hub_hidden(self, hub_win: Any) -> None:
        if self._engine._shutting_down or hub_win is None:
            return
        hub_wid = int(hub_win.id)
        with self._hub_state_lock:
            is_ready = hub_wid in self._ready_hub_wids
        if is_ready:
            self._write_to_hub_window(hub_wid, encode_hub_hidden_dcs())

    def focus_last_session_or_hide_hub(
        self, *, hub_window_id: int | None = None
    ) -> bool:
        eng = self._engine
        if hub_window_id is not None:
            win = eng.boss.window_id_map.get(hub_window_id)
            if win is not None and eng.hub.hide_in_os_window(int(win.os_window_id)):
                return True
        if eng.hub.hide_all_floats():
            return True
        if (os_wid := eng._find_last_session_os_window_id()) is not None:
            eng._focus_and_hide_hub(os_wid)
            return True
        return False

    def toggle_hub(
        self,
        *,
        toggle: bool = False,
        view: str | None = None,
        source_window_id: int | None = None,
    ) -> None:
        eng = self._engine
        _src_win, src_tm = eng.resolve_source(source_window_id)
        target_tm = (
            src_tm
            if src_tm is not None and eng.tm_session_key(src_tm) is not None
            else (eng._find_last_session_tm() or src_tm or eng.boss.active_tab_manager)
        )
        if target_tm is None:
            return
        os_wid = int(target_tm.os_window_id)
        target_view = (
            normalize_hub_view(view)
            if view is not None
            else eng.hub.view_for_os_window(os_wid)
        )
        if toggle and eng.hub.is_hub_focused_in_tm(target_tm, view=target_view):
            eng.hub.hide_in_os_window(os_wid)
            return
        if eng.tm_session_key(target_tm) is not None:
            eng.note_last_session_os_window(os_wid)
        win, needs_shown = eng.hub.show_in_tm(target_tm, view=target_view)
        if win is not None:
            self.notify_hub_shown(win, needs_shown=needs_shown, view=target_view)

    def open_peek_float(
        self,
        hc_id: str,
        *,
        is_task: bool = False,
        state: str = "",
        cwd: str | None = None,
        title: str = "",
        hub_window_id: int | None = None,
    ) -> Any:
        eng = self._engine
        tm = None
        if (
            hub_window_id is not None
            and (hub_win := eng.boss.window_id_map.get(hub_window_id)) is not None
        ):
            tm = eng._window_tm(hub_win)
        if tm is None:
            tm = eng._find_last_session_tm() or eng.boss.active_tab_manager
        if tm is None:
            raise ValueError("No Kitty OS window available for peek float.")
        return eng.hub.open_peek_in_tm(
            tm,
            hc_id,
            is_task=is_task,
            state=state,
            cwd=cwd,
            title=title,
        )

    def handle_hub_action(self, payload: dict[str, Any]) -> None:
        eng = self._engine
        action = payload.get("action")
        raw_hub_wid = payload.get("hub_window_id")
        hub_wid = int(raw_hub_wid) if raw_hub_wid is not None else None
        if action == "back":
            self.focus_last_session_or_hide_hub(hub_window_id=hub_wid)
            return
        if action == "peek_float" and payload.get("hc_id"):
            self.open_peek_float(
                str(payload["hc_id"]),
                is_task=bool(payload.get("is_task")),
                state=str(payload.get("state") or ""),
                cwd=str(payload.get("cwd") or "") or None,
                title=str(payload.get("title") or ""),
                hub_window_id=hub_wid,
            )
            return
        if action == "focus" and payload.get("window_id") is not None:
            eng.focus_window(int(payload["window_id"]))
            return
        if action == "open" and payload.get("session"):
            eng.open_session(parse_session_spec(str(payload["session"])))
            return
        if action == "new_pane" and payload.get("session"):
            raw_wid = payload.get("window_id")
            hide_hub = bool(payload.get("hide_hub", True))
            eng._spawn_in_session(
                parse_session_spec(str(payload["session"])),
                location=str(payload.get("location") or "tab"),
                window_id=int(raw_wid) if raw_wid is not None else None,
                cwd=str(payload.get("cwd") or "") or None,
                hide_hub=hide_hub,
                hub_window_id=hub_wid,
            )
            if not hide_hub:
                self.push_hub_snapshot()
            return
        if action == "rerun_task" and payload.get("line"):
            old_hc = str(payload.get("hc_id") or "")
            raw_sess = str(payload.get("session") or "")
            eng.run_task_in_session(
                str(payload["line"]),
                key=parse_session_spec(raw_sess) if raw_sess else None,
                machine=addr_machine(old_hc),
                cwd=str(payload.get("cwd") or "") or None,
                hide_hub=False,
                hub_window_id=hub_wid,
            )
            if old_hc:
                with suppress(*RECOVERABLE_ERRORS):
                    eng.remove_terminals([old_hc], hub_window_id=hub_wid)
            self.push_hub_snapshot()
            return
        if action == "attach" and payload.get("hc_id"):
            eng.attach_hc(
                str(payload["hc_id"]),
                session=str(payload.get("session") or ""),
                is_task=bool(payload.get("is_task")),
                cwd=str(payload.get("cwd") or "") or None,
                title=str(payload.get("title") or "") or None,
            )
            return

        migrated: tuple[Any, str] | None = None
        if action == "create" and payload.get("session"):
            key = parse_session_spec(str(payload["session"]))
            self.invalidate_detached_cache(key.machine)
            eng.create_session(key)
        elif action == "rm_terminal" and payload.get("hc_id"):
            migrated = eng.remove_terminals(
                [str(payload["hc_id"])], hub_window_id=hub_wid
            )
        elif action == "rm_terminals" and payload.get("hc_ids"):
            raw_ids = payload["hc_ids"]
            if not isinstance(raw_ids, list):
                raise ValueError("hc_ids must be a list.")
            hc_ids = [str(x) for x in raw_ids if x]
            if not hc_ids:
                raise ValueError("hc_ids cannot be empty.")
            migrated = eng.remove_terminals(hc_ids, hub_window_id=hub_wid)
        elif action == "rename" and payload.get("session") and payload.get("new_name"):
            key = parse_session_spec(str(payload["session"]))
            self.invalidate_detached_cache(key.machine)
            eng.rename_session(key, str(payload["new_name"]))
        elif action == "rm" and payload.get("session"):
            key = parse_session_spec(str(payload["session"]))
            self.invalidate_detached_cache(key.machine)
            migrated = eng.delete_session(key, hub_window_id=hub_wid)
        elif action == "add_machine" and payload.get("target"):
            eng.add_machine(
                str(payload["target"]),
                name=str(payload.get("name") or "") or None,
            )
        elif (
            action == "rename_machine"
            and payload.get("machine")
            and payload.get("new_name")
        ):
            eng.rename_machine(str(payload["machine"]), str(payload["new_name"]))
        elif action == "rm_machine" and payload.get("machine"):
            eng.remove_machine(str(payload["machine"]))
        else:
            raise ValueError(f"Unsupported hub-action: {action!r}")

        if migrated is not None:
            new_hub_win, view = migrated
            self.push_hub_snapshot(
                shown=True,
                view=view,
                target_wid=int(new_hub_win.id) if new_hub_win is not None else None,
            )
            return
        self.push_hub_snapshot()

    def collect_kitty_windows(
        self,
    ) -> tuple[set[str], dict[str, dict[str, Any]], dict[str, SessionSnapshot]]:
        eng = self._engine
        open_sessions: set[str] = set()
        win_by_hc_id: dict[str, dict[str, Any]] = {}
        open_snaps: dict[str, SessionSnapshot] = {}
        for tm in eng.boss.all_tab_managers:
            if tm in eng._detaching_tms:
                continue
            os_sess = ""
            for tab in tm.tabs:
                tab_title = str(tab.name or "")
                for win in tab:
                    if eng.is_float_window(win):
                        continue
                    key, hc_id = eng._ensure_window_bound(win)
                    hc_sess = key.display if key is not None else ""
                    os_sess = os_sess or hc_sess
                    if hc_id:
                        win_by_hc_id[hc_id] = {
                            "window_id": int(win.id),
                            "tab_title": tab_title,
                            "window_title": str(win.title or ""),
                            "session": hc_sess,
                        }
            if os_sess:
                open_sessions.add(os_sess)
                with suppress(AttributeError, RuntimeError):
                    open_snaps[os_sess] = eng._snapshot_tab_manager(tm)
        return open_sessions, win_by_hc_id, open_snaps

    def _get_detached_snaps(self, machine: str | None) -> dict[str, SessionSnapshot]:
        now = time.monotonic()
        cached = self._detached_snaps_cache.get(machine)
        if cached is not None and now - cached[0] < _DETACHED_SNAPS_TTL_SECONDS:
            return cached[1]
        try:
            snaps = self._engine.store.get_all_snapshots(on=machine)
        except RECOVERABLE_ERRORS:
            snaps = cached[1] if cached is not None else {}
        self._detached_snaps_cache[machine] = (now, snaps)
        return snaps

    def collect_session_tabs(
        self,
        open_snaps: dict[str, SessionSnapshot],
        hc_listing: dict[str, Any] | None,
    ) -> dict[str, list[TabInfo]]:
        terms_by_addr = listing_terms_by_addr(hc_listing)
        restorable_ids = {
            addr for addr, info in terms_by_addr.items() if term_is_restorable(info)
        }
        all_snaps: dict[str, SessionSnapshot] = dict(open_snaps)

        detached_machines: set[str | None] = set()
        for addr, info in terms_by_addr.items():
            if not term_is_restorable(info):
                continue
            if sname := term_session_name(addr, terms_by_addr):
                m = addr_machine(addr)
                disp = SessionKey(m, sname).display
                if disp not in all_snaps:
                    detached_machines.add(m)

        machine_states = listing_machine_states(hc_listing)
        for m in detached_machines:
            if m is not None and machine_states.get(m, "connected") != "connected":
                continue
            for name, snap in self._get_detached_snaps(m).items():
                disp = SessionKey(m, name).display
                if disp not in all_snaps:
                    all_snaps[disp] = snap

        result: dict[str, list[TabInfo]] = {}
        for sname, snap in all_snaps.items():
            active_idx = int(snap.get("active_tab_index") or 0)
            tabs: list[TabInfo] = []
            for idx, tab_snap in enumerate(snap.get("tabs") or ()):
                tab_info = tab_info_from_snap(
                    tab_snap,
                    active=(idx == active_idx),
                    live_hc_ids=restorable_ids if hc_listing is not None else None,
                )
                if tab_info is not None:
                    tabs.append(tab_info)
            if tabs:
                result[sname] = tabs
        return result

    def build_snapshot_from_listing(
        self,
        open_sessions: set[str],
        win_by_hc_id: dict[str, dict[str, Any]],
        hc_listing: dict[str, Any] | None,
        *,
        open_snaps: dict[str, SessionSnapshot] | None = None,
        error: str = "",
    ) -> StatusSnapshot:
        session_tabs = self.collect_session_tabs(open_snaps or {}, hc_listing)
        return build_status_snapshot(
            open_sessions,
            win_by_hc_id,
            hc_listing,
            session_tabs=session_tabs,
            error=error,
        )

    def broadcast_snapshot(
        self,
        snapshot: StatusSnapshot,
        *,
        shown: bool = False,
        view: str | None = None,
        target_wid: int | None = None,
        hub_sessions: dict[int, str] | None = None,
    ) -> None:
        with self._hub_state_lock:
            self._hub_last_snapshot = snapshot
            targets = list(self._ready_hub_wids)
        if not targets:
            return
        plain_frame: bytes | None = None
        for wid in targets:
            if shown and (target_wid is None or wid == target_wid):
                cur_sess = (hub_sessions or {}).get(wid, "")
                self._write_to_hub_window(
                    wid,
                    encode_hub_snapshot_dcs(
                        snapshot, shown=True, view=view, current_session=cur_sess
                    ),
                )
            else:
                if plain_frame is None:
                    plain_frame = encode_hub_snapshot_dcs(snapshot, shown=False)
                self._write_to_hub_window(wid, plain_frame)

    def on_hub_ready(self, hub_win: Any) -> None:
        hub_wid = int(hub_win.id)
        view = self._engine.hub.view_for_os_window(int(hub_win.os_window_id))
        with self._hub_state_lock:
            self._ready_hub_wids.add(hub_wid)
            cached = self._hub_last_snapshot
        self._send_shown(hub_wid, cached, view)

    def _reply_hub_action(
        self,
        hub_wid: int,
        req_id: int | None,
        error: str | None,
        *,
        machine: str | None = None,
    ) -> None:
        if req_id is None or self._engine._shutting_down:
            return
        self._write_to_hub_window(
            hub_wid, encode_hub_reply_dcs(req_id, error=error, machine=machine)
        )

    def _start_add_machine(
        self,
        hub_wid: int,
        req_id: int | None,
        target: str,
        *,
        name: str | None = None,
    ) -> None:
        eng = self._engine

        def _worker() -> None:
            err: str | None = None
            added_name: str | None = None
            try:
                res = eng.add_machine(target, name=name)
                added_name = str((res or {}).get("name") or name or "") or None
            except RECOVERABLE_ERRORS as exc:
                err = str(exc)
            except Exception as exc:
                log_kitty_error(f"herdr hub action 'add_machine' failed: {exc!r}")
                err = str(exc) or type(exc).__name__
            self._reply_hub_action(hub_wid, req_id, err, machine=added_name)
            if err is None and not eng._shutting_down:
                with self._hub_push_lock:
                    self._hub_immediate_push = True
                eng.subscriber.wake()

        threading.Thread(target=_worker, name="herdr-machine-add", daemon=True).start()
        eng._kick_gil_pump()

    def handle_hub_osc(self, hub_win: Any, payload: dict[str, Any]) -> None:
        action = payload.get("action")
        if action == "ready":
            self.on_hub_ready(hub_win)
            return
        hub_wid = int(hub_win.id)
        if action == "set_view" and payload.get("view"):
            self._engine.hub.set_view_for_os_window(
                int(hub_win.os_window_id), str(payload["view"])
            )
            return
        raw_id = payload.get("id")
        req_id = int(raw_id) if raw_id is not None else None
        if action == "add_machine" and payload.get("target"):
            self._start_add_machine(
                hub_wid,
                req_id,
                str(payload["target"]),
                name=str(payload.get("name") or "") or None,
            )
            return
        err: str | None = None
        try:
            self.handle_hub_action({**payload, "hub_window_id": hub_wid})
        except RECOVERABLE_ERRORS as exc:
            err = str(exc)
        except Exception as exc:
            log_kitty_error(f"herdr hub action {action!r} failed: {exc!r}")
            err = str(exc) or type(exc).__name__
        self._reply_hub_action(hub_wid, req_id, err)

    def schedule_hub_push(self) -> None:
        eng = self._engine
        if eng._shutting_down or self._hub_debounce_timer is not None:
            return

        def _fire(_timer_id: int | None) -> None:
            self._hub_debounce_timer = None
            if not eng._shutting_down:
                self.push_hub_snapshot()

        self._hub_debounce_timer = eng._schedule_timer(_HUB_DEBOUNCE_SECONDS, _fire)

    def push_hub_snapshot(
        self,
        *,
        shown: bool = False,
        view: str | None = None,
        target_wid: int | None = None,
        sync: bool = False,
    ) -> None:
        eng = self._engine
        if eng._shutting_down:
            return
        self._last_hub_push_at = time.monotonic()
        open_sessions, win_by_hc_id, open_snaps = self.collect_kitty_windows()
        hub_sessions = self._collect_hub_sessions()
        if sync:
            self._fetch_and_broadcast(
                open_sessions,
                win_by_hc_id,
                open_snaps,
                shown=shown,
                view=view,
                target_wid=target_wid,
                hub_sessions=hub_sessions,
            )
            return

        with self._hub_push_lock:
            if shown:
                self._hub_push_shown = True
                if target_wid is not None:
                    self._hub_push_target_wid = target_wid
            if view is not None:
                self._hub_push_view = normalize_hub_view(view)
            if self._hub_push_in_flight:
                self._hub_push_pending = True
                eng._kick_gil_pump()
                return
            self._hub_push_in_flight = True
            use_shown = self._hub_push_shown
            use_view = self._hub_push_view
            use_target_wid = self._hub_push_target_wid
            self._hub_push_shown = False
            self._hub_push_view = None
            self._hub_push_target_wid = None

        self._hub_push_executor.submit(
            self._hub_push_worker,
            open_sessions,
            win_by_hc_id,
            open_snaps,
            use_shown,
            use_view,
            use_target_wid,
            hub_sessions,
        )
        eng._kick_gil_pump()

    def _fetch_and_broadcast(
        self,
        open_sessions: set[str],
        win_by_hc_id: dict[str, dict[str, Any]],
        open_snaps: dict[str, SessionSnapshot],
        *,
        shown: bool,
        view: str | None = None,
        target_wid: int | None = None,
        hub_sessions: dict[int, str] | None = None,
    ) -> None:
        hc_listing: dict[str, Any] | None = None
        err = ""
        try:
            hc_listing = self._engine.client.terminal_list(include_finished=True)
        except RECOVERABLE_ERRORS as exc:
            err = f"hc: {exc}"
        snap = self.build_snapshot_from_listing(
            open_sessions,
            win_by_hc_id,
            hc_listing,
            open_snaps=open_snaps,
            error=err,
        )
        self.broadcast_snapshot(
            snap,
            shown=shown,
            view=view,
            target_wid=target_wid,
            hub_sessions=hub_sessions,
        )

    def _hub_push_worker(
        self,
        open_sessions: set[str],
        win_by_hc_id: dict[str, dict[str, Any]],
        open_snaps: dict[str, SessionSnapshot],
        shown: bool,
        view: str | None,
        target_wid: int | None,
        hub_sessions: dict[int, str] | None = None,
    ) -> None:
        try:
            self._fetch_and_broadcast(
                open_sessions,
                win_by_hc_id,
                open_snaps,
                shown=shown,
                view=view,
                target_wid=target_wid,
                hub_sessions=hub_sessions,
            )
        finally:
            retrigger = False
            with self._hub_push_lock:
                self._hub_push_in_flight = False
                if self._hub_push_pending and not self._engine._shutting_down:
                    self._hub_push_pending = False
                    self._hub_immediate_push = True
                    retrigger = True
            if retrigger:
                self._engine.subscriber.wake()

    def shutdown(self) -> None:
        self._engine._cancel_timer(self._hub_debounce_timer)
        self._hub_debounce_timer = None
        self._hub_push_executor.shutdown(wait=False)
