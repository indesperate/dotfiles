from __future__ import annotations

import time
from contextlib import suppress
from typing import TYPE_CHECKING, Any, TypeVar

from .common import (
    LABEL_KITTY_SESSION,
    OSC_URGENT_STATES,
    RECOVERABLE_ERRORS,
    addr_machine,
    listing_terms_by_addr,
    qualify_address,
    term_is_live_with_pid,
    term_is_task,
    term_label_session,
    term_root_state,
)
from .transport import (
    FlowHandle,
    FramedTransport,
    HerdrRPCError,
    Rpc,
    RpcFlow,
    find_hc_binary,
)

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = [
    "HcEventSubscriber",
    "HerdrClient",
    "HerdrRPCError",
    "find_hc_binary",
]

_T = TypeVar("_T")

_READ_ONLY_METHODS = frozenset(
    {"terminal.list", "terminal.get", "doc.get", "machine.list"}
)
_BAR_STATUS_EVENTS = frozenset({"created", "status", "finished", "removed", "labels"})
_MACHINE_ADD_TIMEOUT = 20.0
_RECENT_RESTART_TTL_SECONDS = 5.0


def _ignore_error(_exc: Exception) -> None:
    return None


class HerdrClient:
    DEFAULT_TIMEOUT = 8.0
    REMOTE_CWD_TIMEOUT = 2.0

    def __init__(
        self,
        transport: FramedTransport | None = None,
        *,
        hc_bin: str | None = None,
        env: dict[str, str] | None = None,
    ) -> None:
        self.transport = transport or FramedTransport(hc_bin=hc_bin, env=env)

    def close(self) -> None:
        self.transport.close()

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        eff_timeout = self.DEFAULT_TIMEOUT if timeout is None else timeout
        attempts = 2 if method in _READ_ONLY_METHODS else 1
        for attempt in range(attempts):
            try:
                return self.transport.call_sync(method, params, timeout=eff_timeout)
            except ConnectionError:
                if attempt + 1 < attempts:
                    continue
                raise
        raise RuntimeError(f"herdr RPC failed for {method}")

    def call_async(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        on_reply: Callable[[Any], None] | None = None,
        on_error: Callable[[Exception], None] | None = None,
        timeout: float | None = None,
    ) -> int:
        eff_timeout = self.DEFAULT_TIMEOUT if timeout is None else timeout
        return self.transport.call_async(
            method,
            params,
            on_reply=on_reply,
            on_error=on_error,
            timeout=eff_timeout,
        )

    def spawn(
        self,
        gen: RpcFlow[_T],
        *,
        on_done: Callable[[_T], None] | None = None,
        on_error: Callable[[Exception], None] | None = None,
    ) -> FlowHandle[_T]:
        return self.transport.spawn(gen, on_done=on_done, on_error=on_error)

    def run_sync(self, gen: RpcFlow[_T], *, timeout: float | None = None) -> _T:
        return self.transport.run_sync(gen, timeout=timeout, call_fn=self.call)

    def _call_dict(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        res = self.call(method, params, timeout=timeout)
        return res if isinstance(res, dict) else {}

    def terminal_list(self) -> dict[str, Any]:
        return self._call_dict("terminal.list", {"all": True})

    def terminals_by_addr(self) -> dict[str, dict[str, Any]]:
        return listing_terms_by_addr(self.terminal_list())

    def terminal_get(
        self, terminal: str, *, timeout: float | None = None
    ) -> dict[str, Any]:
        return self._call_dict("terminal.get", {"terminal": terminal}, timeout=timeout)

    def terminal_label(self, terminal: str, labels: dict[str, str]) -> dict[str, Any]:
        return self._call_dict(
            "terminal.label", {"terminal": terminal, "labels": labels}
        )

    def terminal_label_async(
        self,
        terminal: str,
        labels: dict[str, str],
        *,
        on_reply: Callable[[Any], None] | None = None,
        on_error: Callable[[Exception], None] | None = None,
        timeout: float | None = None,
    ) -> int:
        return self.call_async(
            "terminal.label",
            {"terminal": terminal, "labels": labels},
            on_reply=on_reply,
            on_error=on_error,
            timeout=timeout,
        )

    def terminal_run(
        self,
        *,
        argv: list[str] | None = None,
        line: str | None = None,
        cwd: str | None = None,
        on: str | None = None,
        labels: dict[str, str] | None = None,
        size: tuple[int, int] | None = None,
        keep: bool = False,
        rm: bool = False,
    ) -> dict[str, Any]:
        return self._call_dict(
            "terminal.run",
            {
                "no_parent": True,
                "keep": keep,
                "rm": rm,
                "on": on,
                "argv": argv or [],
                "line": line,
                "cwd": cwd,
                "env": {},
                "labels": labels or {},
                "size": {"cols": size[0], "rows": size[1]} if size else None,
            },
        )

    def _terminal_rm_flow(self, terminal: str) -> RpcFlow[None]:
        try:
            yield Rpc("terminal.rm", {"terminal": terminal})
        except HerdrRPCError as err:
            if err.kind not in ("not_found", "live"):
                raise

    def _terminal_kill_flow(self, terminal: str) -> RpcFlow[None]:
        try:
            res = yield Rpc("terminal.kill", {"terminal": terminal})
        except HerdrRPCError as err:
            if err.kind == "not_found":
                return
            if err.kind == "finished":
                yield from self._terminal_rm_flow(terminal)
                return
            raise
        if (res or {}).get("state") == "finished":
            yield from self._terminal_rm_flow(terminal)

    def terminal_kill(self, terminal: str) -> None:
        self.run_sync(self._terminal_kill_flow(terminal))

    def terminal_kill_async(
        self,
        terminal: str,
        *,
        on_error: Callable[[Exception], None] | None = None,
    ) -> FlowHandle[None]:
        return self.spawn(self._terminal_kill_flow(terminal), on_error=on_error)

    def terminal_rm(self, terminal: str) -> None:
        self.run_sync(self._terminal_rm_flow(terminal))

    def machine_list(self, *, timeout: float | None = None) -> dict[str, Any]:
        return self._call_dict("machine.list", {}, timeout=timeout)

    def machine_add_async(
        self,
        target: str,
        *,
        name: str | None = None,
        on_reply: Callable[[Any], None] | None = None,
        on_error: Callable[[Exception], None] | None = None,
        timeout: float = _MACHINE_ADD_TIMEOUT,
    ) -> int:
        params: dict[str, Any] = {"target": target}
        if name:
            params["name"] = name
        return self.call_async(
            "machine.add",
            params,
            on_reply=on_reply,
            on_error=on_error,
            timeout=timeout,
        )

    def machine_rename(self, machine: str, new_name: str) -> dict[str, Any]:
        return self._call_dict(
            "machine.rename", {"machine": machine, "new_name": new_name}
        )

    def machine_rm(self, machine: str) -> dict[str, Any]:
        return self._call_dict("machine.rm", {"machine": machine})


class HcEventSubscriber:
    """Tracks herdr-core terminal/doc events and invokes main-thread callbacks directly."""

    def __init__(
        self,
        client: HerdrClient,
        *,
        has_pending_recovery: Callable[[], bool] | None = None,
        on_bell: Callable[[str], None] | None = None,
        on_restarted: Callable[[str], None] | None = None,
        on_resync: Callable[[], None] | None = None,
        on_ui_dirty: Callable[[bool], None] | None = None,
        on_doc_changed: Callable[[str, str | None], None] | None = None,
        on_docs_missed: Callable[[], None] | None = None,
    ) -> None:
        self._client = client
        self._has_pending_recovery = has_pending_recovery or (lambda: False)
        self._on_bell = on_bell
        self._on_restarted = on_restarted
        self._on_resync = on_resync
        self._on_ui_dirty = on_ui_dirty
        self._on_doc_changed = on_doc_changed
        self._on_docs_missed = on_docs_missed

        self.task_addrs: set[str] = set()
        self.session_by_addr: dict[str, str] = {}
        self.last_urgent: dict[str, str] = {}
        self.lost_at: dict[str, float] = {}
        self._recently_restarted: dict[str, float] = {}

    def is_lost_or_restarted(self, addr: str) -> bool:
        if addr in self.lost_at:
            return True
        ts = self._recently_restarted.get(addr)
        if ts is None:
            return False
        if time.monotonic() - ts <= _RECENT_RESTART_TTL_SECONDS:
            return True
        self._recently_restarted.pop(addr, None)
        return False

    def session_for_addr(self, addr: str) -> str | None:
        return self.session_by_addr.get(addr)

    def _forget_addr(self, addr: str, *, include_recent: bool = False) -> None:
        self.task_addrs.discard(addr)
        self.session_by_addr.pop(addr, None)
        self.last_urgent.pop(addr, None)
        self.lost_at.pop(addr, None)
        if include_recent:
            self._recently_restarted.pop(addr, None)

    def _note_restart(self, addr: str, now: float | None = None) -> None:
        ts = time.monotonic() if now is None else now
        for old_addr, old_ts in list(self._recently_restarted.items()):
            if ts - old_ts > _RECENT_RESTART_TTL_SECONDS:
                self._recently_restarted.pop(old_addr, None)
        self.lost_at.pop(addr, None)
        self._recently_restarted[addr] = ts
        if self._on_restarted is not None:
            self._on_restarted(addr)

    def _check_urgent(self, addr: str, data: dict[str, Any]) -> None:
        state = term_root_state(data)
        if state in OSC_URGENT_STATES:
            if self.last_urgent.get(addr) != state:
                self.last_urgent[addr] = state
                if self._on_bell is not None:
                    self._on_bell(addr)
            return
        self.last_urgent.pop(addr, None)

    def _seed_terminal(
        self, term: dict[str, Any], *, track_urgent: bool = True
    ) -> None:
        addr = str(term.get("address") or "")
        if not addr:
            return
        if term_is_task(term):
            self.task_addrs.add(addr)
        else:
            self.task_addrs.discard(addr)
        if sess := term_label_session(term):
            self.session_by_addr[addr] = sess
        else:
            self.session_by_addr.pop(addr, None)
        if track_urgent:
            state = term_root_state(term)
            if state in OSC_URGENT_STATES:
                self.last_urgent[addr] = state
            else:
                self.last_urgent.pop(addr, None)

    def _seed_snapshot(
        self, terminals: list[dict[str, Any]], *, is_resync: bool
    ) -> None:
        now = time.monotonic()
        live_addrs: set[str] = set()
        present_addrs: set[str] = set()
        restarted: list[str] = []
        for term in terminals:
            if not isinstance(term, dict) or not (
                addr := str(term.get("address") or "")
            ):
                continue
            present_addrs.add(addr)
            self._seed_terminal(term, track_urgent=True)
            if term.get("state") == "live":
                live_addrs.add(addr)
                if term.get("pid") is not None and addr in self.lost_at:
                    restarted.append(addr)
        tracked = (
            set(self.session_by_addr)
            | self.task_addrs
            | set(self.last_urgent)
            | set(self.lost_at)
        )
        for stale in tracked - present_addrs:
            self._forget_addr(stale)
        for addr in restarted:
            self._note_restart(addr, now)
        if is_resync and live_addrs and self._on_resync is not None:
            self._on_resync()

    def handle_message(self, msg: dict[str, Any], is_reconnect: bool = False) -> None:
        if "result" in msg and msg.get("id") == 1:
            terms = (msg.get("result") or {}).get("terminals") or []
            if is_reconnect and self._on_docs_missed is not None:
                self._on_docs_missed()
            self._seed_snapshot(terms, is_resync=is_reconnect)
            if is_reconnect and self._on_ui_dirty is not None:
                self._on_ui_dirty(True)
            return

        method = msg.get("method")
        params = msg.get("params") or {}
        if method == "missed":
            terms = params.get("terminals") or []
            if self._on_docs_missed is not None:
                self._on_docs_missed()
            self._seed_snapshot(terms, is_resync=True)
            if self._on_ui_dirty is not None:
                self._on_ui_dirty(True)
            return

        if method != "event":
            return

        etype = str(params.get("type") or "")
        addr = str(params.get("terminal") or "")
        raw_data = params.get("data")
        data = raw_data if isinstance(raw_data, dict) else {}

        recovered = False
        if etype == "doc":
            doc_name = str(data.get("name") or "")
            raw_machine = params.get("machine")
            machine = str(raw_machine) if raw_machine else None
            if doc_name and self._on_doc_changed is not None:
                self._on_doc_changed(doc_name, machine)
        elif etype == "created":
            self._seed_terminal(data, track_urgent=False)
            if not term_label_session(data) and (raw_parent := data.get("parent")):
                parent_addr = qualify_address(str(raw_parent), addr_machine(addr))
                if parent_sess := self.session_by_addr.get(parent_addr):
                    self.session_by_addr[addr] = parent_sess
                    with suppress(*RECOVERABLE_ERRORS):
                        self._client.terminal_label_async(
                            addr,
                            {LABEL_KITTY_SESSION: parent_sess},
                            on_error=_ignore_error,
                        )
            self._check_urgent(addr, data)
            if (
                addr_machine(addr) is not None
                and self._has_pending_recovery()
                and term_is_live_with_pid(data)
            ):
                self._note_restart(addr)
                recovered = True
        elif etype == "labels":
            if sess := term_label_session(data):
                self.session_by_addr[addr] = sess
            else:
                self.session_by_addr.pop(addr, None)
        elif etype == "status":
            self._check_urgent(addr, data)
        elif etype == "lost":
            self.lost_at[addr] = time.monotonic()
        elif etype == "restarted":
            self._seed_terminal(data, track_urgent=False)
            self._note_restart(addr)
            recovered = True
        elif etype == "finished":
            was_task = addr in self.task_addrs
            self.lost_at.pop(addr, None)
            self.last_urgent.pop(addr, None)
            if (
                was_task
                and data.get("exit_code") not in (None, 0)
                and self._on_bell is not None
            ):
                self._on_bell(addr)
        elif etype == "removed":
            self._forget_addr(addr, include_recent=True)

        if (
            not recovered
            and addr_machine(addr) is not None
            and etype in ("foreground", "status", "title", "size")
            and self._has_pending_recovery()
            and self._on_resync is not None
        ):
            self._on_resync()

        if self._on_ui_dirty is not None:
            self._on_ui_dirty(etype in _BAR_STATUS_EVENTS)
