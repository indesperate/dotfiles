from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .common import (
    LABEL_KITTY_SESSION,
    SESSIONS_DOC,
    SessionKey,
    SessionSnapshot,
    addr_machine,
    qualify_address,
    strip_machine_prefix,
)
from .rpc import HerdrClient, HerdrRPCError

if TYPE_CHECKING:
    from collections.abc import Callable

_CAS_RETRIES = 4


def _connected_machines_in(listing: dict[str, Any]) -> list[str]:
    return [
        str(m["name"])
        for m in (listing.get("machines") or [])
        if m.get("state") == "connected"
    ]


def _rewrite_snapshot_addresses(
    snapshot: SessionSnapshot,
    machine: str | None,
    transform: Callable[[str, str | None], str],
) -> SessionSnapshot:
    if machine:
        for tab in snapshot["tabs"]:
            if tab["active_hc_id"]:
                tab["active_hc_id"] = transform(tab["active_hc_id"], machine)
            for w in tab["windows"]:
                w["hc_id"] = transform(w["hc_id"], machine)
    return snapshot


class WorkspaceStore:
    def __init__(self, client: HerdrClient | None = None) -> None:
        self.client = client or HerdrClient()

    def _read_sessions_map(
        self, *, on: str | None = None
    ) -> tuple[dict[str, SessionSnapshot], int]:
        cur = self.client.doc_get(SESSIONS_DOC, on=on)
        val = cur.get("value")
        sessions: dict[str, SessionSnapshot] = val if isinstance(val, dict) else {}
        return sessions, int(cur["version"])

    def _mutate_sessions_map(
        self,
        mutator: Callable[[dict[str, SessionSnapshot]], bool],
        *,
        on: str | None = None,
    ) -> dict[str, SessionSnapshot]:
        for attempt in range(_CAS_RETRIES):
            sessions, version = self._read_sessions_map(on=on)
            if not mutator(sessions):
                return sessions
            try:
                self.client.doc_set(SESSIONS_DOC, sessions or None, version, on=on)
            except HerdrRPCError as err:
                if err.kind == "conflict" and attempt + 1 < _CAS_RETRIES:
                    continue
                raise
            else:
                return sessions
        raise RuntimeError(
            f"Failed to update {SESSIONS_DOC!r} (on={on or 'local'}) after {_CAS_RETRIES} retries"
        )

    def get_snapshot(self, key: SessionKey) -> SessionSnapshot | None:
        sessions, _ = self._read_sessions_map(on=key.machine)
        snap = sessions.get(key.name)
        if snap is None:
            return None
        return _rewrite_snapshot_addresses(snap, key.machine, qualify_address)

    def save_snapshot(self, key: SessionKey, snapshot: SessionSnapshot) -> None:
        portable = _rewrite_snapshot_addresses(
            snapshot, key.machine, strip_machine_prefix
        )

        def _put(sessions: dict[str, SessionSnapshot]) -> bool:
            sessions[key.name] = portable
            return True

        self._mutate_sessions_map(_put, on=key.machine)

    def _drop_snapshot(self, key: SessionKey) -> None:
        def _drop(sessions: dict[str, SessionSnapshot]) -> bool:
            if key.name in sessions:
                del sessions[key.name]
                return True
            return False

        self._mutate_sessions_map(_drop, on=key.machine)

    def live_addresses(
        self,
        key: SessionKey,
        *,
        live_by_addr: dict[str, dict[str, Any]] | None = None,
    ) -> list[str]:
        live = self.client.terminals_by_addr() if live_by_addr is None else live_by_addr
        return [
            a
            for a, info in live.items()
            if addr_machine(a) == key.machine
            and (info.get("labels") or {}).get(LABEL_KITTY_SESSION) == key.name
        ]

    def reconcile_empty(self, key: SessionKey) -> None:
        listing = self.client.terminal_list(include_finished=True)
        if key.machine is not None and key.machine not in _connected_machines_in(
            listing
        ):
            return
        if self.live_addresses(
            key, live_by_addr=self.client.terminals_by_addr(listing)
        ):
            return
        self._drop_snapshot(key)

    def rename(self, old_key: SessionKey, new_name: str) -> SessionKey:
        cleaned = new_name.strip()
        if not cleaned or ":" in cleaned or "\n" in cleaned or "\r" in cleaned:
            raise ValueError(
                f"Invalid session name {new_name!r}: cannot be empty or contain ':'."
            )
        new_key = SessionKey(old_key.machine, cleaned)
        if new_key == old_key:
            return new_key

        all_terms = self.client.terminals_by_addr(include_finished=True)
        if self.live_addresses(new_key, live_by_addr=all_terms):
            raise ValueError(f"Session {new_key.display!r} already exists.")

        def _move(sessions: dict[str, SessionSnapshot]) -> bool:
            if new_key.name in sessions:
                raise ValueError(f"Session {new_key.display!r} already exists.")
            if old_key.name not in sessions:
                return False
            sessions[new_key.name] = sessions.pop(old_key.name)
            return True

        self._mutate_sessions_map(_move, on=old_key.machine)

        for addr in self.live_addresses(old_key, live_by_addr=all_terms):
            self.client.terminal_label(addr, {LABEL_KITTY_SESSION: new_key.name})
        return new_key

    def delete(self, key: SessionKey) -> None:
        snap = self.get_snapshot(key)
        all_terms = self.client.terminals_by_addr(include_finished=True)
        handled: set[str] = set()
        for addr in self.live_addresses(key, live_by_addr=all_terms):
            if all_terms[addr].get("state") == "live":
                if self.client.terminal_kill(addr, remove=True):
                    handled.add(addr)
            else:
                self.client.terminal_rm(addr)
                handled.add(addr)
        if snap is not None:
            for tab in snap["tabs"]:
                for w in tab["windows"]:
                    if w["hc_id"] not in handled:
                        self.client.terminal_rm(w["hc_id"])
        self._drop_snapshot(key)
