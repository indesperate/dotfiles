from __future__ import annotations

import importlib
import os
from typing import TYPE_CHECKING, Any

from .common import (
    LABEL_KITTY_SESSION,
    SESSION_WINDOW_CLASS,
    USER_VAR_HC_ID,
    USER_VAR_HC_SESSION,
    SessionKey,
    SessionSnapshot,
    WindowSnap,
    addr_machine,
    history_lines,
    make_task_viewer_cmd,
    qualify_address,
)
from .rpc import find_hc_binary

if TYPE_CHECKING:
    from collections.abc import Callable

    from .store import WorkspaceStore


def _term_is_restorable(info: dict[str, Any]) -> bool:
    return info.get("state") == "live" or not info.get("rm", True)


def _term_session_name(
    addr: str, terms_by_addr: dict[str, dict[str, Any]]
) -> str | None:
    cur = addr
    visited: set[str] = set()
    while cur and cur not in visited:
        visited.add(cur)
        info = terms_by_addr.get(cur)
        if info is None:
            break
        if name := str((info.get("labels") or {}).get(LABEL_KITTY_SESSION) or ""):
            return name
        raw_parent = info.get("parent")
        if not raw_parent:
            break
        cur = qualify_address(str(raw_parent), addr_machine(cur))
    return None


def _build_kitty_session(
    k: SessionKey,
    snapshot: SessionSnapshot | None,
    terms_by_addr: dict[str, dict[str, Any]],
    *,
    hc_bin: str,
    opts: Any,
    seen_hc_ids: set[str] | None = None,
    is_seen: Callable[[dict[str, Any]], bool] | None = None,
) -> tuple[Any, int]:
    session = importlib.import_module("kitty.session").Session()
    session.os_window_class = SESSION_WINDOW_CLASS

    used_addrs: set[str] = set()
    emitted_panes = 0
    active_tab_idx = 0
    saved_active_tab_idx = snapshot["active_tab_index"] if snapshot is not None else 0

    def _add_pane(hc_id: str, old_wid: int = 0) -> None:
        nonlocal emitted_panes
        info = terms_by_addr[hc_id]
        fg = info.get("foreground") or {}
        cwd = fg.get("cwd") or info.get("cwd")
        is_task = not info.get("rm", True)

        args = [
            "--type=window",
            f"--var={USER_VAR_HC_SESSION}={k.display}",
            f"--var={USER_VAR_HC_ID}={hc_id}",
        ]
        # `hc attach` runs locally; only pass Kitty --cwd for local sessions.
        if not k.machine and cwd and os.path.isdir(cwd):
            args.append(f"--cwd={cwd}")
        if is_task:
            args.extend(make_task_viewer_cmd(hc_bin, hc_id))
        else:
            args.extend([hc_bin, "attach", "--history", str(history_lines()), hc_id])
        session.add_window(args)
        if old_wid:
            session.tabs[-1].windows[-1].serialized_id = old_wid
        emitted_panes += 1
        if seen_hc_ids is not None and is_seen is not None and is_seen(info):
            seen_hc_ids.add(hc_id)

    if snapshot is not None:
        for raw_idx, tab_spec in enumerate(snapshot["tabs"]):
            surviving: list[WindowSnap] = []
            for w in tab_spec["windows"]:
                hc_id = w["hc_id"]
                info = terms_by_addr.get(hc_id)
                if hc_id in used_addrs or info is None or not _term_is_restorable(info):
                    continue
                used_addrs.add(hc_id)
                surviving.append(w)

            if not surviving:
                continue

            enabled_layouts = tab_spec["enabled_layouts"]
            if tab_spec["layout"] not in enabled_layouts:
                enabled_layouts = [*enabled_layouts, tab_spec["layout"]]

            has_layout_state = tab_spec["layout_state"] is not None and all(
                w["kitty_window_id"] for w in surviving
            )

            session.add_tab(opts, tab_spec["title"])
            session.set_layout(tab_spec["layout"])
            session.set_enabled_layouts(",".join(enabled_layouts))
            if has_layout_state:
                session.tabs[-1].layout_state = tab_spec["layout_state"]

            for w in surviving:
                old_wid = w["kitty_window_id"] if has_layout_state else 0
                _add_pane(w["hc_id"], old_wid)
                if w["hc_id"] == tab_spec["active_hc_id"]:
                    session.tabs[-1].active_window_idx = (
                        len(session.tabs[-1].windows) - 1
                    )
            if raw_idx == saved_active_tab_idx:
                active_tab_idx = len(session.tabs) - 1

    session_orphans = sorted(
        (
            addr
            for addr, info in terms_by_addr.items()
            if addr not in used_addrs
            and addr_machine(addr) == k.machine
            and _term_is_restorable(info)
            and _term_session_name(addr, terms_by_addr) == k.name
        ),
        key=lambda a: (
            0 if terms_by_addr[a].get("rm", True) else 1,
            int(terms_by_addr[a].get("created_ms") or 0),
            a,
        ),
    )
    if session_orphans:
        session.add_tab(opts, "")
        session.set_layout("splits")
        session.set_enabled_layouts("splits,stack")
        for addr in session_orphans:
            used_addrs.add(addr)
            _add_pane(addr)

    if session.tabs:
        session.focus_tab(str(active_tab_idx))
        session.focus_os_window = True
    session.num_of_windows_in_definition = emitted_panes
    return session, emitted_panes


def build_or_create_session(
    store: WorkspaceStore,
    key: SessionKey,
    *,
    seen_hc_ids: set[str] | None = None,
    is_seen: Callable[[dict[str, Any]], bool] | None = None,
    terms_by_addr: dict[str, dict[str, Any]] | None = None,
) -> Any:
    hc_bin = find_hc_binary()
    kitty_opts = importlib.import_module("kitty.fast_data_types").get_options()
    all_terms = (
        dict(terms_by_addr)
        if terms_by_addr is not None
        else store.client.terminals_by_addr(include_finished=True)
    )
    snapshot = store.get_snapshot(key)

    session, pane_count = _build_kitty_session(
        key,
        snapshot,
        all_terms,
        hc_bin=hc_bin,
        opts=kitty_opts,
        seen_hc_ids=seen_hc_ids,
        is_seen=is_seen,
    )
    if pane_count == 0:
        created = store.client.terminal_run(
            on=key.machine,
            labels={LABEL_KITTY_SESSION: key.name},
            keep=True,
            rm=True,
        )
        addr = str(created["address"])
        all_terms[addr] = created
        fresh_snapshot: SessionSnapshot = {
            "active_tab_index": 0,
            "tabs": [
                {
                    "title": "",
                    "layout": "splits",
                    "enabled_layouts": ["splits", "stack"],
                    "layout_state": None,
                    "active_hc_id": addr,
                    "windows": [{"hc_id": addr, "kitty_window_id": 0}],
                }
            ],
        }
        session, _ = _build_kitty_session(
            key,
            fresh_snapshot,
            all_terms,
            hc_bin=hc_bin,
            opts=kitty_opts,
            seen_hc_ids=seen_hc_ids,
            is_seen=is_seen,
        )
    return session
