from __future__ import annotations

import importlib
import json
import posixpath
from contextlib import suppress
from typing import TYPE_CHECKING, Any, NamedTuple
from urllib.parse import unquote, urlparse

from .common import RECOVERABLE_ERRORS, kitty_fdt
from .rpc import HerdrClient, find_hc_binary

if TYPE_CHECKING:
    from .windows import WindowRegistry

# Fallback matches kittens/remote_file/main.py:is_ssh_kitten_sentinel.
_DEFAULT_SSH_KITTEN_SENTINEL = "!#*&$#($ssh-kitten)(##$"

# POSIX sh shim invoked by Kitty's remote_file kitten for non-SSH (`via` / network)
# machines. Kitty passes `<machine> cat <quoted_path>` for downloads and
# `<machine> cat > <quoted_path>` for uploads; we refuse downloads > 8 MiB so
# herdr-core's `machine.exec` stdout cap cannot silently truncate an edited file.
_HC_EXEC_SHIM = (
    'm=$1; shift; IFS=" "; '
    'if [ "$#" -eq 3 ] && [ "$1" = "cat" ] && [ "$2" = ">" ]; then '
    'exec "$0" exec -i --on "$m" -- sh -c "cat > $3"; '
    'elif [ "$#" -eq 2 ] && [ "$1" = "cat" ]; then '
    'exec "$0" exec --on "$m" -- sh -c '
    "'sz=$(wc -c < '\"$2\"') || exit 1; "
    "[ $((sz)) -le 8388608 ] || "
    '{ echo "herdr remote_file: file exceeds 8 MiB hc exec limit" >&2; exit 1; }; '
    "exec cat '\"$2\"''; "
    'else exec "$0" exec --on "$m" -- sh -c "$*"; fi'
)


class MachineInfo(NamedTuple):
    name: str
    target: str
    host: str
    via: bool = False
    network: bool = False
    state: str = ""


def _ssh_kitten_sentinel() -> str:
    with suppress(ImportError, AttributeError):
        val = getattr(
            importlib.import_module("kittens.remote_file.main"),
            "is_ssh_kitten_sentinel",
            None,
        )
        if isinstance(val, str) and val:
            return val
    return _DEFAULT_SSH_KITTEN_SENTINEL


def _allow_hyperlinks() -> bool:
    with suppress(ImportError, RuntimeError, AttributeError):
        return bool(kitty_fdt().get_options().allow_hyperlinks)
    return True


def parse_machine_info(raw: Any) -> MachineInfo | None:
    if not isinstance(raw, dict):
        return None
    name = str(raw.get("name") or "").strip()
    if not name:
        return None
    return MachineInfo(
        name=name,
        target=str(raw.get("target") or "").strip(),
        host=str(raw.get("host") or "").strip(),
        via=bool(raw.get("via", False)),
        network=bool(raw.get("network", False)),
        state=str(raw.get("state") or "").strip(),
    )


def parse_ssh_target(target: str) -> tuple[str, int]:
    """Parse a herdr-core SSH target into (destination, port) for Kitty remote_file."""
    clean = target.strip()
    if not clean:
        raise ValueError("Machine has an empty SSH target.")
    if clean.lower().startswith("ssh://"):
        parsed = urlparse(clean)
        host = parsed.hostname or ""
        if not host:
            raise ValueError(f"Invalid SSH target {target!r}: missing host.")
        user = unquote(parsed.username) if parsed.username else ""
        dest = f"{user}@{host}" if user else host
        port = parsed.port or 0
        return dest, port
    return clean, 0


def build_remote_file_conn_data(
    machine: MachineInfo,
    *,
    hc_bin: str | None = None,
) -> list[Any]:
    """Build Kitty remote_file --ssh-connection-data JSON list for a herdr machine."""
    if not machine.via and not machine.network:
        dest, port = parse_ssh_target(machine.target)
        return ["ssh", dest, port] if port > 0 else ["ssh", dest]
    resolved_hc = hc_bin or find_hc_binary()
    return [
        _ssh_kitten_sentinel(),
        "/bin/sh",
        "-c",
        _HC_EXEC_SHIM,
        resolved_hc,
        "--",
        machine.name,
    ]


def _parse_file_url(url: str, *, hyperlink_id: int) -> tuple[str, str] | None:
    """Return (netloc, unquoted_path) if url is a file URL eligible for remote_file."""
    try:
        purl = urlparse(url)
    except ValueError:
        return None
    scheme = purl.scheme.lower()
    if hyperlink_id:
        if scheme not in ("", "file"):
            return None
        if scheme == "" and not purl.netloc and not purl.path.startswith("/"):
            return None
    elif scheme != "file":
        return None
    path = unquote(purl.path)
    if not path:
        return None
    return purl.netloc, path


def resolve_remote_file_target(
    netloc: str,
    path: str,
    *,
    machine_host: str,
    machine_name: str,
    remote_cwd: str | None = None,
) -> tuple[str, str] | None:
    """Resolve (hostname, remote_path) for Kitty remote_file on a remote herdr pane."""
    if not path:
        return None
    if path.startswith("/"):
        remote_path = path
    elif remote_cwd and remote_cwd.startswith("/"):
        remote_path = posixpath.normpath(posixpath.join(remote_cwd, path))
    else:
        return None

    host_part = netloc.rsplit("@", 1)[-1]
    if host_part.startswith("["):
        netloc_host = host_part[1:].partition("]")[0]
    else:
        netloc_host = host_part.partition(":")[0]
    if not netloc_host or netloc_host.lower() == "localhost":
        hostname = machine_host or machine_name
    else:
        hostname = netloc_host
    return hostname, remote_path


class RemoteFileController:
    """Bridges remote file:// URLs in herdr panes to Kitty's built-in remote_file kitten."""

    def __init__(self, windows: WindowRegistry, client: HerdrClient) -> None:
        self._windows = windows
        self._client = client

    def _lookup_machine(self, machine_name: str) -> MachineInfo | None:
        listing = self._client.machine_list(timeout=HerdrClient.REMOTE_CWD_TIMEOUT)
        for raw in listing.get("machines") or ():
            info = parse_machine_info(raw)
            if info is not None and info.name == machine_name:
                return info
        return None

    def handle_open_url(
        self,
        boss: Any,
        window: Any,
        url: str,
        hyperlink_id: int,
        _cwd: str = "",
    ) -> bool:
        if hyperlink_id and not _allow_hyperlinks():
            return False

        key, _ = self._windows.ensure_bound(window)
        if key is None or key.machine is None:
            return False

        parsed = _parse_file_url(url, hyperlink_id=hyperlink_id)
        if parsed is None:
            return False
        netloc, raw_path = parsed

        try:
            machine = self._lookup_machine(key.machine)
        except RECOVERABLE_ERRORS as exc:
            boss.show_error("herdr-core (remote file)", str(exc))
            return True
        if machine is None:
            boss.show_error(
                "herdr-core (remote file)",
                f"Unknown herdr-core machine {key.machine!r}.",
            )
            return True

        remote_cwd = (
            None
            if raw_path.startswith("/")
            else self._windows.resolve_cwd(window, target_machine=key.machine)
        )
        resolved = resolve_remote_file_target(
            netloc,
            raw_path,
            machine_host=machine.host,
            machine_name=machine.name,
            remote_cwd=remote_cwd,
        )
        if resolved is None:
            return False
        hostname, remote_path = resolved

        try:
            conn_data = build_remote_file_conn_data(machine)
        except (FileNotFoundError, ValueError) as exc:
            boss.show_error("herdr-core (remote file)", str(exc))
            return True

        kitten_args = (
            "--hostname",
            hostname,
            "--path",
            remote_path,
            "--ssh-connection-data",
            json.dumps(conn_data),
        )
        if hasattr(boss, "run_kitten_with_metadata"):
            boss.run_kitten_with_metadata("remote_file", kitten_args, window=window)
        else:
            boss.run_kitten("remote_file", *kitten_args)
        return True
