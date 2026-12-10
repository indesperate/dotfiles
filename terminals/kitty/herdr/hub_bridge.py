from __future__ import annotations

import time
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from .common import (
    RECOVERABLE_ERRORS,
    SESSIONS_DOC,
    SessionKey,
    SessionSnapshot,
    StatusSnapshot,
    TabInfo,
    addr_machine,
    cancel_kitty_timer,
    encode_hub_hidden_dcs,
    encode_hub_reply_dcs,
    encode_hub_snapshot_dcs,
    listing_machine_states,
    listing_terms_by_addr,
    log_kitty_error,
    normalize_hub_view,
    parse_session_spec,
    schedule_kitty_timer,
    tab_info_from_snap,
    term_is_restorable,
    term_session_name,
    validate_machine_name,
)
from .snapshot import build_status_snapshot, snapshot_counts
from .transport import FlowHandle, FramedTransport, Rpc, RpcFlow

if TYPE_CHECKING:
    from collections.abc import Callable

    from .hub import HubWindowManager
    from .rpc import HerdrClient
    from .sessions import SessionManager
    from .store import WorkspaceStore
    from .windows import WindowRegistry

_HUB_DEBOUNCE_SECONDS = 0.05
_DETACHED_SNAPS_TTL_SECONDS = 10.0


class HubBridge:
    """Handles Hub IPC, snapshot pushing, Peek Float launching, and Hub actions."""

    def __init__(
        self,
        windows: WindowRegistry,
        hub: HubWindowManager,
        transport: FramedTransport,
        client: HerdrClient,
        store: WorkspaceStore,
        sessions: SessionManager,
        *,
        on_bar_dirty: Callable[[Any], None],
        on_snapshot_counts: Callable[[tuple[int, int, int, int]], None],
        is_shutting_down: Callable[[], bool],
    ) -> None:
        self._windows = windows
        self._hub = hub
        self._transport = transport
        self._client = client
        self._store = store
        self._sessions = sessions
        self._on_bar_dirty = on_bar_dirty
        self._on_snapshot_counts = on_snapshot_counts
        self._is_shutting_down = is_shutting_down
        self._hub_debounce_timer: int | None = None
        self._last_hub_push_at = 0.0
        self._ready_hub_wids: set[int] = set()
        self._hub_last_snapshot: StatusSnapshot | None = None
        self._detached_snaps_cache: dict[
            str | None, tuple[float, dict[str, SessionSnapshot]]
        ] = {}
        self._hub_push_in_flight = False
        self._hub_push_pending = False
        self._hub_push_shown = False
        self._hub_push_view: str | None = None
        self._hub_push_target_wid: int | None = None
        self._hub_push_handle: FlowHandle[None] | None = None

    @property
    def last_push_at(self) -> float:
        return self._last_hub_push_at

    def is_push_in_flight(self) -> bool:
        return self._hub_push_in_flight

    def has_cached_snapshot(self) -> bool:
        return self._hub_last_snapshot is not None

    def discard_ready_wid(self, wid: int) -> None:
        self._ready_hub_wids.discard(wid)

    def invalidate_detached_cache(self, machine: str | None) -> None:
        self._detached_snaps_cache.pop(machine, None)

    def invalidate_all_detached_caches(self) -> None:
        self._detached_snaps_cache.clear()

    def on_doc_changed(self, doc_name: str, machine: str | None) -> None:
        if doc_name == SESSIONS_DOC:
            self.invalidate_detached_cache(machine)

    def _write_to_hub_window(self, wid: int, data: bytes) -> bool:
        ok = bool(self._windows.boss.child_monitor.needs_write(wid, data))
        if not ok:
            self._ready_hub_wids.discard(wid)
        return ok

    def _hub_session_for_wid(self, hub_wid: int | None) -> str:
        if hub_wid is None:
            return ""
        win = self._windows.boss.window_id_map.get(hub_wid)
        tm = self._windows.window_tm(win) if win is not None else None
        key = self._windows.tm_session_key(tm) if tm is not None else None
        return key.display if key is not None else ""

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
        self._transport.kick()
        hub_wid = int(hub_win.id)
        is_ready = hub_wid in self._ready_hub_wids
        cached = self._hub_last_snapshot
        if not is_ready or not needs_shown:
            # Still booting (on_hub_ready sends shown=True) or already visible on this view.
            self.push_hub_snapshot()
            return
        self._send_shown(hub_wid, cached, view)

    def notify_hub_hidden(self, hub_win: Any) -> None:
        if self._is_shutting_down() or hub_win is None:
            return
        hub_wid = int(hub_win.id)
        if hub_wid in self._ready_hub_wids:
            self._write_to_hub_window(hub_wid, encode_hub_hidden_dcs())
        if (tm := self._windows.window_tm(hub_win)) is not None:
            self._on_bar_dirty(tm)

    def focus_last_session_or_hide_hub(
        self, *, hub_window_id: int | None = None
    ) -> None:
        if hub_window_id is not None:
            win = self._windows.boss.window_id_map.get(hub_window_id)
            if win is not None and self._hub.hide_in_os_window(int(win.os_window_id)):
                return
        if self._hub.hide_all_floats():
            return
        if (os_wid := self._windows.find_last_session_os_window_id()) is not None:
            self._hub.focus_session_and_hide_hub(os_wid)

    def toggle_hub(
        self,
        *,
        toggle: bool = False,
        view: str | None = None,
        source_window_id: int | None = None,
    ) -> None:
        _src_win, src_tm = self._windows.resolve_source(source_window_id)
        target_tm = (
            src_tm
            if src_tm is not None and self._windows.tm_session_key(src_tm) is not None
            else (
                self._windows.find_last_session_tm()
                or src_tm
                or self._windows.boss.active_tab_manager
            )
        )
        if target_tm is None:
            return
        os_wid = int(target_tm.os_window_id)
        target_view = (
            normalize_hub_view(view)
            if view is not None
            else self._hub.view_for_os_window(os_wid)
        )
        if toggle and self._hub.is_hub_focused_in_tm(target_tm, view=target_view):
            self._hub.hide_in_os_window(os_wid)
            return
        if self._windows.tm_session_key(target_tm) is not None:
            self._windows.note_last_session_os_window(os_wid)
        win, needs_shown = self._hub.show_in_tm(target_tm, view=target_view)
        if win is not None:
            self.notify_hub_shown(win, needs_shown=needs_shown, view=target_view)
            self._on_bar_dirty(target_tm)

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
        tm = None
        if (
            hub_window_id is not None
            and (hub_win := self._windows.boss.window_id_map.get(hub_window_id))
            is not None
        ):
            tm = self._windows.window_tm(hub_win)
        if tm is None:
            tm = (
                self._windows.find_last_session_tm()
                or self._windows.boss.active_tab_manager
            )
        if tm is None:
            raise ValueError("No Kitty OS window available for peek float.")
        return self._hub.open_peek_in_tm(
            tm,
            hc_id,
            is_task=is_task,
            state=state,
            cwd=cwd,
            title=title,
        )

    def handle_hub_action(self, payload: dict[str, Any]) -> None:
        sessions = self._sessions
        action = payload.get("action")
        raw_hub_wid = payload.get("hub_window_id")
        hub_wid = int(raw_hub_wid) if raw_hub_wid is not None else None
        if action == "back":
            self.focus_last_session_or_hide_hub(hub_window_id=hub_wid)
            return
        if action == "focus" and payload.get("window_id") is not None:
            sessions.focus_window(int(payload["window_id"]))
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
        if action == "open" and payload.get("session"):
            self._hub.hide_all_floats()
            sessions.open_session(parse_session_spec(str(payload["session"])))
            return
        if action == "attach" and payload.get("hc_id"):
            self._hub.hide_all_floats()
            sessions.attach_hc(
                str(payload["hc_id"]),
                session=str(payload.get("session") or ""),
                is_task=bool(payload.get("is_task")),
                cwd=str(payload.get("cwd") or "") or None,
                title=str(payload.get("title") or "") or None,
            )
            return

        migrated: tuple[Any, str] | None = None
        if action == "new_pane" and payload.get("session"):
            raw_wid = payload.get("window_id")
            sessions.spawn_in_session(
                parse_session_spec(str(payload["session"])),
                location=str(payload.get("location") or "tab"),
                window_id=int(raw_wid) if raw_wid is not None else None,
                cwd=str(payload.get("cwd") or "") or None,
                hub_window_id=hub_wid,
            )
        elif action == "rerun_task" and payload.get("line"):
            old_hc = str(payload.get("hc_id") or "")
            raw_sess = str(payload.get("session") or "")
            sessions.run_task_in_session(
                str(payload["line"]),
                key=parse_session_spec(raw_sess) if raw_sess else None,
                machine=addr_machine(old_hc),
                cwd=str(payload.get("cwd") or "") or None,
                hub_window_id=hub_wid,
            )
            if old_hc:
                with suppress(*RECOVERABLE_ERRORS):
                    migrated = sessions.remove_terminals(
                        [old_hc], hub_window_id=hub_wid
                    )
        elif action == "create" and payload.get("session"):
            sessions.create_session(parse_session_spec(str(payload["session"])))
        elif action == "rm_terminal" and payload.get("hc_id"):
            migrated = sessions.remove_terminals(
                [str(payload["hc_id"])], hub_window_id=hub_wid
            )
        elif action == "rm_terminals" and payload.get("hc_ids"):
            raw_ids = payload["hc_ids"]
            if not isinstance(raw_ids, list):
                raise ValueError("hc_ids must be a list.")
            hc_ids = [str(x) for x in raw_ids if x]
            if not hc_ids:
                raise ValueError("hc_ids cannot be empty.")
            migrated = sessions.remove_terminals(hc_ids, hub_window_id=hub_wid)
        elif action == "rename" and payload.get("session") and payload.get("new_name"):
            sessions.rename_session(
                parse_session_spec(str(payload["session"])), str(payload["new_name"])
            )
        elif action == "rm" and payload.get("session"):
            migrated = sessions.delete_session(
                parse_session_spec(str(payload["session"])), hub_window_id=hub_wid
            )
        elif (
            action == "rename_machine"
            and payload.get("machine")
            and payload.get("new_name")
        ):
            sessions.rename_machine(str(payload["machine"]), str(payload["new_name"]))
        elif action == "rm_machine" and payload.get("machine"):
            sessions.remove_machine(str(payload["machine"]))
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
        windows = self._windows
        open_sessions: set[str] = set()
        win_by_hc_id: dict[str, dict[str, Any]] = {}
        open_snaps: dict[str, SessionSnapshot] = {}
        for tm in windows.boss.all_tab_managers:
            if windows.is_detaching(tm):
                continue
            os_sess = ""
            for tab in tm.tabs:
                tab_title = str(tab.name or "")
                for win in tab:
                    if self._hub.is_float_window(win):
                        continue
                    key, hc_id = windows.ensure_bound(win)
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
                    open_snaps[os_sess] = windows.snapshot_tab_manager(tm)
        return open_sessions, win_by_hc_id, open_snaps

    def _get_detached_snaps_flow(
        self, machine: str | None
    ) -> RpcFlow[dict[str, SessionSnapshot]]:
        now = time.monotonic()
        cached = self._detached_snaps_cache.get(machine)
        if cached is not None and (
            machine is None or now - cached[0] < _DETACHED_SNAPS_TTL_SECONDS
        ):
            return cached[1]
        try:
            snaps = yield from self._store.get_all_snapshots_flow(on=machine)
        except RECOVERABLE_ERRORS:
            return cached[1] if cached is not None else {}
        self._detached_snaps_cache[machine] = (time.monotonic(), snaps)
        return snaps

    def _collect_session_tabs_flow(
        self,
        open_snaps: dict[str, SessionSnapshot],
        hc_listing: dict[str, Any] | None,
    ) -> RpcFlow[dict[str, list[TabInfo]]]:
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
            snaps = yield from self._get_detached_snaps_flow(m)
            for name, snap in snaps.items():
                disp = SessionKey(m, name).display
                if disp not in all_snaps:
                    all_snaps[disp] = snap

        result: dict[str, list[TabInfo]] = {}
        for sname, snap in all_snaps.items():
            tabs: list[TabInfo] = []
            for tab_snap in snap.get("tabs") or ():
                tab_info = tab_info_from_snap(
                    tab_snap,
                    live_hc_ids=restorable_ids if hc_listing is not None else None,
                )
                if tab_info is not None:
                    tabs.append(tab_info)
            if tabs:
                result[sname] = tabs
        return result

    def broadcast_snapshot(
        self,
        snapshot: StatusSnapshot,
        *,
        shown: bool = False,
        view: str | None = None,
        target_wid: int | None = None,
    ) -> None:
        self._hub_last_snapshot = snapshot
        targets = list(self._ready_hub_wids)
        self._on_snapshot_counts(snapshot_counts(snapshot))
        if not targets:
            return
        plain_frame: bytes | None = None
        for wid in targets:
            is_shown_target = shown and (target_wid is None or wid == target_wid)
            if not is_shown_target:
                win = self._windows.boss.window_id_map.get(wid)
                if win is not None and not self._hub.is_float_visible(win):
                    continue
            if is_shown_target:
                self._write_to_hub_window(
                    wid,
                    encode_hub_snapshot_dcs(
                        snapshot,
                        shown=True,
                        view=view,
                        current_session=self._hub_session_for_wid(wid),
                    ),
                )
            else:
                if plain_frame is None:
                    plain_frame = encode_hub_snapshot_dcs(snapshot, shown=False)
                self._write_to_hub_window(wid, plain_frame)

    def on_hub_ready(self, hub_win: Any) -> None:
        hub_wid = int(hub_win.id)
        view = self._hub.view_for_os_window(int(hub_win.os_window_id))
        self._ready_hub_wids.add(hub_wid)
        self._send_shown(hub_wid, self._hub_last_snapshot, view)

    def _reply_hub_action(
        self,
        hub_wid: int,
        req_id: int | None,
        error: str | None,
        *,
        machine: str | None = None,
    ) -> None:
        if req_id is None or self._is_shutting_down():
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
        try:
            clean_target = target.strip()
            if not clean_target:
                raise ValueError("SSH target cannot be empty.")
            clean_name = validate_machine_name(name) if name else None
        except RECOVERABLE_ERRORS as exc:
            self._reply_hub_action(hub_wid, req_id, str(exc))
            return

        def _on_reply(res: Any) -> None:
            if self._is_shutting_down():
                return
            added = str((res or {}).get("name") or clean_name or "") or None
            if added:
                self.invalidate_detached_cache(added)
            self._reply_hub_action(hub_wid, req_id, None, machine=added)
            self.push_hub_snapshot()

        def _on_error(exc: Exception) -> None:
            if self._is_shutting_down():
                return
            if not isinstance(exc, RECOVERABLE_ERRORS):
                log_kitty_error(f"herdr hub action 'add_machine' failed: {exc!r}")
            err = str(exc) or type(exc).__name__
            self._reply_hub_action(hub_wid, req_id, err)

        try:
            self._client.machine_add_async(
                clean_target,
                name=clean_name,
                on_reply=_on_reply,
                on_error=_on_error,
            )
        except RECOVERABLE_ERRORS as exc:
            self._reply_hub_action(hub_wid, req_id, str(exc))

    def handle_hub_osc(self, hub_win: Any, payload: dict[str, Any]) -> None:
        action = payload.get("action")
        if action == "ready":
            self.on_hub_ready(hub_win)
            return
        hub_wid = int(hub_win.id)
        if action == "set_view" and payload.get("view"):
            self._hub.set_view_for_os_window(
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
        except Exception as exc:  # noqa: BLE001 — always reply to Hub TUI
            log_kitty_error(f"herdr hub action {action!r} failed: {exc!r}")
            err = str(exc) or type(exc).__name__
        if req_id is None:
            if err is not None:
                self._windows.boss.show_error(f"herdr-core ({action})", err)
            return
        self._reply_hub_action(hub_wid, req_id, err)

    def schedule_hub_push(self) -> None:
        if self._is_shutting_down() or self._hub_debounce_timer is not None:
            return

        def _fire(_timer_id: int | None) -> None:
            self._hub_debounce_timer = None
            if not self._is_shutting_down():
                self.push_hub_snapshot()

        self._hub_debounce_timer = schedule_kitty_timer(_HUB_DEBOUNCE_SECONDS, _fire)

    def push_hub_snapshot(
        self,
        *,
        shown: bool = False,
        view: str | None = None,
        target_wid: int | None = None,
    ) -> None:
        if self._is_shutting_down():
            return
        if shown:
            self._hub_push_shown = True
            if target_wid is not None:
                self._hub_push_target_wid = target_wid
        if view is not None:
            self._hub_push_view = normalize_hub_view(view)
        if self._hub_push_in_flight:
            self._hub_push_pending = True
            return

        self._hub_push_in_flight = True
        use_shown = self._hub_push_shown
        use_view = self._hub_push_view
        use_target_wid = self._hub_push_target_wid
        self._hub_push_shown = False
        self._hub_push_view = None
        self._hub_push_target_wid = None
        self._last_hub_push_at = time.monotonic()

        def _finish() -> None:
            self._hub_push_handle = None
            self._hub_push_in_flight = False
            if self._hub_push_pending and not self._is_shutting_down():
                self._hub_push_pending = False
                self.push_hub_snapshot()

        def _on_error(exc: Exception) -> None:
            log_kitty_error(f"herdr hub push failed: {exc!r}")
            _finish()

        handle = self._client.spawn(
            self._hub_push_flow(use_shown, use_view, use_target_wid),
            on_done=lambda _res: _finish(),
            on_error=_on_error,
        )
        if not handle.done:
            self._hub_push_handle = handle

    def _hub_push_flow(
        self,
        shown: bool,
        view: str | None,
        target_wid: int | None,
    ) -> RpcFlow[None]:
        hc_listing: dict[str, Any] | None = None
        err = ""
        try:
            hc_listing = yield Rpc("terminal.list", {"all": True})
        except RECOVERABLE_ERRORS as exc:
            err = f"hc: {exc}"
        if self._is_shutting_down():
            return
        open_sessions, win_by_hc_id, open_snaps = self.collect_kitty_windows()
        session_tabs = yield from self._collect_session_tabs_flow(
            open_snaps, hc_listing
        )
        if self._is_shutting_down():
            return
        snap = build_status_snapshot(
            open_sessions,
            win_by_hc_id,
            hc_listing,
            session_tabs=session_tabs,
            error=err,
        )
        self.broadcast_snapshot(snap, shown=shown, view=view, target_wid=target_wid)

    def shutdown(self) -> None:
        cancel_kitty_timer(self._hub_debounce_timer)
        self._hub_debounce_timer = None
        if self._hub_push_handle is not None:
            self._hub_push_handle.cancel()
            self._hub_push_handle = None
        self._hub_push_in_flight = False
        self._hub_push_pending = False
