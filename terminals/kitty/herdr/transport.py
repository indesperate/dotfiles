from __future__ import annotations

import _thread
import errno
import importlib
import json
import os
import select
import shutil
import socket
import struct
import subprocess
import time
import tomllib
from collections import deque
from contextlib import suppress
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Generic, Protocol, TypeAlias, TypeVar

from .common import log_kitty_error

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping

PROTOCOL_GENERATION = 1
FRAME_HEADER = struct.Struct("<IBI")
FRAME_HEADER_SIZE = FRAME_HEADER.size
MAX_FRAME_PAYLOAD = 16 << 20
KIND_DATA, KIND_CREDIT, KIND_CLOSE = 0, 1, 2
INITIAL_WINDOW = 256 * 1024
CREDIT_THRESHOLD = 64 * 1024
BUSY_POLL_INTERVAL = 0.016
IDLE_POLL_INTERVAL = 0.200
LIVENESS_TIMEOUT = 45.0
HANDSHAKE_TIMEOUT = 5.0
DEFAULT_CALL_TIMEOUT = 8.0
BACKOFF_INITIAL = 0.25
BACKOFF_MAX = 5.0

_BAD_SESSION_CHARS = frozenset('/\\:*?"<>|')
_T = TypeVar("_T")


class HerdrRPCError(RuntimeError):
    def __init__(self, kind: str, message: str, hint: str = "") -> None:
        self.kind = kind
        self.rpc_message = message
        self.hint = hint
        super().__init__(f"{message} ({hint})" if hint else message)


class ProtocolError(RuntimeError):
    pass


class State(Enum):
    CLOSED = "closed"
    CONNECTING = "connecting"
    HELLO_SENT = "hello_sent"
    FRAMED = "framed"


@dataclass(frozen=True, slots=True)
class Rpc:
    method: str
    params: dict[str, Any] | None = None
    timeout: float | None = None


RpcFlow: TypeAlias = "Generator[Rpc, Any, _T]"


class FdWatch(Protocol):
    def start(
        self, callback: Callable[[], None], interval_fn: Callable[[], float]
    ) -> None: ...
    def kick(self) -> None: ...
    def stop(self) -> None: ...


class TimerFdWatch:
    """FdWatch backed by Kitty's add_timer / remove_timer."""

    def __init__(
        self,
        add_timer: Callable[[Callable[[int | None], None], float, bool], int],
        remove_timer: Callable[[int], None] | None = None,
    ) -> None:
        self._add, self._remove = add_timer, remove_timer
        self._cb: Callable[[], None] | None = None
        self._interval: Callable[[], float] | None = None
        self._tid: int | None = None
        self._delay = float("inf")
        self._firing = False

    def start(
        self, callback: Callable[[], None], interval_fn: Callable[[], float]
    ) -> None:
        self._cb, self._interval = callback, interval_fn
        self._arm(interval_fn())

    def kick(self) -> None:
        if self._firing or self._interval is None:
            return
        d = self._interval()
        if self._tid is None or d < self._delay:
            self._arm(d)

    def stop(self) -> None:
        self._cb = self._interval = None
        self._disarm()

    def _disarm(self) -> None:
        tid, self._tid, self._delay = self._tid, None, float("inf")
        if tid is not None and self._remove is not None:
            with suppress(ImportError, RuntimeError):
                self._remove(tid)

    def _arm(self, delay: float) -> None:
        self._disarm()
        if self._cb is not None:
            self._delay = delay
            with suppress(ImportError, RuntimeError):
                self._tid = int(self._add(self._fire, delay, False))

    def _fire(self, _tid: int | None = None) -> None:
        self._tid, self._delay, self._firing = None, float("inf"), True
        try:
            if self._cb is not None:
                self._cb()
        finally:
            self._firing = False
            if self._interval is not None:
                self._arm(self._interval())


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


def resolve_socket_path(
    env: Mapping[str, str] | None = None, *, uid: int | None = None
) -> Path:
    environ = os.environ if env is None else env
    session = (environ.get("HC_SESSION") or "").strip() or "default"
    if session in (".", "..") or any(
        ord(c) < 32 or ord(c) == 127 or c in _BAD_SESSION_CHARS for c in session
    ):
        raise ValueError(f"Invalid HC_SESSION {session!r}")
    if hc_sock := (environ.get("HC_SOCKET") or "").strip():
        return Path(hc_sock)
    home = Path(environ["HOME"]) if environ.get("HOME") else Path.home()
    cfg_home = (
        Path(environ["XDG_CONFIG_HOME"])
        if environ.get("XDG_CONFIG_HOME")
        else home / ".config"
    )
    with suppress(OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        val = tomllib.loads(
            (cfg_home / "herdr-core" / "config.toml").read_text("utf-8")
        ).get("socket")
        if isinstance(val, str) and val.strip():
            return Path(val)
    if runtime_dir := environ.get("XDG_RUNTIME_DIR"):
        return Path(runtime_dir) / "herdr-core" / f"{session}.sock"
    run_user = Path(f"/run/user/{os.getuid() if uid is None else uid}")
    if run_user.is_dir():
        return run_user / "herdr-core" / f"{session}.sock"
    state_home = (
        Path(environ["XDG_STATE_HOME"])
        if environ.get("XDG_STATE_HOME")
        else home / ".local" / "state"
    )
    return state_home / "herdr-core" / session / f"{session}.sock"


def encode_frame(channel: int, kind: int, payload: bytes = b"") -> bytes:
    if not (0 <= channel <= 0xFFFFFFFF) or not (0 <= kind <= 0xFF):
        raise ValueError(f"Invalid frame header ({channel}, {kind})")
    if len(payload) > MAX_FRAME_PAYLOAD:
        raise ValueError(f"Frame payload {len(payload)} exceeds {MAX_FRAME_PAYLOAD}")
    return FRAME_HEADER.pack(channel, kind, len(payload)) + payload


class FrameDecoder:
    def __init__(self) -> None:
        self._buf = bytearray()

    @property
    def buffered(self) -> int:
        return len(self._buf)

    def clear(self) -> None:
        self._buf.clear()

    def feed(self, data: bytes | bytearray | memoryview) -> None:
        self._buf.extend(data)

    def decode_all(self) -> list[tuple[int, int, bytes]]:
        frames: list[tuple[int, int, bytes]] = []
        buf, off, total = self._buf, 0, len(self._buf)
        while total - off >= FRAME_HEADER_SIZE:
            ch, kind, length = FRAME_HEADER.unpack_from(buf, off)
            if length > MAX_FRAME_PAYLOAD:
                buf.clear()
                raise ProtocolError(f"Frame {length} exceeds {MAX_FRAME_PAYLOAD}")
            end = off + FRAME_HEADER_SIZE + length
            if end > total:
                break
            frames.append((ch, kind, bytes(buf[off + FRAME_HEADER_SIZE : end])))
            off = end
        if off:
            del buf[:off]
        return frames


def _rpc_err(err: Any) -> HerdrRPCError:
    if not isinstance(err, dict):
        return HerdrRPCError("", str(err))
    raw = err.get("data")
    data: dict[str, Any] = raw if isinstance(raw, dict) else {}
    return HerdrRPCError(
        str(data.get("kind", "")),
        str(err.get("message", "unknown RPC error")),
        str(data.get("hint", "")),
    )


def _json_bytes(obj: dict[str, Any]) -> bytes:
    return json.dumps(obj, separators=(",", ":")).encode("utf-8")


@dataclass(slots=True)
class _Call:
    req_id: int
    method: str
    payload: bytes
    deadline: float
    on_reply: Callable[[Any], None] | None = None
    on_error: Callable[[Exception], None] | None = None
    sent: bool = False
    internal: bool = False


class FlowHandle(Generic[_T]):
    def __init__(self, gen: RpcFlow[_T]) -> None:
        self._gen, self.cancelled, self.done = gen, False, False

    def cancel(self) -> None:
        if not self.done and not self.cancelled:
            self.cancelled = self.done = True
            with suppress(Exception):
                self._gen.close()


class FramedTransport:
    """Single-threaded non-blocking framed Unix-socket client for herdr-core."""

    def __init__(
        self,
        *,
        socket_path: str | Path | None = None,
        socket_factory: Callable[[], socket.socket] | None = None,
        hc_bin: str | None = None,
        env: Mapping[str, str] | None = None,
        liveness_timeout: float = LIVENESS_TIMEOUT,
        handshake_timeout: float = HANDSHAKE_TIMEOUT,
        backoff_initial: float = BACKOFF_INITIAL,
        backoff_max: float = BACKOFF_MAX,
        clock: Callable[[], float] | None = None,
        daemon_starter: Callable[[], subprocess.Popen[bytes] | None] | None = None,
    ) -> None:
        self._tid = _thread.get_ident()
        self._socket_path = Path(socket_path) if socket_path is not None else None
        self._socket_factory = socket_factory
        self._hc_bin = hc_bin
        self._env = dict(env) if env is not None else None
        self._liveness_timeout = liveness_timeout
        self._handshake_timeout = handshake_timeout
        self._backoff_initial = backoff_initial
        self._backoff_max = backoff_max
        self._clock = clock or time.monotonic
        self._daemon_starter = daemon_starter

        self.state = State.CLOSED
        self.hello_info: dict[str, Any] | None = None
        self.event_channel: int | None = None
        self.last_seq = 0

        self._sock: socket.socket | None = None
        self._hello_rx, self._tx, self._event_buf = (
            bytearray(),
            bytearray(),
            bytearray(),
        )
        self._decoder = FrameDecoder()
        self._handshake_err: Exception | None = None
        self._handshake_deadline = self._last_heard = self._reconnect_at = 0.0
        self._next_id = self._min_seq = self._unknown_bytes = 0
        self._pending: dict[int, _Call] = {}
        self._sync_req_id: int | None = None
        self._sync_result: tuple[bool, Any] | None = None
        self._deferred_replies: deque[tuple[Callable[[Any], None], Any]] = deque()
        self._deferred_events: deque[tuple[dict[str, Any], bool]] = deque()
        self._flows: set[FlowHandle[Any]] = set()
        self._event_handler: Callable[[dict[str, Any], bool], Any] | None = None
        self._sub_req_id: int | None = None
        self._credit: dict[int, int] = {}
        self._unknown_frames: dict[int, list[tuple[int, bytes]]] = {}
        self._watch: FdWatch | None = None
        self._is_busy_ui: Callable[[], bool] | None = None
        self._subscribed_once = self._auto_reconnect = self._closed = False
        self._backoff = backoff_initial
        self._daemon_proc: subprocess.Popen[bytes] | None = None
        self._last_start_at = -float("inf")

    def _check_thread(self) -> None:
        if _thread.get_ident() != self._tid:
            raise RuntimeError("FramedTransport must only run on its owning thread")

    def is_busy(self) -> bool:
        self._check_thread()
        return bool(
            self._pending
            or self._flows
            or self._tx
            or self._deferred_replies
            or self._deferred_events
            or self.state in (State.CONNECTING, State.HELLO_SENT)
            or (self._is_busy_ui is not None and self._is_busy_ui())
        )

    def poll_interval(self) -> float:
        self._check_thread()
        return BUSY_POLL_INTERVAL if self.is_busy() else IDLE_POLL_INTERVAL

    def kick(self) -> None:
        self._check_thread()
        if self._watch is not None:
            self._watch.kick()

    def start(
        self,
        add_timer: Callable[[Callable[[int | None], None], float, bool], int]
        | None = None,
        *,
        remove_timer: Callable[[int], None] | None = None,
        watch: FdWatch | None = None,
        is_busy_ui: Callable[[], bool] | None = None,
    ) -> None:
        self._check_thread()
        self._closed, self._auto_reconnect = False, True
        self._is_busy_ui = is_busy_ui or self._is_busy_ui
        if self.state == State.CLOSED:
            self._try_connect()
        new_watch = watch or (
            TimerFdWatch(add_timer, remove_timer) if add_timer is not None else None
        )
        if new_watch is not None:
            if self._watch is not None:
                self._watch.stop()
            self._watch = new_watch
            self._watch.start(self.poll, self.poll_interval)

    def _start_subscribe(self) -> None:
        if (
            self.state != State.FRAMED
            or self._event_handler is None
            or self.event_channel is not None
            or self._sub_req_id is not None
        ):
            return
        call = self._register_call(
            "events.subscribe", {}, timeout=DEFAULT_CALL_TIMEOUT, internal=True
        )
        if self.state == State.FRAMED and call.req_id in self._pending:
            self._sub_req_id = call.req_id

    def subscribe(
        self,
        on_message: Callable[[dict[str, Any], bool], Any],
    ) -> None:
        self._check_thread()
        self._event_handler = on_message
        self._auto_reconnect = True
        if self.state == State.FRAMED:
            self._start_subscribe()
        elif self.state == State.CLOSED and not self._closed:
            self._try_connect()
        self.kick()

    def connect(self) -> bool:
        self._check_thread()
        self._closed = False
        return True if self.state != State.CLOSED else self._try_connect()

    def close(self) -> None:
        self._check_thread()
        self._closed, self._auto_reconnect = True, False
        if self._watch is not None:
            self._watch.stop()
            self._watch = None
        for handle in list(self._flows):
            handle.cancel()
        self._flows.clear()
        self._drop(
            ConnectionError("herdr-core transport closed"),
            fail_unsent=True,
            retry=False,
        )
        self._deferred_replies.clear()
        self._deferred_events.clear()
        if self._daemon_proc is not None and self._daemon_proc.poll() is not None:
            self._daemon_proc = None

    def _register_call(
        self,
        method: str,
        params: dict[str, Any] | None,
        *,
        timeout: float,
        on_reply: Callable[[Any], None] | None = None,
        on_error: Callable[[Exception], None] | None = None,
        internal: bool = False,
        sync: bool = False,
    ) -> _Call:
        self._next_id += 1
        req_id = self._next_id
        payload = _json_bytes(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": method,
                "params": {} if params is None else params,
            }
        )
        call = _Call(
            req_id,
            method,
            payload,
            self._clock() + timeout,
            on_reply,
            on_error,
            internal=internal,
        )
        self._pending[req_id] = call
        if sync:
            self._sync_req_id, self._sync_result = req_id, None
        if self.state == State.FRAMED:
            call.sent = True
            self._tx.extend(encode_frame(0, KIND_DATA, payload))
            self._flush_tx()
        elif self.state == State.CLOSED and not internal:
            self._try_connect()
        return call

    def call_async(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        on_reply: Callable[[Any], None] | None = None,
        on_error: Callable[[Exception], None] | None = None,
        timeout: float | None = None,
    ) -> int:
        self._check_thread()
        if self._closed:
            raise ConnectionError("herdr-core transport is closed")
        req_id = self._register_call(
            method,
            params,
            timeout=DEFAULT_CALL_TIMEOUT if timeout is None else timeout,
            on_reply=on_reply,
            on_error=on_error,
        ).req_id
        self.kick()
        return req_id

    def call_sync(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        self._check_thread()
        if self._closed:
            raise ConnectionError("herdr-core transport is closed")
        eff = DEFAULT_CALL_TIMEOUT if timeout is None else timeout
        deadline = self._clock() + eff
        self._handshake_err = None
        prev_sync, prev_res = self._sync_req_id, self._sync_result
        call: _Call | None = None
        try:
            call = self._register_call(method, params, timeout=eff, sync=True)
            while self._sync_result is None:
                if self._handshake_err is not None:
                    err, self._handshake_err = self._handshake_err, None
                    raise err
                rem = deadline - self._clock()
                if rem <= 0:
                    raise TimeoutError(f"herdr RPC {method} timed out after {eff:.1f}s")
                if self.state == State.CLOSED:
                    time.sleep(min(0.05, rem))
                    self._try_connect()
                    continue
                sock = self._sock
                if sock is None:
                    continue
                wlist = [sock] if (self.state == State.CONNECTING or self._tx) else []
                try:
                    select.select([sock], wlist, [], min(rem, 0.25))
                except InterruptedError:
                    continue
                except OSError as exc:
                    self._drop(ConnectionError(f"herdr-core select failed: {exc}"))
                    continue
                self._poll_io(dispatch=False)
            ok, value = self._sync_result
        finally:
            self._sync_req_id, self._sync_result = prev_sync, prev_res
            if call is not None:
                self._pending.pop(call.req_id, None)
            if self._deferred_replies or self._deferred_events:
                self.kick()
        if not ok:
            raise value
        return value

    def spawn(
        self,
        gen: RpcFlow[_T],
        *,
        on_done: Callable[[_T], None] | None = None,
        on_error: Callable[[Exception], None] | None = None,
    ) -> FlowHandle[_T]:
        self._check_thread()
        handle = FlowHandle(gen)
        self._flows.add(handle)

        def _fail(exc: Exception) -> None:
            handle.done = True
            self._flows.discard(handle)
            if on_error is not None:
                on_error(exc)
            else:
                log_kitty_error(f"herdr flow failed: {exc}")

        def _step(fn: Callable[[], Rpc]) -> None:
            if handle.cancelled:
                return
            try:
                rpc = fn()
            except StopIteration as stop:
                handle.done = True
                self._flows.discard(handle)
                if on_done is not None:
                    on_done(stop.value)
                return
            except Exception as exc:  # noqa: BLE001 — forward flow error to on_error
                _fail(exc)
                return
            try:
                self.call_async(
                    rpc.method,
                    rpc.params,
                    on_reply=lambda r: _step(lambda: gen.send(r)),
                    on_error=lambda e: _step(lambda: gen.throw(e)),
                    timeout=rpc.timeout,
                )
            except Exception as exc:  # noqa: BLE001 — forward enqueue error to on_error
                _fail(exc)

        _step(lambda: next(gen))
        self.kick()
        return handle

    def run_sync(
        self,
        gen: RpcFlow[_T],
        *,
        timeout: float | None = None,
        call_fn: Callable[..., Any] | None = None,
    ) -> _T:
        self._check_thread()
        invoke = self.call_sync if call_fn is None else call_fn
        deadline = (self._clock() + timeout) if timeout is not None else None
        try:
            rpc = next(gen)
            while True:
                eff: float | None = rpc.timeout
                if deadline is not None:
                    rem = deadline - self._clock()
                    if rem <= 0:
                        raise TimeoutError("herdr flow timed out")
                    eff = min(rem, rpc.timeout) if rpc.timeout is not None else rem
                try:
                    res = invoke(rpc.method, rpc.params, timeout=eff)
                except Exception as exc:  # noqa: BLE001 — let flow catch RPC/IO errors
                    rpc = gen.throw(exc)
                else:
                    rpc = gen.send(res)
        except StopIteration as stop:
            return stop.value  # type: ignore[no-any-return]
        finally:
            with suppress(Exception):
                gen.close()

    def poll(self) -> None:
        self._check_thread()
        self._poll_io(dispatch=True)

    def _poll_io(self, *, dispatch: bool) -> None:
        now = self._clock()
        if self._daemon_proc is not None and self._daemon_proc.poll() is not None:
            self._daemon_proc = None
        if (
            self.state == State.CLOSED
            and not self._closed
            and (self._auto_reconnect or self._pending)
            and now >= self._reconnect_at
        ):
            self._try_connect()
        if self.state == State.CONNECTING and self._sock is not None:
            try:
                _, writable, _ = select.select([], [self._sock], [], 0.0)
            except OSError as exc:
                self._close_sock()
                self._on_connect_fail(exc)
            else:
                if writable:
                    err = self._sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                    if err:
                        self._close_sock()
                        self._on_connect_fail(OSError(err, os.strerror(err)))
                    else:
                        self._on_connected(self._sock)
                elif now >= self._handshake_deadline:
                    self._close_sock()
                    self._schedule_backoff()
        if self.state in (State.HELLO_SENT, State.FRAMED):
            self._flush_tx()
            if self.state in (State.HELLO_SENT, State.FRAMED):
                self._drain_rx()
        now = self._clock()
        if self.state == State.HELLO_SENT and now >= self._handshake_deadline:
            self._drop(TimeoutError("herdr-core hello handshake timed out"))
        elif (
            self.state == State.FRAMED
            and self.event_channel is not None
            and now - self._last_heard >= self._liveness_timeout
        ):
            self._drop(TimeoutError("herdr-core connection timed out (no heartbeat)"))
        self._expire_pending(now)
        if self.state == State.FRAMED:
            self._flush_credits(force=True)
            self._flush_tx()
        if dispatch:
            self._dispatch()

    def _try_connect(self) -> bool:
        if self._closed:
            return False
        try:
            if self._socket_factory is not None:
                sock = self._socket_factory()
                sock.setblocking(False)
                with suppress(OSError):
                    os.set_inheritable(sock.fileno(), False)
                self._on_connected(sock)
                return True
            path = self._socket_path or resolve_socket_path(self._env)
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.setblocking(False)
            with suppress(OSError):
                os.set_inheritable(sock.fileno(), False)
            try:
                sock.connect(str(path))
            except BlockingIOError:
                self._sock, self.state = sock, State.CONNECTING
                self._handshake_deadline = self._clock() + self._handshake_timeout
                return True
            except OSError as exc:
                with suppress(OSError):
                    sock.close()
                self._on_connect_fail(exc)
                return False
            self._on_connected(sock)
            return True
        except OSError as exc:
            self._on_connect_fail(exc)
            return False

    def _on_connect_fail(self, exc: OSError) -> None:
        if exc.errno in (errno.ENOENT, errno.ECONNREFUSED) or isinstance(
            exc, (FileNotFoundError, ConnectionRefusedError)
        ):
            if self._daemon_proc is not None and self._daemon_proc.poll() is not None:
                self._daemon_proc = None
            now = self._clock()
            if self._daemon_proc is None and now - self._last_start_at >= 2.0:
                self._last_start_at = now
                if self._daemon_starter is not None:
                    self._daemon_proc = self._daemon_starter()
                else:
                    try:
                        self._daemon_proc = subprocess.Popen(
                            [self._hc_bin or find_hc_binary(), "server", "start"],
                            stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            close_fds=True,
                            env=self._env,
                        )
                    except OSError as spawn_err:
                        log_kitty_error(f"herdr auto-start failed: {spawn_err}")
        self._schedule_backoff()

    def _on_connected(self, sock: socket.socket) -> None:
        now = self._clock()
        self._sock, self.state = sock, State.HELLO_SENT
        self._hello_rx.clear()
        self._decoder.clear()
        self._tx.clear()
        self._handshake_deadline, self._last_heard = now + self._handshake_timeout, now
        self._tx.extend(
            _json_bytes(
                {
                    "jsonrpc": "2.0",
                    "id": 0,
                    "method": "hello",
                    "params": {"generation": PROTOCOL_GENERATION, "framed": True},
                }
            )
            + b"\n"
        )
        self._flush_tx()

    def _schedule_backoff(self, delay: float | None = None) -> None:
        self._reconnect_at = self._clock() + (self._backoff if delay is None else delay)
        if delay is None:
            self._backoff = min(self._backoff_max, self._backoff * 2.0)

    def _close_sock(self) -> None:
        sock, self._sock, self.state = self._sock, None, State.CLOSED
        if sock is not None:
            with suppress(OSError):
                sock.close()

    def _drop(
        self,
        error: Exception,
        *,
        fail_unsent: bool = False,
        retry: bool | None = None,
        retry_delay: float | None = None,
    ) -> None:
        self._close_sock()
        self._hello_rx.clear()
        self._decoder.clear()
        self._tx.clear()
        self.hello_info = self._sub_req_id = self.event_channel = None
        self._event_buf.clear()
        self._credit.clear()
        self._unknown_frames.clear()
        self._unknown_bytes = 0
        for req_id in list(self._pending):
            call = self._pending[req_id]
            if call.internal:
                self._pending.pop(req_id, None)
            elif call.sent or fail_unsent:
                self._pending.pop(req_id, None)
                if req_id == self._sync_req_id:
                    self._sync_result = (False, error)
                elif call.on_error is not None:
                    self._deferred_replies.append((call.on_error, error))
        if (self._auto_reconnect if retry is None else retry) and not self._closed:
            self._schedule_backoff(retry_delay)

    def _flush_tx(self) -> None:
        sock = self._sock
        while sock is not None and self._tx:
            try:
                sent = sock.send(self._tx)
            except BlockingIOError:
                return
            except InterruptedError:
                continue
            except OSError as exc:
                self._drop(ConnectionError(f"herdr-core write failed: {exc}"))
                return
            if sent <= 0:
                self._drop(ConnectionError("herdr-core closed connection"))
                return
            del self._tx[:sent]

    def _drain_rx(self) -> None:
        sock = self._sock
        while self._sock is sock and self.state in (State.HELLO_SENT, State.FRAMED):
            try:
                chunk = sock.recv(65536) if sock is not None else b""
            except BlockingIOError:
                return
            except InterruptedError:
                continue
            except OSError as exc:
                self._drop(ConnectionError(f"herdr-core read failed: {exc}"))
                return
            if not chunk:
                self._drop(ConnectionError("herdr-core closed connection"))
                return
            self._last_heard = self._clock()
            if self.state == State.HELLO_SENT:
                self._hello_rx.extend(chunk)
                if not self._finish_hello():
                    continue
            else:
                self._decoder.feed(chunk)
            self._decode_frames()

    def _fail_hello(self, err: Exception) -> bool:
        log_kitty_error(f"herdr-core handshake failed: {err}")
        self._handshake_err = err
        self._drop(err, fail_unsent=True, retry_delay=self._backoff_max)
        return False

    def _finish_hello(self) -> bool:
        nl = self._hello_rx.find(b"\n")
        if nl < 0:
            return (
                self._fail_hello(ProtocolError("Hello line exceeded 1 MiB"))
                if len(self._hello_rx) > 1 << 20
                else False
            )
        raw, rest = bytes(self._hello_rx[:nl]), bytes(self._hello_rx[nl + 1 :])
        self._hello_rx.clear()
        try:
            resp = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return self._fail_hello(ProtocolError(f"Invalid hello response: {exc}"))
        if not isinstance(resp, dict):
            return self._fail_hello(ProtocolError("Hello response must be an object"))
        if "error" in resp:
            return self._fail_hello(_rpc_err(resp["error"]))
        res = resp.get("result")
        if not isinstance(res, dict) or res.get("generation") != PROTOCOL_GENERATION:
            got = res.get("generation") if isinstance(res, dict) else None
            return self._fail_hello(
                HerdrRPCError(
                    "unsupported_generation",
                    f"herdr-core protocol generation {got!r} not supported",
                    f"client expects generation {PROTOCOL_GENERATION}",
                )
            )
        if res.get("framed") is not True:
            return self._fail_hello(
                HerdrRPCError(
                    "unsupported_generation",
                    "herdr-core did not negotiate framed mode",
                    "upgrade herdr-core to a version with framed transport support",
                )
            )
        self.hello_info, self.state = res, State.FRAMED
        self._backoff, self._last_heard = self._backoff_initial, self._clock()
        if rest:
            self._decoder.feed(rest)
        self._start_subscribe()
        if self.state != State.FRAMED:
            return False
        for call in list(self._pending.values()):
            if not call.sent:
                call.sent = True
                self._tx.extend(encode_frame(0, KIND_DATA, call.payload))
        self._flush_tx()
        return self.state == State.FRAMED

    def _decode_frames(self) -> None:
        try:
            frames = self._decoder.decode_all()
        except ProtocolError as exc:
            log_kitty_error(f"herdr-core framing error: {exc}")
            self._drop(exc)
            return
        for ch, kind, payload in frames:
            if self.state != State.FRAMED:
                return
            if ch == 0:
                if kind == KIND_DATA:
                    self._on_control(payload)
                elif kind == KIND_CLOSE:
                    self._drop(ConnectionError("herdr-core closed control channel"))
                    return
            elif ch == self.event_channel:
                self._on_event_frame(ch, kind, payload)
            elif self._sub_req_id is not None:
                if self._unknown_bytes + len(payload) > MAX_FRAME_PAYLOAD:
                    self._drop(ProtocolError("unknown channel buffer overflowed"))
                    return
                self._unknown_frames.setdefault(ch, []).append((kind, payload))
                self._unknown_bytes += len(payload)

    def _on_control(self, payload: bytes) -> None:
        try:
            resp = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            log_kitty_error(f"herdr-core malformed reply: {exc}")
            return
        if not isinstance(resp, dict) or not isinstance(req_id := resp.get("id"), int):
            return
        call = self._pending.pop(req_id, None)
        if call is None:
            return
        if req_id == self._sub_req_id:
            self._sub_req_id = None
            self._on_subscribe_reply(resp)
        elif "error" in resp:
            err = _rpc_err(resp["error"])
            if req_id == self._sync_req_id:
                self._sync_result = (False, err)
            elif call.on_error is not None:
                self._deferred_replies.append((call.on_error, err))
        else:
            res = resp.get("result")
            if req_id == self._sync_req_id:
                self._sync_result = (True, res)
            elif call.on_reply is not None:
                self._deferred_replies.append((call.on_reply, res))

    def _on_subscribe_reply(self, resp: dict[str, Any]) -> None:
        if "error" in resp:
            err: Exception = _rpc_err(resp["error"])
            log_kitty_error(f"herdr-core events.subscribe failed: {err}")
            self._drop(err)
            return
        res = resp.get("result")
        ch = res.get("channel") if isinstance(res, dict) else None
        if not isinstance(res, dict) or not isinstance(ch, int) or ch <= 0:
            err = ProtocolError("herdr-core events.subscribe returned invalid channel")
            log_kitty_error(str(err))
            self._drop(err)
            return
        seq = int(res.get("seq") or 0)
        is_reconnect, self._subscribed_once = self._subscribed_once, True
        self.event_channel, self.last_seq, self._min_seq = ch, seq, seq
        self._event_buf.clear()
        self._deferred_events.append(
            (
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {"seq": seq, "terminals": res.get("terminals") or []},
                },
                is_reconnect,
            )
        )
        buffered = self._unknown_frames.pop(ch, [])
        self._unknown_frames.clear()
        self._unknown_bytes = 0
        for kind, payload in buffered:
            if self.state == State.FRAMED and self.event_channel == ch:
                self._on_event_frame(ch, kind, payload)

    def _on_event_frame(self, ch: int, kind: int, payload: bytes) -> None:
        if kind == KIND_CLOSE:
            self.event_channel = None
            self._event_buf.clear()
            self._credit.pop(ch, None)
            self._start_subscribe()
            return
        if kind != KIND_DATA:
            return
        if payload:
            self._credit[ch] = self._credit.get(ch, 0) + len(payload)
            if self._credit[ch] >= CREDIT_THRESHOLD:
                self._flush_credits(force=False)
                self._flush_tx()
        if len(self._event_buf) + len(payload) > MAX_FRAME_PAYLOAD:
            self._drop(ProtocolError("event stream line exceeded max payload"))
            return
        self._event_buf.extend(payload)
        while (nl := self._event_buf.find(b"\n")) >= 0:
            line = bytes(self._event_buf[:nl])
            del self._event_buf[: nl + 1]
            if not line:
                continue
            try:
                msg = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if not isinstance(msg, dict):
                continue
            method = msg.get("method")
            raw_params = msg.get("params")
            params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}
            seq = params.get("seq")
            if method == "heartbeat":
                if isinstance(seq, int) and seq > self.last_seq:
                    self.last_seq = seq
            elif method == "missed":
                if isinstance(seq, int):
                    self._min_seq, self.last_seq = seq, max(self.last_seq, seq)
                self._deferred_events.append((msg, False))
            elif method == "event":
                if isinstance(seq, int):
                    if seq <= self._min_seq:
                        continue
                    self.last_seq = max(self.last_seq, seq)
                self._deferred_events.append((msg, False))

    def _flush_credits(self, *, force: bool) -> None:
        for ch, amt in list(self._credit.items()):
            if amt > 0 and (force or amt >= CREDIT_THRESHOLD):
                self._credit[ch] = 0
                while amt > 0:
                    chunk = min(amt, 0xFFFFFFFF)
                    self._tx.extend(
                        encode_frame(ch, KIND_CREDIT, struct.pack("<I", chunk))
                    )
                    amt -= chunk

    def _expire_pending(self, now: float) -> None:
        for req_id in list(self._pending):
            if req_id == self._sync_req_id or now < self._pending[req_id].deadline:
                continue
            call = self._pending.pop(req_id)
            if req_id == self._sub_req_id:
                self._sub_req_id = None
                self._drop(TimeoutError("herdr-core events.subscribe timed out"))
                return
            if call.on_error is not None:
                self._deferred_replies.append(
                    (call.on_error, TimeoutError(f"herdr RPC {call.method} timed out"))
                )

    def _dispatch(self) -> None:
        while self._deferred_replies and not self._closed:
            cb, arg = self._deferred_replies.popleft()
            try:
                cb(arg)
            except Exception as exc:  # noqa: BLE001 — isolate callback errors
                log_kitty_error(f"herdr transport callback error: {exc!r}")
        while self._deferred_events and not self._closed:
            msg, is_rec = self._deferred_events.popleft()
            if self._event_handler is not None:
                try:
                    self._event_handler(msg, is_rec)
                except Exception as exc:  # noqa: BLE001 — isolate event handler errors
                    log_kitty_error(f"herdr event handler error: {exc!r}")
