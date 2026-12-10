from __future__ import annotations

import time
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from ..common import (
    SessionKey,
    addr_machine,
    listing_machine_states,
    listing_terms_by_addr,
    term_is_restorable,
    term_session_name,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from ..rpc import HerdrClient
    from ..windows import WindowRegistry
    from .manager import HubWindowManager

_HUB_CLOSE_PIN_TTL_SECONDS = 0.35
_HUB_POST_CLOSE_GRACE_SECONDS = 0.15


class HubHostController:
    """Manages floating Hub focus pins, keep-open guards, and OS-window host migration."""

    def __init__(
        self,
        windows: WindowRegistry,
        hub: HubWindowManager,
        client: HerdrClient,
        *,
        on_migrated: Callable[[Any], None] | None = None,
    ) -> None:
        self._windows = windows
        self._hub = hub
        self._client = client
        self._on_migrated = on_migrated
        self._keep_open_depth = 0
        self._close_pins: dict[int, tuple[int, set[int], float]] = {}

    @property
    def is_keeping_open(self) -> bool:
        return self._keep_open_depth > 0

    @contextmanager
    def keep_open(self) -> Iterator[None]:
        self._keep_open_depth += 1
        try:
            yield
        finally:
            self._keep_open_depth -= 1

    def resolve_visible_hub(self, hub_window_id: int | None = None) -> tuple[Any, Any]:
        boss = self._windows.boss
        if (
            hub_window_id is not None
            and (win := boss.window_id_map.get(hub_window_id)) is not None
            and self._hub.is_hub_window(win)
            and self._hub.is_float_visible(win)
        ):
            return win, self._windows.window_tm(win)
        for tm in boss.all_tab_managers:
            if (win := self._hub.find_float_in_tm(tm)) is not None and (
                self._hub.is_float_visible(win)
            ):
                return win, tm
        return None, None

    def pin(
        self,
        os_wid: int,
        hub_wid: int,
        pending_wids: set[int] | None = None,
    ) -> None:
        deadline = time.monotonic() + _HUB_CLOSE_PIN_TTL_SECONDS
        existing = self._close_pins.get(os_wid)
        merged = set(pending_wids or ())
        if existing is not None and existing[0] == hub_wid:
            merged |= existing[1]
            deadline = max(deadline, existing[2])
        self._close_pins[os_wid] = (hub_wid, merged, deadline)

    def clear_pin(self, os_wid: int) -> None:
        self._close_pins.pop(os_wid, None)

    def restore_pinned(self, os_wid: int) -> bool:
        pin = self._close_pins.get(os_wid)
        if pin is None:
            return False
        hub_wid, _, deadline = pin
        if time.monotonic() > deadline:
            self._close_pins.pop(os_wid, None)
            return False
        boss = self._windows.boss
        hub_win = boss.window_id_map.get(hub_wid)
        if hub_win is None or not self._hub.is_float_visible(hub_win):
            self._close_pins.pop(os_wid, None)
            return False
        with self.keep_open():
            boss.set_active_window(hub_wid, switch_os_window_if_needed=False)
        return True

    def on_window_closed(self, os_wid: int, wid: int) -> None:
        pin = self._close_pins.get(os_wid)
        if pin is None:
            return
        hub_wid, pending_wids, deadline = pin
        pending_wids.discard(wid)
        if pending_wids:
            return
        self._close_pins[os_wid] = (
            hub_wid,
            pending_wids,
            min(deadline, time.monotonic() + _HUB_POST_CLOSE_GRACE_SECONDS),
        )
        boss = self._windows.boss
        hub_win = boss.window_id_map.get(hub_wid)
        hub_tm = self._windows.window_tm(hub_win) if hub_win is not None else None
        if (
            hub_win is not None
            and hub_tm is not None
            and hub_tm.active_window is not hub_win
            and self._hub.is_float_visible(hub_win)
        ):
            with self.keep_open():
                boss.set_active_window(hub_wid, switch_os_window_if_needed=False)

    def switch_away_from_dying_tab(
        self, hub_tm: Any, hub_win: Any, closed_wids: set[int]
    ) -> None:
        active_tab = hub_tm.active_tab
        if active_tab is None or self._windows.has_surviving_hc_window(
            active_tab, closed_wids
        ):
            return
        surviving_tab = next(
            (
                t
                for t in hub_tm.tabs
                if t is not active_tab
                and self._windows.has_surviving_hc_window(t, closed_wids)
            ),
            None,
        )
        if surviving_tab is not None:
            with self.keep_open():
                hub_tm.set_active_tab(surviving_tab)
                hub_tm.sync_os_window_docks()
                self._windows.boss.set_active_window(
                    hub_win.id, switch_os_window_if_needed=False
                )

    def _find_or_open_replacement_tm(
        self,
        closing_tm: Any,
        closing_key: SessionKey | None,
        *,
        open_session: Callable[[SessionKey], int],
    ) -> Any:
        for tm, _ in self._windows.iter_session_tms():
            if tm is not closing_tm:
                return tm
        listing = self._client.terminal_list()
        terms_by_addr = listing_terms_by_addr(listing)
        machines = listing_machine_states(listing)
        candidates: list[SessionKey] = []
        seen: set[SessionKey] = set()
        for addr, info in terms_by_addr.items():
            if not term_is_restorable(info):
                continue
            sname = term_session_name(addr, terms_by_addr)
            if not sname:
                continue
            m = addr_machine(addr)
            if m is not None and machines.get(m, "connected") != "connected":
                continue
            cand = SessionKey(m, sname)
            if cand == closing_key or cand in seen:
                continue
            seen.add(cand)
            candidates.append(cand)
        if not candidates:
            return None
        candidates.sort(key=lambda k: (0 if k.machine is None else 1, k.display))
        with self.keep_open():
            new_os_wid = open_session(candidates[0])
        return self._windows.boss.os_window_map.get(new_os_wid)

    def prepare_host_replacement(
        self,
        closing_tm: Any,
        closing_key: SessionKey | None,
        *,
        hub_window_id: int | None,
        block_msg: str,
        open_session: Callable[[SessionKey], int],
    ) -> tuple[Any, str] | None:
        _, hub_tm = self.resolve_visible_hub(hub_window_id)
        if hub_tm is None or hub_tm is not closing_tm:
            return None
        view = self._hub.view_for_os_window(int(closing_tm.os_window_id))
        replacement_tm = self._find_or_open_replacement_tm(
            closing_tm, closing_key, open_session=open_session
        )
        if replacement_tm is None:
            raise ValueError(block_msg)
        return replacement_tm, view

    def migrate_to_tm(self, target_tm: Any, *, view: str) -> tuple[Any, str]:
        target_os_wid = int(target_tm.os_window_id)
        self._windows.note_last_session_os_window(target_os_wid)
        with self.keep_open():
            new_hub_win, _ = self._hub.show_in_tm(target_tm, view=view)
        if new_hub_win is not None:
            self.pin(target_os_wid, int(new_hub_win.id))
            if self._on_migrated is not None:
                self._on_migrated(target_tm)
        return new_hub_win, view
