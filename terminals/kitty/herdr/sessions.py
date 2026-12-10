from __future__ import annotations

import secrets
import time
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from .common import (
    LABEL_KITTY_SESSION,
    RECOVERABLE_ERRORS,
    USER_VAR_HC_ID,
    USER_VAR_HC_SESSION,
    SessionKey,
    SessionSnapshot,
    TabSnap,
    addr_machine,
    iter_tm_windows,
    make_attach_exec_prefix,
    make_initial_snapshot,
    make_single_tab_snap,
    parse_session_spec,
    random_session_name,
    session_restorable_terms,
    term_label_session,
    term_window_titles,
    validate_machine_name,
    validate_session_name,
)
from .layout import (
    build_or_create_session,
    pick_recent_detached_session,
    single_shell_pane_for_session,
)
from .rpc import find_hc_binary

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from .hub import HubHostController, HubWindowManager
    from .recovery import RecoveryManager
    from .rpc import HerdrClient
    from .store import WorkspaceStore
    from .windows import WindowRegistry


class SessionManager:
    """Coordinates session, pane, task, machine, and startup-restore operations."""

    def __init__(
        self,
        windows: WindowRegistry,
        client: HerdrClient,
        store: WorkspaceStore,
        hub: HubWindowManager,
        hub_host: HubHostController,
        recovery: RecoveryManager,
        *,
        on_bar_dirty: Callable[[Any], None] | None = None,
        on_detached_cache_invalidate: Callable[[str | None], None] | None = None,
    ) -> None:
        self._windows = windows
        self._client = client
        self._store = store
        self._hub = hub
        self._hub_host = hub_host
        self._recovery = recovery
        self._on_bar_dirty = on_bar_dirty
        self._on_detached_cache_invalidate = on_detached_cache_invalidate
        self._startup_session_claimed = False
        self._pending_startup_restore: tuple[int, SessionKey] | None = None

    def _notify_bar(self, tm: Any) -> None:
        if self._on_bar_dirty is not None:
            self._on_bar_dirty(tm)

    def _invalidate_detached(self, machine: str | None) -> None:
        if self._on_detached_cache_invalidate is not None:
            self._on_detached_cache_invalidate(machine)

    # --- Startup restore ---

    def claim_startup_attach(self, window_id: int) -> list[str] | None:
        if self._startup_session_claimed or self._windows.boss.os_window_map:
            return None
        self._startup_session_claimed = True
        picked = pick_recent_detached_session(self._store)
        if picked is None:
            return None
        key, snapshot, terms_by_addr = picked
        if (
            single := single_shell_pane_for_session(key, snapshot, terms_by_addr)
        ) is not None:
            addr, term = single
            default_title, initial_title = term_window_titles(
                term, fallback=key.display
            )
            self._windows.register_pending_tag(
                window_id,
                key,
                addr,
                is_os_window=True,
                default_title=default_title,
                initial_title=initial_title,
            )
            return make_attach_exec_prefix(find_hc_binary(), addr)
        self._pending_startup_restore = (window_id, key)
        return ["/bin/sh", "-c", 'sleep 5; exec "$@"', "herdr-boot"]

    def restore_pending_startup(self) -> None:
        if self._pending_startup_restore is None:
            return
        placeholder_wid, key = self._pending_startup_restore
        self._pending_startup_restore = None
        try:
            self._restore_startup_session(placeholder_wid, key)
        except RECOVERABLE_ERRORS as exc:
            self._windows.boss.show_error(
                f"herdr-core (restore {key.display})", str(exc)
            )

    def _restore_startup_session(self, placeholder_wid: int, key: SessionKey) -> None:
        boss = self._windows.boss
        placeholder_win = boss.window_id_map.get(placeholder_wid)
        tm = (
            self._windows.window_tm(placeholder_win)
            if placeholder_win is not None
            else None
        )
        if placeholder_win is None or tm is None:
            self.open_session(key, hide_hub=False)
            return
        pane_titles: dict[str, tuple[str, str]] = {}
        session = build_or_create_session(
            self._store,
            key,
            pane_titles=pane_titles,
        )
        tm.add_tabs_from_session(session)
        self._windows.apply_session_titles(tm, key, pane_titles)
        self._windows.note_last_session_os_window(int(tm.os_window_id))
        boss.mark_window_for_close(placeholder_win)

    # --- Session & pane operations ---

    def pick_new_session_key(self, machine: str | None) -> SessionKey:
        used: set[str] = {
            k.name for k in self._windows.open_session_keys() if k.machine == machine
        }
        with suppress(*RECOVERABLE_ERRORS):
            for addr, term in self._client.terminals_by_addr().items():
                if addr_machine(addr) == machine and (
                    sname := term_label_session(term)
                ):
                    used.add(sname)
        for _ in range(32):
            cand = random_session_name()
            if cand not in used:
                return SessionKey(machine, cand)
        return SessionKey(machine, f"{random_session_name()}-{secrets.token_hex(2)}")

    def create_session(self, key: SessionKey) -> str:
        if key in self._windows.open_session_keys():
            raise ValueError(f"Session {key.display!r} already exists.")
        all_terms = self._client.terminals_by_addr()
        if session_restorable_terms(key, all_terms):
            raise ValueError(f"Session {key.display!r} already exists.")
        created = self._client.terminal_run(
            on=key.machine,
            labels={LABEL_KITTY_SESSION: key.name},
            keep=True,
            rm=True,
        )
        addr = str(created["address"])
        snap = make_initial_snapshot(addr, updated_ms=int(time.time() * 1000))
        self._recovery.cancel_pending_saves((key,))
        self._store.save_snapshot(key, snap, touch=True)
        self._invalidate_detached(key.machine)
        return addr

    def open_session(self, key: SessionKey, *, hide_hub: bool = True) -> int:
        existing_tm = self._windows.find_open_session_tm(key)
        if existing_tm is not None:
            os_wid = int(existing_tm.os_window_id)
            self._windows.note_last_session_os_window(os_wid)
            if hide_hub:
                self._hub.focus_session_and_hide_hub(os_wid)
            return os_wid

        pane_titles: dict[str, tuple[str, str]] = {}
        session = build_or_create_session(
            self._store,
            key,
            pane_titles=pane_titles,
        )
        boss = self._windows.boss
        os_window_id = int(boss.add_os_window(session))
        if (tm := boss.os_window_map.get(os_window_id)) is not None:
            self._windows.apply_session_titles(tm, key, pane_titles)
            self._hub.ensure_bar_in_tm(tm)
            self._notify_bar(tm)
        self._windows.note_last_session_os_window(os_window_id)
        if hide_hub:
            self._hub.focus_session_and_hide_hub(os_window_id)
        return os_window_id

    def focus_window(self, window_id: int) -> None:
        self._hub.close_all_peeks()
        self._hub.hide_all_floats()
        boss = self._windows.boss
        os_wid = boss.set_active_window(window_id, switch_os_window_if_needed=False)
        if os_wid is not None:
            self._windows.note_last_session_os_window(int(os_wid))
            boss.focus_os_window(int(os_wid))

    def _pick_session_for_machine(self, machine: str | None) -> SessionKey:
        for _, key in self._windows.iter_session_tms():
            if key.machine == machine:
                return key
        return self.pick_new_session_key(machine)

    def _ensure_open_session_tm(self, key: SessionKey) -> Any:
        tm = self._windows.find_open_session_tm(key)
        if tm is None:
            self.open_session(key, hide_hub=False)
            tm = self._windows.find_open_session_tm(key)
        return tm

    def attach_hc(
        self,
        hc_id: str,
        *,
        session: str = "",
        is_task: bool = False,
        cwd: str | None = None,
        title: str | None = None,
    ) -> None:
        if session:
            key = parse_session_spec(session)
        else:
            key = self._pick_session_for_machine(addr_machine(hc_id))
            with suppress(*RECOVERABLE_ERRORS):
                self._client.terminal_label_async(
                    hc_id,
                    {LABEL_KITTY_SESSION: key.name},
                    on_error=lambda _exc: None,
                )

        tm = self._ensure_open_session_tm(key)
        if tm is None:
            return
        for w in iter_tm_windows(tm):
            if self._windows.hc_id(w) == hc_id:
                self.focus_window(int(w.id))
                return
        new_win = self._recovery.reattach_pane_in_tm(
            tm, key, hc_id, is_task=is_task, cwd=cwd, title=title
        )
        if new_win is not None:
            self.focus_window(int(new_win.id))
        else:
            os_wid = int(tm.os_window_id)
            self._windows.note_last_session_os_window(os_wid)
            self._hub.focus_session_and_hide_hub(os_wid)

    def _spawn_detached_tab(
        self,
        key: SessionKey,
        *,
        line: str | None = None,
        cwd: str | None = None,
    ) -> str:
        is_task = line is not None
        created = self._client.terminal_run(
            on=key.machine,
            line=line,
            cwd=cwd,
            labels={LABEL_KITTY_SESSION: key.name},
            keep=not is_task,
            rm=not is_task,
        )
        addr = str(created["address"])
        new_tab = make_single_tab_snap(addr, title=line[:40] if line else "")
        existing = self._store.get_snapshot(key)
        tabs: list[TabSnap] = list(existing["tabs"]) if existing is not None else []
        if not tabs:
            all_terms = self._client.terminals_by_addr()
            prior = sorted(
                a for a, _ in session_restorable_terms(key, all_terms) if a != addr
            )
            if prior:
                tabs.append(
                    {
                        "title": "",
                        "layout": "splits",
                        "enabled_layouts": ["splits", "stack"],
                        "layout_state": None,
                        "active_hc_id": prior[0],
                        "windows": [{"hc_id": a, "kitty_window_id": 0} for a in prior],
                    }
                )
        tabs.append(new_tab)
        updated: SessionSnapshot = {
            "active_tab_index": len(tabs) - 1,
            "tabs": tabs,
            "updated_ms": int(time.time() * 1000),
        }
        self._recovery.cancel_pending_saves((key,))
        self._store.save_snapshot(key, updated, touch=True)
        self._invalidate_detached(key.machine)
        return addr

    def spawn_in_session(
        self,
        key: SessionKey,
        *,
        line: str | None = None,
        location: str = "tab",
        window_id: int | None = None,
        cwd: str | None = None,
        hub_window_id: int | None = None,
    ) -> Any:
        if location not in ("tab", "split", "vsplit", "hsplit"):
            raise ValueError(f"Unsupported pane location: {location!r}")
        tm = self._windows.find_open_session_tm(key)
        if tm is None:
            if location == "tab":
                return self._spawn_detached_tab(key, line=line, cwd=cwd)
            tm = self._ensure_open_session_tm(key)
            if tm is None:
                return None
        hub_win, hub_tm = self._hub_host.resolve_visible_hub(hub_window_id)
        prev_tab = hub_tm.active_tab if (hub_tm is not None and hub_tm is tm) else None
        src_win = self._windows.anchor_window_in_tm(tm, window_id)
        eff_cwd = (
            self._windows.resolve_cwd(
                src_win, target_machine=key.machine, fallback_cwd=cwd
            )
            or cwd
        )
        is_task = line is not None
        created = self._client.terminal_run(
            on=key.machine,
            line=line,
            cwd=eff_cwd,
            labels={LABEL_KITTY_SESSION: key.name},
            size=self._windows.screen_size(src_win),
            keep=not is_task,
            rm=not is_task,
        )
        created_addr = str(created["address"])
        boss = self._windows.boss
        with self._hub_host.keep_open():
            try:
                new_win = self._windows.launch_hc_window(
                    key,
                    created_addr,
                    is_task=is_task,
                    cwd=eff_cwd,
                    location=location,
                    src_win=src_win,
                    title=line[:40] if line else None,
                    term=created,
                    keep_focus=True,
                )
            except Exception:
                with suppress(*RECOVERABLE_ERRORS):
                    self._client.terminal_kill(created_addr)
                raise
            if new_win is not None:
                if tm is not hub_tm:
                    boss.set_active_window(new_win.id, switch_os_window_if_needed=False)
                self._recovery.schedule_autosave(tm, key_hint=key, reset=True)
            if hub_win is not None and hub_tm is not None:
                if (
                    prev_tab is not None
                    and prev_tab in hub_tm.tabs
                    and hub_tm.active_tab is not prev_tab
                ):
                    hub_tm.set_active_tab(prev_tab)
                    hub_tm.sync_os_window_docks()
                boss.set_active_window(hub_win.id, switch_os_window_if_needed=False)
                self._hub_host.pin(int(hub_tm.os_window_id), int(hub_win.id))
        return new_win

    def run_task_in_session(
        self,
        line: str,
        *,
        key: SessionKey | None = None,
        machine: str | None = None,
        cwd: str | None = None,
        hub_window_id: int | None = None,
    ) -> Any:
        cmd_line = line.strip()
        if not cmd_line:
            raise ValueError("Command cannot be empty.")
        return self.spawn_in_session(
            key or self._pick_session_for_machine(machine),
            line=cmd_line,
            cwd=cwd,
            hub_window_id=hub_window_id,
        )

    def remove_terminals(
        self, hc_ids: Sequence[str], *, hub_window_id: int | None = None
    ) -> tuple[Any, str] | None:
        unique_ids = list(dict.fromkeys(h for h in hc_ids if h))
        if not unique_ids:
            return None
        boss = self._windows.boss
        target_set = set(unique_ids)
        to_close: list[tuple[int, Any]] = []
        closed_wids: set[int] = set()
        closed_by_tm: dict[int, set[int]] = {}
        affected_tms: dict[int, tuple[Any, SessionKey]] = {}
        for tm in boss.all_tab_managers:
            if self._windows.is_detaching(tm):
                continue
            tm_key = self._windows.tm_session_key(tm)
            os_wid = int(tm.os_window_id)
            for w in list(iter_tm_windows(tm)):
                if self._hub.is_float_window(w):
                    continue
                if self._windows.hc_id(w) in target_set:
                    wid = int(w.id)
                    to_close.append((os_wid, w))
                    closed_wids.add(wid)
                    closed_by_tm.setdefault(os_wid, set()).add(wid)
                    if tm_key is not None:
                        affected_tms[os_wid] = (tm, tm_key)

        remaining_by_tm = {
            os_wid: self._windows.has_surviving_hc_window(
                iter_tm_windows(tm), closed_wids
            )
            for os_wid, (tm, _) in affected_tms.items()
        }

        hub_win, hub_tm = self._hub_host.resolve_visible_hub(hub_window_id)
        replacement: tuple[Any, str] | None = None
        if (
            hub_tm is not None
            and (hub_os_wid := int(hub_tm.os_window_id)) in affected_tms
        ):
            if not remaining_by_tm[hub_os_wid]:
                replacement = self._hub_host.prepare_host_replacement(
                    hub_tm,
                    affected_tms[hub_os_wid][1],
                    hub_window_id=hub_window_id,
                    block_msg="Cannot close the last pane of the only remaining session",
                    open_session=lambda k: self.open_session(k, hide_hub=False),
                )
            elif hub_win is not None:
                self._hub_host.switch_away_from_dying_tab(hub_tm, hub_win, closed_wids)
                self._hub_host.pin(
                    hub_os_wid, int(hub_win.id), closed_by_tm.get(hub_os_wid)
                )

        migrated = (
            self._hub_host.migrate_to_tm(replacement[0], view=replacement[1])
            if replacement is not None
            else None
        )

        closing_os_wids: set[int] = set()
        for os_wid, (tm, key) in affected_tms.items():
            if not remaining_by_tm[os_wid]:
                closing_os_wids.add(os_wid)
                self._windows.mark_detaching(tm)
                self._recovery.cancel_autosave_timer(tm)
                self._recovery.clear_session_recovery(key)
                self._windows.forget_os_window(os_wid)
                with suppress(*RECOVERABLE_ERRORS):
                    self._recovery.drop_snapshot_sync(key)
                boss.mark_os_window_for_close(tm.os_window_id)
        for os_wid, w in to_close:
            if os_wid not in closing_os_wids:
                boss.mark_window_for_close(w)

        first_err: Exception | None = None
        for hc_id in unique_ids:
            self._invalidate_detached(addr_machine(hc_id))
            try:
                self._client.terminal_kill(hc_id)
            except RECOVERABLE_ERRORS as exc:
                if first_err is None:
                    first_err = exc
        for os_wid, (tm, key) in affected_tms.items():
            if remaining_by_tm[os_wid]:
                self._recovery.schedule_autosave(tm, key_hint=key, reset=True)
        if first_err is not None:
            raise first_err
        return migrated

    def rename_session(self, old_key: SessionKey, new_name: str) -> SessionKey:
        new_key = SessionKey(old_key.machine, validate_session_name(new_name))
        if new_key == old_key:
            return old_key
        open_tm = self._windows.find_open_session_tm(old_key)
        if open_tm is not None:
            self._recovery.cancel_autosave_timer(open_tm)
        open_keys = self._windows.open_session_keys()
        self._recovery.cancel_pending_saves((old_key, new_key))
        self._store.rename(old_key, new_key.name, open_sessions=open_keys)
        self._recovery.clear_session_recovery(old_key)
        self._recovery.invalidate_saved_layout(old_key)
        self._invalidate_detached(old_key.machine)
        if open_tm is not None:
            for w in iter_tm_windows(open_tm):
                if self._windows.session_key(w) == old_key:
                    w.set_user_var(USER_VAR_HC_SESSION, new_key.display)
            self._notify_bar(open_tm)
            self._recovery.save_snapshot_sync(open_tm, new_key)
        return new_key

    def delete_session(
        self, key: SessionKey, *, hub_window_id: int | None = None
    ) -> tuple[Any, str] | None:
        open_tm = self._windows.find_open_session_tm(key)
        replacement = (
            self._hub_host.prepare_host_replacement(
                open_tm,
                key,
                hub_window_id=hub_window_id,
                block_msg="Cannot delete the only remaining session",
                open_session=lambda k: self.open_session(k, hide_hub=False),
            )
            if open_tm is not None
            else None
        )
        if open_tm is not None:
            self._windows.mark_detaching(open_tm)
            self._recovery.cancel_autosave_timer(open_tm)
        self._recovery.clear_session_recovery(key)
        self._recovery.invalidate_saved_layout(key)
        self._invalidate_detached(key.machine)
        try:
            self._recovery.cancel_pending_saves((key,))
            self._store.delete(key)
        except BaseException:
            if open_tm is not None:
                self._windows.unmark_detaching(open_tm)
            raise
        migrated = (
            self._hub_host.migrate_to_tm(replacement[0], view=replacement[1])
            if replacement is not None
            else None
        )
        if open_tm is not None:
            self._windows.forget_os_window(int(open_tm.os_window_id))
            self._windows.boss.mark_os_window_for_close(open_tm.os_window_id)
        return migrated

    def rename_machine(self, old_name: str, new_name: str) -> None:
        old = old_name.strip()
        new = validate_machine_name(new_name)
        if not old or old == new:
            return
        res = self._client.machine_rename(old, new)
        actual = str((res or {}).get("name") or new)
        self._recovery.clear_machine_state(old)
        self._invalidate_detached(old)
        self._invalidate_detached(actual)
        self._windows.flush_pending_tags()
        old_sess_prefix = f"{old}:"
        old_hc_prefix = f"{old}/"
        for tm in list(self._windows.boss.all_tab_managers):
            changed = False
            for w in iter_tm_windows(tm):
                sess = str(w.user_vars.get(USER_VAR_HC_SESSION) or "")
                if sess.startswith(old_sess_prefix):
                    w.set_user_var(
                        USER_VAR_HC_SESSION,
                        f"{actual}:{sess[len(old_sess_prefix) :]}",
                    )
                    changed = True
                hc_id = str(w.user_vars.get(USER_VAR_HC_ID) or "")
                if hc_id.startswith(old_hc_prefix):
                    w.set_user_var(
                        USER_VAR_HC_ID,
                        f"{actual}/{hc_id[len(old_hc_prefix) :]}",
                    )
                    changed = True
            if changed:
                with suppress(AttributeError, RuntimeError):
                    tm.mark_tab_bar_dirty()
                self._notify_bar(tm)

    def remove_machine(self, machine: str) -> None:
        name = machine.strip()
        if not name:
            raise ValueError("Machine name cannot be empty.")
        self._client.machine_rm(name)
        self._recovery.clear_machine_state(name)
        self._invalidate_detached(name)

    def run_task(self, target_window_id: int, argv: list[str]) -> None:
        location = "tab"
        cmd_parts: list[str] = []
        i = 0
        while i < len(argv):
            if not cmd_parts and argv[i] == "--location" and i + 1 < len(argv):
                location = argv[i + 1]
                i += 2
                continue
            cmd_parts.append(argv[i])
            i += 1

        src_win, tm = self._windows.resolve_source(target_window_id)
        key = self._windows.tm_session_key(tm)
        boss = self._windows.boss
        if key is None:
            boss.show_error(
                "herdr-core run",
                "Current Kitty OS window is not attached to a herdr-core session.",
            )
            return

        src_wid = int(src_win.id) if src_win is not None else None

        def _run_line(raw_line: str) -> None:
            if not (cmd_line := (raw_line or "").strip()):
                return
            try:
                self.spawn_in_session(
                    key,
                    line=cmd_line,
                    location=location,
                    window_id=src_wid,
                )
            except RECOVERABLE_ERRORS as exc:
                boss.show_error("herdr-core (run)", str(exc))

        if cmd_parts:
            _run_line(" ".join(cmd_parts))
            return

        where = f" on {key.machine}" if key.machine else ""
        boss.get_line(
            f"Run command{where}:",
            _run_line,
            window=src_win,
            prompt=f"{key.machine}$ " if key.machine else "$ ",
            window_title=f"Run herdr-core command ({key.machine or 'local'})",
        )
