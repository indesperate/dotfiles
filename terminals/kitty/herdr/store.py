from __future__ import annotations

import copy
from typing import TYPE_CHECKING, Any

from .common import (
    LABEL_KITTY_SESSION,
    SESSIONS_DOC,
    SessionKey,
    SessionSnapshot,
    addr_machine,
    qualify_address,
    snapshot_layout_payload,
    strip_machine_prefix,
)
from .rpc import HerdrClient, HerdrRPCError

if TYPE_CHECKING:
    from collections.abc import Callable

_CAS_RETRIES = 4


def _rewrite_snapshot_addresses(
    snapshot: SessionSnapshot,
    machine: str | None,
    transform: Callable[[str, str | None], str],
) -> SessionSnapshot:
    cloned = copy.deepcopy(snapshot)
    if machine:
        for tab in cloned["tabs"]:
            if tab["active_hc_id"]:
                tab["active_hc_id"] = transform(tab["active_hc_id"], machine)
            for w in tab["windows"]:
                w["hc_id"] = transform(w["hc_id"], machine)
    return cloned


class WorkspaceStore:
    def __init__(self, client: HerdrClient | None = None) -> None:
        self.client = client or HerdrClient()

    def _read_sessions_map(
        self, *, on: str | None = None
    ) -> tuple[dict[str, SessionSnapshot], int]:
        cur = self.client.doc_get(SESSIONS_DOC, on=on)
        val = cur.get("value")
        sessions: dict[str, SessionSnapshot] = (
            copy.deepcopy(val) if isinstance(val, dict) else {}
        )
        return sessions, int(cur["version"])

    def _mutate_sessions_map(
        self,
        mutator: Callable[[dict[str, SessionSnapshot]], bool],
        *,
        on: str | None = None,
    ) -> tuple[dict[str, SessionSnapshot], bool]:
        for attempt in range(_CAS_RETRIES):
            sessions, version = self._read_sessions_map(on=on)
            if not mutator(sessions):
                return sessions, False
            try:
                self.client.doc_set(SESSIONS_DOC, sessions or None, version, on=on)
            except HerdrRPCError as err:
                if err.kind == "conflict" and attempt + 1 < _CAS_RETRIES:
                    continue
                raise
            else:
                return sessions, True
        raise RuntimeError(
            f"Failed to update {SESSIONS_DOC!r} (on={on or 'local'}) after {_CAS_RETRIES} retries"
        )

    def get_snapshot(self, key: SessionKey) -> SessionSnapshot | None:
        sessions, _ = self._read_sessions_map(on=key.machine)
        snap = sessions.get(key.name)
        if snap is None:
            return None
        return _rewrite_snapshot_addresses(snap, key.machine, qualify_address)

    def get_all_snapshots(self, *, on: str | None = None) -> dict[str, SessionSnapshot]:
        sessions, _ = self._read_sessions_map(on=on)
        return {
            name: _rewrite_snapshot_addresses(snap, on, qualify_address)
            for name, snap in sessions.items()
            if isinstance(snap, dict) and "tabs" in snap
        }

    def save_snapshot(
        self,
        key: SessionKey,
        snapshot: SessionSnapshot,
        *,
        touch: bool = False,
    ) -> bool:
        portable = _rewrite_snapshot_addresses(
            snapshot, key.machine, strip_machine_prefix
        )

        def _put(sessions: dict[str, SessionSnapshot]) -> bool:
            existing = sessions.get(key.name)
            if existing is not None:
                if existing == portable:
                    return False
                if not touch and snapshot_layout_payload(
                    existing
                ) == snapshot_layout_payload(portable):
                    return False
            sessions[key.name] = portable
            return True

        _, written = self._mutate_sessions_map(_put, on=key.machine)
        return written

    def drop_snapshot(self, key: SessionKey) -> None:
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

    def rename(
        self,
        old_key: SessionKey,
        new_name: str,
        *,
        open_sessions: set[SessionKey] | None = None,
    ) -> SessionKey:
        cleaned = new_name.strip()
        if not cleaned or ":" in cleaned or "\n" in cleaned or "\r" in cleaned:
            raise ValueError(
                f"Invalid session name {new_name!r}: cannot be empty or contain ':'."
            )
        new_key = SessionKey(old_key.machine, cleaned)
        if new_key == old_key:
            return new_key

        if open_sessions and new_key in open_sessions:
            raise ValueError(f"Session {new_key.display!r} already exists.")

        all_terms = self.client.terminals_by_addr(include_finished=True)
        if self.live_addresses(new_key, live_by_addr=all_terms):
            raise ValueError(f"Session {new_key.display!r} already exists.")

        def _move(sessions: dict[str, SessionSnapshot]) -> bool:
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
        self.drop_snapshot(key)
