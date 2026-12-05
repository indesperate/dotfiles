from __future__ import annotations

import importlib
import secrets
from contextlib import suppress
from typing import Any, NamedTuple, TypedDict

SESSIONS_DOC = "kitty-sessions"
DEFAULT_HISTORY_LINES = 2000

USER_VAR_HC_ID = "hc_id"
USER_VAR_HC_SESSION = "hc_session"
LABEL_KITTY_SESSION = "kitty_session"
LABEL_KITTY_SEEN_MS = "kitty_seen_ms"

_TASK_ARGV0_MARKER = "herdr-hc-task"
OSC_UNSEEN_STATES = frozenset({"done", "error"})
OSC_JUMP_PRIORITY: dict[str, int] = {
    "blocked": 6,
    "error": 5,
    "done": 3,
}
_ADJECTIVES = (
    "amber",
    "brisk",
    "calm",
    "cedar",
    "clear",
    "coral",
    "crisp",
    "dawn",
    "ember",
    "frost",
    "ivory",
    "lunar",
    "misty",
    "olive",
    "quiet",
    "swift",
)
_NOUNS = (
    "brook",
    "cliff",
    "cloud",
    "crane",
    "finch",
    "fjord",
    "fox",
    "grove",
    "hawk",
    "maple",
    "otter",
    "peak",
    "pine",
    "reef",
    "river",
    "stone",
)


class SessionKey(NamedTuple):
    machine: str | None
    name: str

    @property
    def display(self) -> str:
        return f"{self.machine}:{self.name}" if self.machine else self.name

    @property
    def window_title(self) -> str:
        return (
            f"herdr [{self.name} @ {self.machine}]"
            if self.machine
            else f"herdr [{self.name}]"
        )


class WindowSnap(TypedDict):
    hc_id: str
    kitty_window_id: int


class TabSnap(TypedDict):
    title: str
    layout: str
    enabled_layouts: list[str]
    layout_state: dict[str, Any] | None
    active_hc_id: str | None
    windows: list[WindowSnap]


class SessionSnapshot(TypedDict):
    active_tab_index: int
    tabs: list[TabSnap]


def random_session_name() -> str:
    return f"{secrets.choice(_ADJECTIVES)}-{secrets.choice(_NOUNS)}"


def parse_session_spec(raw: str) -> SessionKey:
    text = raw.strip()
    if ":" in text:
        mach_part, _, sess_part = text.partition(":")
        machine = mach_part.strip() or None
        name = sess_part.strip()
    else:
        machine = None
        name = text
    if not name or ":" in name or "\n" in name or "\r" in name:
        raise ValueError(
            f"Invalid session name {raw!r}: cannot be empty or contain ':'."
        )
    return SessionKey(machine, name)


def addr_machine(address: str) -> str | None:
    if "/" in address:
        return address.partition("/")[0] or None
    return None


def strip_machine_prefix(address: str, machine: str | None) -> str:
    if machine and address.startswith(f"{machine}/"):
        return address[len(machine) + 1 :]
    return address


def qualify_address(address: str, machine: str | None) -> str:
    if address and machine and "/" not in address:
        return f"{machine}/{address}"
    return address


def is_task_cmdline(cmdline: list[str] | tuple[str, ...] | None) -> bool:
    return bool(cmdline and len(cmdline) >= 4 and cmdline[3] == _TASK_ARGV0_MARKER)


def term_seen_ms(term: dict[str, Any]) -> int:
    raw = (term.get("labels") or {}).get(LABEL_KITTY_SEEN_MS)
    if not raw:
        return 0
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 0


def term_root_status_is_seen(term: dict[str, Any]) -> bool:
    root = term.get("status")
    if (
        not isinstance(root, dict)
        or str(root.get("state") or "") not in OSC_UNSEEN_STATES
    ):
        return False
    raw_ms = term.get("status_ms")
    seen_ms = term_seen_ms(term)
    return isinstance(raw_ms, (int, float)) and seen_ms > 0 and int(raw_ms) <= seen_ms


def hc_term_osc_records(
    term: dict[str, Any], *, include_seen: bool = False
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    root = term.get("status")
    if isinstance(root, dict) and root.get("state"):
        seen = term_root_status_is_seen(term)
        if not seen or include_seen:
            rec: dict[str, Any] = {"id": "", **root}
            if seen:
                rec["seen"] = True
            records.append(rec)
    raw_sub = term.get("records")
    if isinstance(raw_sub, dict):
        for rid, rec in raw_sub.items():
            if isinstance(rec, dict) and rec.get("state"):
                records.append({"id": str(rid), **rec})
    return records


def hc_term_jump_priority(term: dict[str, Any] | None) -> int:
    if not term:
        return 0
    prio = max(
        (
            OSC_JUMP_PRIORITY.get(str(r.get("state") or ""), 0)
            for r in hc_term_osc_records(term)
        ),
        default=0,
    )
    if not term.get("rm", True) and term.get("state") != "live":
        raw_fin = term.get("finished_ms")
        seen_ms = term_seen_ms(term)
        if not (
            isinstance(raw_fin, (int, float))
            and seen_ms > 0
            and int(raw_fin) <= seen_ms
        ):
            prio = max(prio, 4 if term.get("exit_code") not in (None, 0) else 2)
    return prio


def history_lines() -> int:
    with suppress(RuntimeError):
        opts = importlib.import_module("kitty.fast_data_types").get_options()
        lines = int(opts.scrollback_lines)
        if lines >= 0:
            return lines
    return DEFAULT_HISTORY_LINES


def make_attach_exec_prefix(hc_bin: str, address: str) -> list[str]:
    # Drops Kitty's trailing shell argv and replaces /bin/sh with `hc attach`.
    return [
        "/bin/sh",
        "-c",
        'exec "$1" attach --history "$2" "$3"',
        "herdr-hc-wrap",
        hc_bin,
        str(history_lines()),
        address,
    ]


def make_task_viewer_cmd(hc_bin: str, address: str) -> list[str]:
    script = (
        '"$1" attach --history "$2" "$3" 2>/dev/null || "$1" read --lines "$2" "$3"; '
        'printf "\\n[%s — press Enter to close]" "$3"; '
        "IFS= read -r _; "
        '"$1" rm "$3" 2>/dev/null || true'
    )
    return [
        "/bin/sh",
        "-c",
        script,
        _TASK_ARGV0_MARKER,
        hc_bin,
        str(history_lines()),
        address,
    ]
