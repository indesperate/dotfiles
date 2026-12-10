from __future__ import annotations

import base64
import importlib
import json
import os
import re
import secrets
import subprocess
from contextlib import suppress
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, NamedTuple, NotRequired, TypedDict

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

HOME = os.path.expanduser("~")
SESSIONS_DOC = "kitty-sessions"
HUB_WIDTH_PCT = 80
HUB_HEIGHT_PCT = 65
PEEK_WIDTH_PCT = 82
PEEK_HEIGHT_PCT = 78
HUB_MIN_ROWS = 4
HUB_VIEW_INBOX = "inbox"
HUB_VIEW_TREE = "tree"

_DEFAULT_HISTORY_LINES = 2000

USER_VAR_HC_ACTION = "hc_act"
USER_VAR_HC_HUB = "hc_hub"
USER_VAR_HC_PEEK = "hc_peek"
USER_VAR_HC_BAR = "hc_bar"
USER_VAR_HC_ID = "hc_id"
USER_VAR_HC_SESSION = "hc_session"
LABEL_KITTY_SESSION = "kitty_session"

RECOVERABLE_ERRORS = (
    OSError,
    RuntimeError,
    ValueError,
    KeyError,
    subprocess.SubprocessError,
)

OSC_URGENT_STATES = frozenset({"blocked", "error"})
INBOX_SECTIONS = frozenset({"osc", "task"})
WRAPPER_BIN_NAMES = frozenset(
    {"hc", "herdr-core", "herdr-hc-wrap", "herdr-hc-task", "herdr-hc-peek"}
)
WRAPPER_TITLES = WRAPPER_BIN_NAMES | {"sh"}
SHELL_BIN_NAMES = frozenset({"sh", "bash", "zsh", "fish", "dash", "ash"})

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
    updated_ms: NotRequired[int]


class TabInfo(NamedTuple):
    title: str
    panes: tuple[str, ...] = ()
    active_hc_id: str = ""
    # Recursive split tree: {"h": bool, "bias": float, "one": node, "two": node} or hc_id str.
    splits: Any = None


class StatusEntry(NamedTuple):
    key: str
    section: str  # "osc" | "task" | "session" | "pane"
    state: str
    kind: str | None = None
    progress: int | None = None
    app: str = ""
    record_id: str = ""
    title: str = ""
    msg: str = ""
    session: str = ""
    tab_title: str = ""
    cwd: str = ""
    window_id: int | None = None
    hc_id: str = ""
    exit_code: int | None = None
    status_counts: tuple[tuple[str, int], ...] = ()

    @property
    def is_open(self) -> bool:
        return self.window_id is not None


@dataclass(frozen=True)
class StatusSnapshot:
    entries: list[StatusEntry]
    session_panes: dict[str, list[StatusEntry]]
    session_tabs: dict[str, list[TabInfo]] = field(default_factory=dict)
    machines: tuple[tuple[str, str], ...] = ()
    error: str = ""
    current_session: str = ""


def random_session_name() -> str:
    return f"{secrets.choice(_ADJECTIVES)}-{secrets.choice(_NOUNS)}"


def validate_session_name(raw: str) -> str:
    name = raw.strip()
    if not name or ":" in name or "\n" in name or "\r" in name:
        raise ValueError(
            f"Invalid session name {raw!r}: cannot be empty or contain ':'."
        )
    return name


_MACHINE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,31}$")


def validate_machine_name(raw: str) -> str:
    name = raw.strip()
    if not name or not _MACHINE_NAME_RE.match(name) or name == "local":
        raise ValueError(
            f"Invalid machine name {raw!r}: use 1-32 of a-z, 0-9, '.', '_', '-'."
        )
    return name


def split_session_display(session: str) -> tuple[str | None, str]:
    if ":" in session:
        machine, name = session.split(":", 1)
        return machine or None, name
    return None, session


def parse_session_spec(raw: str) -> SessionKey:
    machine, name_part = split_session_display(raw.strip())
    machine = machine.strip() or None if machine else None
    try:
        name = validate_session_name(name_part)
    except ValueError as exc:
        raise ValueError(
            f"Invalid session name {raw!r}: cannot be empty or contain ':'."
        ) from exc
    return SessionKey(machine, name)


_CWD_MAX_LEN = 32
_CWD_TRUNCATION_LEN = 2
_CWD_FISH_DIR_LEN = 2
_REMOTE_HOME_ROOTS = frozenset({"home", "Users"})


def _fish_shorten_segment(seg: str, length: int = _CWD_FISH_DIR_LEN) -> str:
    if not seg or seg == "~" or length <= 0:
        return seg
    dots = len(seg) - len(seg.lstrip("."))
    if dots >= len(seg):
        return seg
    return seg[: dots + length]


def _truncate_segment(seg: str, max_len: int) -> str:
    if len(seg) <= max_len:
        return seg
    return seg[: max(1, max_len - 1)] + "…"


def _split_cwd_home(path: str, *, remote: bool) -> tuple[bool, list[str], str]:
    home = HOME.rstrip("/")
    if path == "~" or path.startswith("~/"):
        rel = path[1:].lstrip("/")
        return True, [p for p in rel.split("/") if p], "~/"
    if home and (path == home or path.startswith(home + "/")):
        rel = path[len(home) :].lstrip("/")
        return True, [p for p in rel.split("/") if p], "~/"
    parts = [p for p in path.split("/") if p]
    if (
        remote
        and path.startswith("/")
        and len(parts) >= 2
        and parts[0] in _REMOTE_HOME_ROOTS
    ):
        return True, parts[2:], "~/"
    return False, parts, "/" if path.startswith("/") else ""


def short_cwd(
    cwd: str,
    *,
    max_len: int = _CWD_MAX_LEN,
    remote: bool = False,
) -> str:
    if not cwd:
        return ""
    path = cwd.rstrip("/") or "/"
    in_home, parts, lead = _split_cwd_home(path, remote=remote)
    if in_home and not parts:
        return "~"
    if not parts:
        return "/" if path == "/" else path

    raw_parents = (
        parts[:-_CWD_TRUNCATION_LEN] if len(parts) > _CWD_TRUNCATION_LEN else []
    )
    raw_tail = parts[-_CWD_TRUNCATION_LEN:]

    def _join(
        parents: Sequence[str], tail: Sequence[str], *, clipped: bool = False
    ) -> str:
        prefix = ("~/…/" if in_home else "…/") if clipped else lead
        segs = [*parents, *tail]
        return prefix + "/".join(segs)

    # 1. Exact Starship style: fish-shorten hidden ancestors to fish_dir_len, keep last 2 full.
    parents_2 = [_fish_shorten_segment(p) for p in raw_parents]
    result = _join(parents_2, raw_tail)
    if len(result) <= max_len:
        return result

    # 2. If tight, fold earlier tail segments into fish-shortened parents while keeping leaf full.
    leaf = raw_tail[-1]
    all_raw_parents = parts[:-1]
    if len(raw_tail) > 1:
        parents_2_all = [_fish_shorten_segment(p) for p in all_raw_parents]
        result = _join(parents_2_all, (leaf,))
        if len(result) <= max_len:
            return result

    # 3. Tighten ancestor segments to 1-char fish style before dropping any parent.
    parents_1 = [_fish_shorten_segment(p, 1) for p in all_raw_parents]
    result = _join(parents_1, (leaf,))
    if len(result) <= max_len:
        return result

    # 4. Drop leftmost parents with `…/` only when doing so actually reduces length.
    trimmed = list(parents_1)
    while trimmed:
        cand = _join(trimmed[1:], (leaf,), clipped=True)
        if len(cand) >= len(result) and len(trimmed) == 1:
            break
        trimmed.pop(0)
        result = cand
        if len(result) <= max_len:
            return result

    # 5. Truncate the leaf itself to stay within max_len.
    prefix_len = len(result) - len(leaf)
    return result[:prefix_len] + _truncate_segment(leaf, max(2, max_len - prefix_len))


def log_kitty_error(msg: str) -> None:
    with suppress(ImportError):
        importlib.import_module("kitty.utils").log_error(msg)


def kitty_fdt() -> Any:
    return importlib.import_module("kitty.fast_data_types")


def schedule_kitty_timer(
    interval: float, callback: Callable[[int | None], None]
) -> int | None:
    try:
        return int(kitty_fdt().add_timer(callback, interval, False))
    except (ImportError, RuntimeError):
        callback(None)
        return None


def cancel_kitty_timer(timer_id: int | None) -> None:
    if timer_id is not None:
        with suppress(ImportError, RuntimeError):
            kitty_fdt().remove_timer(timer_id)


def iter_tm_windows(tm: Any) -> Iterator[Any]:
    for tab in tm.tabs:
        yield from tab


def encode_kitty_cmd(name: str, payload: dict[str, Any]) -> bytes:
    version = [int(x) for x in importlib.import_module("kitty.constants").version]
    return encode_hub_dcs(
        {
            "cmd": name,
            "version": version,
            "no_response": True,
            "payload": payload,
        }
    )


def encode_hub_dcs(msg: dict[str, Any]) -> bytes:
    body = (
        "@kitty-cmd" + json.dumps(msg, separators=(",", ":"), ensure_ascii=True)
    ).encode("ascii")
    return b"\x1bP" + body + b"\x1b\\"


def encode_hub_osc(payload: dict[str, Any]) -> bytes:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    b64 = base64.b64encode(raw)
    return (
        b"\x1b]1337;SetUserVar="
        + USER_VAR_HC_ACTION.encode("ascii")
        + b"="
        + b64
        + b"\x07"
    )


def decode_hub_osc_value(raw: str) -> dict[str, Any]:
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise TypeError("Hub OSC payload must be a JSON object.")
    return data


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


def term_cwd(term: dict[str, Any]) -> str:
    fg = term.get("foreground")
    fg_cwd = fg.get("cwd") if isinstance(fg, dict) else None
    return str(fg_cwd or term.get("cwd") or "")


def term_label_session(term: dict[str, Any]) -> str:
    labels = term.get("labels")
    if isinstance(labels, dict):
        return str(labels.get(LABEL_KITTY_SESSION) or "")
    return ""


def term_root_state(term: dict[str, Any]) -> str:
    root = term.get("status")
    return str(root.get("state") or "") if isinstance(root, dict) else ""


def term_is_task(term: dict[str, Any]) -> bool:
    return not term.get("rm", True)


def term_is_restorable(term: dict[str, Any]) -> bool:
    return term.get("state") == "live" or term_is_task(term)


def term_is_live_with_pid(term: dict[str, Any]) -> bool:
    return term.get("state") == "live" and term.get("pid") is not None


def term_is_lost(term: dict[str, Any]) -> bool:
    return term.get("state") == "live" and (
        term.get("pid") is None or term.get("reason") is not None
    )


def listing_terms_by_addr(listing: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    return {
        str(t["address"]): t
        for t in ((listing or {}).get("terminals") or ())
        if isinstance(t, dict) and t.get("address")
    }


def listing_machine_states(listing: dict[str, Any] | None) -> dict[str, str]:
    return {
        str(m["name"]): str(m.get("state") or "")
        for m in ((listing or {}).get("machines") or ())
        if isinstance(m, dict) and m.get("name")
    }


def term_session_name(
    addr: str, terms_by_addr: dict[str, dict[str, Any]]
) -> str | None:
    cur = addr
    visited: set[str] = set()
    while cur and cur not in visited:
        visited.add(cur)
        info = terms_by_addr.get(cur)
        if info is None:
            break
        if name := term_label_session(info):
            return name
        raw_parent = info.get("parent")
        if not raw_parent:
            break
        cur = qualify_address(str(raw_parent), addr_machine(cur))
    return None


def session_restorable_terms(
    key: SessionKey, terms_by_addr: dict[str, dict[str, Any]]
) -> list[tuple[str, dict[str, Any]]]:
    return [
        (addr, info)
        for addr, info in terms_by_addr.items()
        if addr_machine(addr) == key.machine
        and term_is_restorable(info)
        and term_session_name(addr, terms_by_addr) == key.name
    ]


def hc_term_osc_records(term: dict[str, Any]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    has_root = False
    root = term.get("status")
    if isinstance(root, dict) and root.get("state"):
        records.append({"id": "", **root})
        has_root = True
    raw_sub = term.get("records")
    if isinstance(raw_sub, dict):
        for rid, rec in raw_sub.items():
            rid_s = str(rid)
            if (
                (not rid_s and has_root)
                or not isinstance(rec, dict)
                or not rec.get("state")
            ):
                continue
            records.append({"id": rid_s, **rec})
    return records


def snapshot_layout_payload(snapshot: SessionSnapshot) -> dict[str, Any]:
    return {
        "active_tab_index": snapshot["active_tab_index"],
        "tabs": snapshot["tabs"],
    }


def make_single_tab_snap(hc_id: str, *, title: str = "") -> TabSnap:
    return {
        "title": title,
        "layout": "splits",
        "enabled_layouts": ["splits", "stack"],
        "layout_state": None,
        "active_hc_id": hc_id,
        "windows": [{"hc_id": hc_id, "kitty_window_id": 0}],
    }


def make_initial_snapshot(
    hc_id: str, *, updated_ms: int | None = None
) -> SessionSnapshot:
    snap: SessionSnapshot = {
        "active_tab_index": 0,
        "tabs": [make_single_tab_snap(hc_id)],
    }
    if updated_ms is not None:
        snap["updated_ms"] = updated_ms
    return snap


def _opt_int(val: Any) -> int | None:
    return int(val) if val is not None else None


def _tab_info_from_dict(raw: dict[str, Any]) -> TabInfo:
    return TabInfo(
        title=str(raw.get("title") or ""),
        panes=tuple(str(p) for p in (raw.get("panes") or ()) if p),
        active_hc_id=str(raw.get("active_hc_id") or ""),
        splits=raw.get("splits"),
    )


def _rewrite_split_node(node: Any, id_to_hc: dict[int, str]) -> Any:
    if isinstance(node, int):
        return id_to_hc.get(node)
    if not isinstance(node, dict):
        return None
    one = _rewrite_split_node(node.get("one"), id_to_hc)
    two = _rewrite_split_node(node.get("two"), id_to_hc)
    if one is None:
        return two
    if two is None:
        return one
    return {
        "h": bool(node.get("horizontal", True)),
        "bias": float(node.get("bias", 0.5)),
        "one": one,
        "two": two,
    }


def tab_info_from_snap(
    tab_snap: TabSnap,
    *,
    live_hc_ids: set[str] | None = None,
) -> TabInfo | None:
    windows = [
        w
        for w in tab_snap.get("windows") or ()
        if w.get("hc_id") and (live_hc_ids is None or w["hc_id"] in live_hc_ids)
    ]
    if not windows:
        return None
    panes = tuple(str(w["hc_id"]) for w in windows)
    active_hc = str(tab_snap.get("active_hc_id") or "")
    if active_hc not in panes:
        active_hc = panes[0]

    splits: Any = None
    lstate = tab_snap.get("layout_state")
    if isinstance(lstate, dict):
        pairs = lstate.get("pairs")
        if pairs is None and isinstance(lstate.get("other_layouts"), dict):
            sp_state = lstate["other_layouts"].get("splits")
            if isinstance(sp_state, dict):
                pairs = sp_state.get("pairs")
        if isinstance(pairs, dict):
            wid_to_hc = {
                int(w["kitty_window_id"]): str(w["hc_id"])
                for w in windows
                if w.get("kitty_window_id")
            }
            id_to_hc = dict(wid_to_hc)
            all_wins = lstate.get("all_windows")
            if isinstance(all_wins, dict):
                for grp in all_wins.get("window_groups") or ():
                    if not isinstance(grp, dict) or grp.get("id") is None:
                        continue
                    for wid in grp.get("window_ids") or ():
                        if (hc := wid_to_hc.get(int(wid))) is not None:
                            id_to_hc[int(grp["id"])] = hc
                            break
            splits = _rewrite_split_node(pairs, id_to_hc)

    return TabInfo(
        title=str(tab_snap.get("title") or ""),
        panes=panes,
        active_hc_id=active_hc,
        splits=splits,
    )


def _status_entry_from_dict(raw: dict[str, Any]) -> StatusEntry:
    raw_kind = raw.get("kind")
    return StatusEntry(
        key=str(raw["key"]),
        section=str(raw["section"]),
        state=str(raw["state"]),
        kind=str(raw_kind) if raw_kind is not None else None,
        progress=_opt_int(raw.get("progress")),
        app=str(raw.get("app") or ""),
        record_id=str(raw.get("record_id") or ""),
        title=str(raw.get("title") or ""),
        msg=str(raw.get("msg") or ""),
        session=str(raw.get("session") or ""),
        tab_title=str(raw.get("tab_title") or ""),
        cwd=str(raw.get("cwd") or ""),
        window_id=_opt_int(raw.get("window_id")),
        hc_id=str(raw.get("hc_id") or ""),
        exit_code=_opt_int(raw.get("exit_code")),
        status_counts=tuple(
            (str(pair[0]), int(pair[1]))
            for pair in (raw.get("status_counts") or ())
            if len(pair) >= 2
        ),
    )


def normalize_hub_view(raw: str | None) -> str:
    return HUB_VIEW_TREE if raw == HUB_VIEW_TREE else HUB_VIEW_INBOX


def encode_hub_snapshot_dcs(
    snapshot: StatusSnapshot,
    *,
    shown: bool = False,
    view: str | None = None,
    current_session: str | None = None,
) -> bytes:
    # NamedTuple._asdict() is JSON-ready: nested tuples serialize as lists.
    payload: dict[str, Any] = {
        "herdr": "snapshot",
        "entries": [e._asdict() for e in snapshot.entries],
        "session_panes": {
            sname: [p._asdict() for p in panes]
            for sname, panes in snapshot.session_panes.items()
        },
        "session_tabs": {
            sname: [t._asdict() for t in tabs]
            for sname, tabs in snapshot.session_tabs.items()
        },
        "machines": [[name, state] for name, state in snapshot.machines],
        "error": snapshot.error,
        "shown": shown,
    }
    if view is not None:
        payload["view"] = normalize_hub_view(view)
    cur_sess = snapshot.current_session if current_session is None else current_session
    if cur_sess:
        payload["current_session"] = cur_sess
    return encode_hub_dcs(payload)


def encode_hub_hidden_dcs() -> bytes:
    return encode_hub_dcs({"herdr": "hidden"})


def encode_hub_reply_dcs(
    req_id: int, *, error: str | None = None, machine: str | None = None
) -> bytes:
    payload: dict[str, Any] = {"herdr": "reply", "id": req_id}
    if error is not None:
        payload["error"] = error
    if machine:
        payload["machine"] = machine
    return encode_hub_dcs(payload)


def encode_bar_state_dcs(payload: dict[str, Any]) -> bytes:
    return encode_hub_dcs({"herdr": "bar", **payload})


def decode_hub_snapshot(
    data: dict[str, Any],
) -> tuple[StatusSnapshot, bool, str | None]:
    snapshot = StatusSnapshot(
        entries=[_status_entry_from_dict(item) for item in (data.get("entries") or ())],
        session_panes={
            str(sname): [_status_entry_from_dict(p) for p in panes]
            for sname, panes in (data.get("session_panes") or {}).items()
        },
        session_tabs={
            str(sname): [_tab_info_from_dict(t) for t in tabs]
            for sname, tabs in (data.get("session_tabs") or {}).items()
        },
        machines=tuple(
            (str(pair[0]), str(pair[1]))
            for pair in (data.get("machines") or ())
            if len(pair) >= 2 and pair[0]
        ),
        error=str(data.get("error") or ""),
        current_session=str(data.get("current_session") or ""),
    )
    raw_view = data.get("view")
    view = normalize_hub_view(str(raw_view)) if raw_view is not None else None
    return snapshot, bool(data.get("shown", False)), view


def _history_lines() -> int:
    with suppress(ImportError, RuntimeError):
        opts = kitty_fdt().get_options()
        lines = int(opts.scrollback_lines)
        if lines >= 0:
            return lines
    return _DEFAULT_HISTORY_LINES


def make_attach_exec_prefix(hc_bin: str, address: str) -> list[str]:
    # Drops Kitty's trailing shell argv and replaces /bin/sh with `hc attach`.
    return [
        "/bin/sh",
        "-c",
        'exec "$1" attach --history "$2" "$3"',
        "herdr-hc-wrap",
        hc_bin,
        str(_history_lines()),
        address,
    ]


def make_pane_cmd(
    hc_bin: str, address: str, *, is_task: bool, remove_on_close: bool = True
) -> list[str]:
    # Peek floats pass remove_on_close=False so dismissing them keeps the task record.
    hist = str(_history_lines())
    if not is_task:
        return [hc_bin, "attach", "--history", hist, address]
    script = (
        '"$1" attach --history "$2" "$3" 2>/dev/null || "$1" read --lines "$2" "$3"; '
        'printf "\\n[%s — press Enter to close]" "$3"; '
        "IFS= read -r _"
    )
    if remove_on_close:
        script += '; "$1" rm "$3" 2>/dev/null || true'
    argv0 = "herdr-hc-task" if remove_on_close else "herdr-hc-peek"
    return ["/bin/sh", "-c", script, argv0, hc_bin, hist, address]


def pane_launch_args(key: SessionKey, hc_id: str, cwd: str | None) -> list[str]:
    args = [
        f"--var={USER_VAR_HC_SESSION}={key.display}",
        f"--var={USER_VAR_HC_ID}={hc_id}",
    ]
    # `hc attach` runs locally; only pass Kitty --cwd for local sessions.
    if not key.machine and cwd and os.path.isdir(cwd):
        args.append(f"--cwd={cwd}")
    return args


def _argv_program_title(argv: Sequence[Any] | None) -> str:
    if not argv:
        return ""
    parts = [str(x).strip() for x in argv if str(x).strip()]
    if not parts:
        return ""
    prog = os.path.basename(parts[0]).lstrip("-")
    if prog in SHELL_BIN_NAMES and len(parts) >= 3 and parts[1] in ("-c", "-lc"):
        cmd_line = " ".join(parts[2].split())
        if cmd_line:
            return cmd_line[:40]
    if prog in WRAPPER_BIN_NAMES:
        return ""
    return prog


def term_window_titles(
    term: dict[str, Any] | None,
    *,
    fallback_argv: Sequence[Any] = (),
    fallback: str = "",
) -> tuple[str, str]:
    info = term if isinstance(term, dict) else {}
    live_title = " ".join(str(info.get("title") or "").split())
    fg = info.get("foreground")
    fg_argv = fg.get("argv") if isinstance(fg, dict) else None
    root_argv = info.get("argv")

    fg_prog = _argv_program_title(fg_argv if isinstance(fg_argv, list) else None)
    root_prog = _argv_program_title(root_argv if isinstance(root_argv, list) else None)
    fb_prog = _argv_program_title(fallback_argv)
    fb_clean = " ".join(fallback.split())

    default_title = root_prog or fb_prog or fg_prog or fb_clean
    initial_title = live_title or fg_prog or default_title
    return default_title, initial_title
