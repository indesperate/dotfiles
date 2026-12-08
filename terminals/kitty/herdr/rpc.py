from __future__ import annotations

import importlib
import json
import os
import selectors
import shutil
import subprocess
import threading
import time
from collections import deque
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from .common import (
    LABEL_KITTY_SESSION,
    OSC_URGENT_STATES,
    RECOVERABLE_ERRORS,
    addr_machine,
    qualify_address,
    term_status_token,
)

if TYPE_CHECKING:
    from collections.abc import Callable

_READ_ONLY_METHODS = frozenset(
    {"terminal.list", "terminal.get", "terminal.read", "doc.get"}
)
_RECENT_RESTART_TTL_SECONDS = 5.0
_BACKOFF_INITIAL_SECONDS = 0.5
_BACKOFF_MAX_SECONDS = 5.0


class HerdrRPCError(RuntimeError):
    def __init__(self, kind: str, message: str, hint: str = "") -> None:
        self.kind = kind
        super().__init__(f"{message} ({hint})" if hint else message)


def find_hc_binary() -> str:
    which_fn: Callable[[str], str | None] | None = None
    with suppress(ImportError):
        which_fn = importlib.import_module("kitty.utils").which
    for name in ("hc", "herdr-core"):
        if which_fn is not None and (found := which_fn(name)):
            return str(found)
        if found := shutil.which(name):
            return str(found)
        local = os.path.expanduser(f"~/.local/bin/{name}")
        if os.path.isfile(local) and os.access(local, os.X_OK):
            return local
    raise FileNotFoundError(
        "Could not find `hc` or `herdr-core` in PATH or ~/.local/bin"
    )


def wake_kitty_main_loop(listen_on: str) -> None:
    if not listen_on:
        return
    rc = importlib.import_module("kitty.remote_control")
    cmd = rc.create_basic_command(
        "action",
        {"action": "kitten launch_wrapper.py engine-tick"},
        no_response=True,
    )
    rc.do_io(
        listen_on,
        cmd,
        no_response=True,
        response_timeout=1.0,
        encrypter=rc.NoEncryption(),
    )


def _drain_stderr(proc: subprocess.Popen[bytes]) -> str:
    if proc.stderr is None:
        return ""
    try:
        fd = proc.stderr.fileno()
        os.set_blocking(fd, False)
        chunks: list[bytes] = []
        while True:
            try:
                data = os.read(fd, 4096)
            except BlockingIOError:
                break
            if not data:
                break
            chunks.append(data)
        return b"".join(chunks).decode("utf-8", "replace").strip()
    except OSError:
        return ""


def _reap_process(proc: subprocess.Popen[bytes] | None) -> str:
    if proc is None:
        return ""
    with suppress(OSError):
        if proc.stdin is not None:
            proc.stdin.close()
    err = _drain_stderr(proc)
    if proc.poll() is None:
        with suppress(OSError):
            proc.terminate()
        try:
            proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            with suppress(OSError):
                proc.kill()
            with suppress(OSError, subprocess.TimeoutExpired):
                proc.wait(timeout=0.5)
    err = err or _drain_stderr(proc)
    with suppress(OSError):
        if proc.stdout is not None:
            proc.stdout.close()
    with suppress(OSError):
        if proc.stderr is not None:
            proc.stderr.close()
    return err


class HerdrClient:
    DEFAULT_TIMEOUT = 8.0
    REMOTE_CWD_TIMEOUT = 2.0

    def __init__(
        self,
        *,
        hc_bin: str | None = None,
        env: dict[str, str] | None = None,
    ) -> None:
        self._hc_bin = hc_bin
        self._env = env
        self._lock = threading.Lock()
        self._in_flight_lock = threading.Lock()
        self._in_flight = 0
        self._proc: subprocess.Popen[bytes] | None = None
        self._rx_buf = bytearray()
        self._next_id = 0

    @property
    def in_flight(self) -> int:
        with self._in_flight_lock:
            return self._in_flight

    def _resolve_bin(self) -> str:
        return self._hc_bin or find_hc_binary()

    def _ensure_connected_locked(self) -> subprocess.Popen[bytes]:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        self._close_locked()
        self._proc = subprocess.Popen(
            [self._resolve_bin(), "connect"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            env=self._env,
        )
        self._rx_buf.clear()
        return self._proc

    def _close_locked(self) -> str:
        proc = self._proc
        self._proc = None
        self._rx_buf.clear()
        return _reap_process(proc)

    def close(self) -> None:
        with self._lock:
            self._close_locked()

    def _read_line_locked(self, proc: subprocess.Popen[bytes], timeout: float) -> bytes:
        assert proc.stdout is not None
        fd = proc.stdout.fileno()
        deadline = time.monotonic() + timeout
        with selectors.DefaultSelector() as sel:
            sel.register(fd, selectors.EVENT_READ)
            while True:
                nl = self._rx_buf.find(b"\n")
                if nl >= 0:
                    line = bytes(self._rx_buf[:nl])
                    del self._rx_buf[: nl + 1]
                    return line
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"hc connect timed out after {timeout:.1f}s")
                if not sel.select(remaining):
                    raise TimeoutError(f"hc connect timed out after {timeout:.1f}s")
                chunk = os.read(fd, 65536)
                if not chunk:
                    raise EOFError("hc connect closed stdout")
                self._rx_buf.extend(chunk)

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        eff_timeout = self.DEFAULT_TIMEOUT if timeout is None else timeout
        attempts = 2 if method in _READ_ONLY_METHODS else 1
        with self._in_flight_lock:
            self._in_flight += 1
        try:
            with self._lock:
                for attempt in range(attempts):
                    proc = self._ensure_connected_locked()
                    assert proc.stdin is not None
                    self._next_id += 1
                    req_id = self._next_id
                    payload = (
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "method": method,
                                "params": params or {},
                            },
                            separators=(",", ":"),
                        )
                        + "\n"
                    ).encode("utf-8")
                    try:
                        proc.stdin.write(payload)
                        proc.stdin.flush()
                        deadline = time.monotonic() + eff_timeout
                        while True:
                            remaining = max(0.0, deadline - time.monotonic())
                            raw_line = self._read_line_locked(proc, remaining)
                            if not raw_line:
                                continue
                            resp = json.loads(raw_line.decode("utf-8"))
                            if resp.get("id") == req_id:
                                break
                    except TimeoutError:
                        self._close_locked()
                        raise
                    except (EOFError, OSError) as exc:
                        stderr_text = self._close_locked()
                        if attempt + 1 < attempts:
                            continue
                        detail = stderr_text or str(exc)
                        raise RuntimeError(
                            f"hc connect failed for {method}: {detail}"
                        ) from exc

                    if "error" in resp:
                        err = resp["error"]
                        data = err.get("data") or {}
                        raise HerdrRPCError(
                            kind=str(data.get("kind", "")),
                            message=str(err.get("message", "unknown RPC error")),
                            hint=str(data.get("hint", "")),
                        )
                    return resp.get("result")
            raise RuntimeError(f"hc connect failed for {method}")
        finally:
            with self._in_flight_lock:
                self._in_flight -= 1

    def terminal_list(self, *, include_finished: bool = False) -> dict[str, Any]:
        return self.call("terminal.list", {"all": include_finished})

    def terminals_by_addr(
        self,
        listing: dict[str, Any] | None = None,
        *,
        include_finished: bool = False,
    ) -> dict[str, dict[str, Any]]:
        data = (
            self.terminal_list(include_finished=include_finished)
            if listing is None
            else listing
        )
        return {str(t["address"]): t for t in data.get("terminals", [])}

    def terminal_get(
        self, terminal: str, *, timeout: float | None = None
    ) -> dict[str, Any]:
        return self.call("terminal.get", {"terminal": terminal}, timeout=timeout)

    def terminal_label(self, terminal: str, labels: dict[str, str]) -> dict[str, Any]:
        return self.call("terminal.label", {"terminal": terminal, "labels": labels})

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
        return self.call(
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

    def terminal_kill(self, terminal: str, *, remove: bool = False) -> bool:
        try:
            res = self.call("terminal.kill", {"terminal": terminal})
        except HerdrRPCError as err:
            if err.kind == "not_found":
                return "was removed" in str(err)
            if remove and err.kind == "finished":
                self.terminal_rm(terminal)
                return True
            raise
        if remove and (res or {}).get("state") == "finished":
            self.terminal_rm(terminal)
        return True

    def terminal_rm(self, terminal: str) -> None:
        try:
            self.call("terminal.rm", {"terminal": terminal})
        except HerdrRPCError as err:
            if err.kind not in ("not_found", "live"):
                raise

    def terminal_read(
        self,
        terminal: str,
        *,
        lines: int = 20,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        return self.call(
            "terminal.read",
            {"terminal": terminal, "lines": max(0, int(lines))},
            timeout=timeout,
        )

    def terminal_interrupt(
        self, terminal: str, *, timeout: float = 0.5
    ) -> dict[str, Any]:
        return (
            self.call(
                "terminal.interrupt",
                {"terminal": terminal, "timeout": timeout},
                timeout=max(self.REMOTE_CWD_TIMEOUT, timeout + 2.0),
            )
            or {}
        )

    def machine_add(
        self,
        *,
        target: str | None = None,
        via: str | None = None,
        name: str | None = None,
        session: str | None = None,
        temporary: bool = False,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "temporary": bool(temporary),
            **{
                k: v
                for k, v in (
                    ("target", target),
                    ("via", via),
                    ("name", name),
                    ("session", session),
                )
                if v
            },
        }
        return self.call("machine.add", params, timeout=15.0) or {}

    def machine_connect(self, machine: str) -> dict[str, Any]:
        return self.call("machine.connect", {"machine": machine}) or {}

    def machine_rm(self, machine: str) -> None:
        self.call("machine.rm", {"machine": machine})

    def doc_get(self, name: str, *, on: str | None = None) -> dict[str, Any]:
        return self.call("doc.get", {"name": name, "on": on})

    def doc_set(
        self, name: str, value: Any, version: int, *, on: str | None = None
    ) -> dict[str, Any]:
        return self.call(
            "doc.set",
            {"name": name, "value": value, "version": version, "on": on},
        )


class HcEventSubscriber:
    def __init__(
        self,
        client: HerdrClient,
        *,
        on_wake: Callable[[], None] | None = None,
        is_hub_visible: Callable[[], bool] | None = None,
        has_pending_recovery: Callable[[], bool] | None = None,
        hc_bin: str | None = None,
        env: dict[str, str] | None = None,
    ) -> None:
        self._client = client
        self._on_wake = on_wake or (lambda: None)
        self._is_hub_visible = is_hub_visible or (lambda: False)
        self._has_pending_recovery = has_pending_recovery or (lambda: False)
        self._hc_bin = hc_bin
        self._env = env

        self._lock = threading.Lock()
        self.task_addrs: set[str] = set()
        self.session_by_addr: dict[str, str] = {}
        self.last_urgent: dict[str, str] = {}
        self.lost_at: dict[str, float] = {}
        self.restarted_addrs: deque[str] = deque()
        self.bell_addrs: deque[str] = deque()
        self._recently_restarted: dict[str, float] = {}
        self._term_tokens: dict[str, tuple[int, int]] = {}
        self._missed_resync = False
        self._hub_dirty = False

        self._stop_event = threading.Event()
        self._ready_event = threading.Event()
        self._stop_r = -1
        self._stop_w = -1
        self._proc: subprocess.Popen[bytes] | None = None
        self._thread: threading.Thread | None = None

    def wake(self) -> None:
        with suppress(*RECOVERABLE_ERRORS):
            self._on_wake()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._ready_event.clear()
        self._stop_r, self._stop_w = os.pipe()
        os.set_blocking(self._stop_r, False)
        self._thread = threading.Thread(
            target=self._run_loop, name="herdr-events", daemon=True
        )
        self._thread.start()

    def wait_ready(self, timeout: float = 5.0) -> bool:
        return self._ready_event.wait(timeout=timeout)

    def stop(self) -> None:
        self._stop_event.set()
        if self._stop_w >= 0:
            with suppress(OSError):
                os.write(self._stop_w, b"x")
        proc = self._proc
        if proc is not None:
            with suppress(OSError):
                proc.terminate()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
        self._thread = None
        for fd_attr in ("_stop_r", "_stop_w"):
            fd = getattr(self, fd_attr)
            if fd >= 0:
                with suppress(OSError):
                    os.close(fd)
                setattr(self, fd_attr, -1)

    def drain_bells(self) -> list[str]:
        with self._lock:
            out = list(self.bell_addrs)
            self.bell_addrs.clear()
            return out

    def drain_restarted(self) -> list[str]:
        with self._lock:
            out = list(self.restarted_addrs)
            self.restarted_addrs.clear()
            return out

    def consume_missed_resync(self) -> bool:
        with self._lock:
            val = self._missed_resync
            self._missed_resync = False
            return val

    def consume_hub_dirty(self) -> bool:
        with self._lock:
            val = self._hub_dirty
            self._hub_dirty = False
            return val

    def is_lost_or_restarted(self, addr: str) -> bool:
        now = time.monotonic()
        with self._lock:
            if addr in self.lost_at or addr in self.restarted_addrs:
                return True
            ts = self._recently_restarted.get(addr)
            return ts is not None and now - ts <= _RECENT_RESTART_TTL_SECONDS

    def session_for_addr(self, addr: str) -> str | None:
        with self._lock:
            return self.session_by_addr.get(addr)

    def term_token(self, addr: str) -> tuple[int, int] | None:
        with self._lock:
            return self._term_tokens.get(addr)

    def _seed_terminal_locked(
        self, term: dict[str, Any], *, track_urgent: bool = True
    ) -> None:
        addr = str(term.get("address") or "")
        if not addr:
            return
        if term.get("rm") is False:
            self.task_addrs.add(addr)
        else:
            self.task_addrs.discard(addr)
        labels = term.get("labels") or {}
        if sess := str(labels.get(LABEL_KITTY_SESSION) or ""):
            self.session_by_addr[addr] = sess
        else:
            self.session_by_addr.pop(addr, None)
        self._term_tokens[addr] = term_status_token(term)
        if track_urgent:
            root = term.get("status")
            state = str(root.get("state") or "") if isinstance(root, dict) else ""
            if state in OSC_URGENT_STATES:
                self.last_urgent[addr] = state
            else:
                self.last_urgent.pop(addr, None)

    def _seed_snapshot_locked(
        self, terminals: list[dict[str, Any]], *, is_resync: bool
    ) -> bool:
        now = time.monotonic()
        live_addrs: set[str] = set()
        seen_addrs: set[str] = set()
        queued_recovery = False
        for term in terminals:
            if not isinstance(term, dict):
                continue
            addr = str(term.get("address") or "")
            if not addr:
                continue
            seen_addrs.add(addr)
            self._seed_terminal_locked(term, track_urgent=True)
            if term.get("state") == "live":
                live_addrs.add(addr)
                if term.get("pid") is not None and addr in self.lost_at:
                    self.lost_at.pop(addr, None)
                    self.restarted_addrs.append(addr)
                    self._recently_restarted[addr] = now
                    queued_recovery = True
        for stale in list(self.session_by_addr):
            if stale not in seen_addrs:
                self.session_by_addr.pop(stale, None)
                self.task_addrs.discard(stale)
                self.last_urgent.pop(stale, None)
                self.lost_at.pop(stale, None)
                self._term_tokens.pop(stale, None)
        if is_resync and live_addrs:
            self._missed_resync = True
            self._hub_dirty = True
            return queued_recovery or self._has_pending_recovery()
        return queued_recovery

    def handle_message(
        self, msg: dict[str, Any], *, is_reconnect: bool = False
    ) -> bool:
        if "result" in msg and msg.get("id") == 1:
            result = msg.get("result") or {}
            terms = result.get("terminals") or []
            dirty_hub = is_reconnect and self._is_hub_visible()
            with self._lock:
                should_wake = self._seed_snapshot_locked(terms, is_resync=is_reconnect)
                if dirty_hub:
                    self._hub_dirty = True
            self._ready_event.set()
            return should_wake or dirty_hub

        method = msg.get("method")
        params = msg.get("params") or {}
        if method == "missed":
            terms = params.get("terminals") or []
            with self._lock:
                should_wake = self._seed_snapshot_locked(terms, is_resync=True)
                self._hub_dirty = True
            return should_wake or self._is_hub_visible()

        if method != "event":
            return False

        etype = str(params.get("type") or "")
        addr = str(params.get("terminal") or "")
        data = params.get("data")
        if not isinstance(data, dict):
            data = {}

        inherit_label: tuple[str, str] | None = None
        bell_queued = False
        recovery_queued = False

        with self._lock:
            self._hub_dirty = True
            if etype == "created":
                self._seed_terminal_locked(data, track_urgent=False)
                labels = data.get("labels") or {}
                if not labels.get(LABEL_KITTY_SESSION) and (
                    raw_parent := data.get("parent")
                ):
                    parent_addr = qualify_address(str(raw_parent), addr_machine(addr))
                    if parent_sess := self.session_by_addr.get(parent_addr):
                        self.session_by_addr[addr] = parent_sess
                        inherit_label = (addr, parent_sess)
                root = data.get("status")
                state = str(root.get("state") or "") if isinstance(root, dict) else ""
                if state in OSC_URGENT_STATES and self.last_urgent.get(addr) != state:
                    self.last_urgent[addr] = state
                    self.bell_addrs.append(addr)
                    bell_queued = True
                if (
                    addr_machine(addr) is not None
                    and self._has_pending_recovery()
                    and data.get("state") == "live"
                    and data.get("pid") is not None
                ):
                    self.restarted_addrs.append(addr)
                    self._recently_restarted[addr] = time.monotonic()
                    recovery_queued = True
            elif etype == "labels":
                labels = data.get("labels") or {}
                if sess := str(labels.get(LABEL_KITTY_SESSION) or ""):
                    self.session_by_addr[addr] = sess
                else:
                    self.session_by_addr.pop(addr, None)
            elif etype == "status":
                root = data.get("status")
                state = str(root.get("state") or "") if isinstance(root, dict) else ""
                prev_turn, prev_ms = self._term_tokens.get(addr, (0, 0))
                raw_ms = data.get("status_ms")
                new_ms = int(raw_ms) if isinstance(raw_ms, (int, float)) else prev_ms
                self._term_tokens[addr] = (prev_turn, new_ms)
                if state in OSC_URGENT_STATES:
                    if self.last_urgent.get(addr) != state:
                        self.last_urgent[addr] = state
                        self.bell_addrs.append(addr)
                        bell_queued = True
                else:
                    self.last_urgent.pop(addr, None)
            elif etype == "turn":
                prev_turn, prev_ms = self._term_tokens.get(addr, (0, 0))
                raw_turn = data.get("turn")
                new_turn = (
                    int(raw_turn) if isinstance(raw_turn, (int, float)) else prev_turn
                )
                self._term_tokens[addr] = (new_turn, prev_ms)
            elif etype == "lost":
                self.lost_at[addr] = time.monotonic()
            elif etype == "restarted":
                self.lost_at.pop(addr, None)
                self._seed_terminal_locked(data, track_urgent=False)
                self.restarted_addrs.append(addr)
                self._recently_restarted[addr] = time.monotonic()
                recovery_queued = True
            elif etype == "finished":
                was_task = addr in self.task_addrs
                self.lost_at.pop(addr, None)
                self.last_urgent.pop(addr, None)
                exit_code = data.get("exit_code")
                if was_task and exit_code not in (None, 0):
                    self.bell_addrs.append(addr)
                    bell_queued = True
            elif etype == "removed":
                self.task_addrs.discard(addr)
                self.session_by_addr.pop(addr, None)
                self.last_urgent.pop(addr, None)
                self.lost_at.pop(addr, None)
                self._term_tokens.pop(addr, None)
                self._recently_restarted.pop(addr, None)

            if (
                not recovery_queued
                and addr_machine(addr) is not None
                and etype in ("foreground", "status", "title", "size")
                and self._has_pending_recovery()
            ):
                self._missed_resync = True
                recovery_queued = True

        if inherit_label is not None:
            child_addr, parent_sess = inherit_label
            with suppress(*RECOVERABLE_ERRORS):
                self._client.terminal_label(
                    child_addr, {LABEL_KITTY_SESSION: parent_sess}
                )

        return bell_queued or recovery_queued or self._is_hub_visible()

    def _run_loop(self) -> None:
        backoff = _BACKOFF_INITIAL_SECONDS
        has_connected_once = False
        while not self._stop_event.is_set():
            proc: subprocess.Popen[bytes] | None = None
            try:
                hc_bin = self._hc_bin or find_hc_binary()
                proc = subprocess.Popen(
                    [hc_bin, "connect"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    bufsize=0,
                    env=self._env,
                )
                self._proc = proc
                assert proc.stdin is not None and proc.stdout is not None
                req = (
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "events.subscribe",
                            "params": {},
                        },
                        separators=(",", ":"),
                    )
                    + "\n"
                ).encode("utf-8")
                proc.stdin.write(req)
                proc.stdin.flush()

                fd = proc.stdout.fileno()
                buf = bytearray()
                with selectors.DefaultSelector() as sel:
                    sel.register(fd, selectors.EVENT_READ, data="stdout")
                    if self._stop_r >= 0:
                        sel.register(self._stop_r, selectors.EVENT_READ, data="stop")
                    while not self._stop_event.is_set():
                        events = sel.select()
                        for key, _ in events:
                            if key.data == "stop":
                                break
                            chunk = os.read(fd, 65536)
                            if not chunk:
                                raise EOFError("hc events stream ended")
                            buf.extend(chunk)
                            while (nl := buf.find(b"\n")) >= 0:
                                raw_line = bytes(buf[:nl])
                                del buf[: nl + 1]
                                if not raw_line:
                                    continue
                                msg = json.loads(raw_line.decode("utf-8"))
                                is_init = "result" in msg and msg.get("id") == 1
                                if is_init:
                                    backoff = _BACKOFF_INITIAL_SECONDS
                                should_wake = self.handle_message(
                                    msg, is_reconnect=has_connected_once
                                )
                                if is_init:
                                    has_connected_once = True
                                if should_wake:
                                    self.wake()
                        else:
                            continue
                        break
            except (*RECOVERABLE_ERRORS, EOFError):
                pass
            finally:
                self._proc = None
                _reap_process(proc)

            if self._stop_event.wait(backoff):
                break
            backoff = min(_BACKOFF_MAX_SECONDS, backoff * 2.0)
