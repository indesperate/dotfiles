from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

from .common import (
    LABEL_KITTY_SESSION,
    SessionKey,
    SessionSnapshot,
    WindowSnap,
    addr_machine,
    kitty_fdt,
    make_pane_cmd,
    pane_launch_args,
    term_cwd,
    term_is_restorable,
    term_is_task,
    term_session_name,
    term_window_titles,
)
from .rpc import find_hc_binary

if TYPE_CHECKING:
    from .store import WorkspaceStore


def _build_kitty_session(
    k: SessionKey,
    snapshot: SessionSnapshot | None,
    terms_by_addr: dict[str, dict[str, Any]],
    *,
    hc_bin: str,
    opts: Any,
    pane_titles: dict[str, tuple[str, str]] | None = None,
) -> tuple[Any, int]:
    session = importlib.import_module("kitty.session").Session()

    used_addrs: set[str] = set()
    emitted_panes = 0
    active_tab_idx = 0
    saved_active_tab_idx = snapshot["active_tab_index"] if snapshot is not None else 0

    def _add_pane(hc_id: str, old_wid: int = 0) -> None:
        nonlocal emitted_panes
        info = terms_by_addr[hc_id]
        session.add_window(
            [
                "--type=window",
                *pane_launch_args(k, hc_id, term_cwd(info)),
                *make_pane_cmd(hc_bin, hc_id, is_task=term_is_task(info)),
            ]
        )
        if old_wid:
            session.tabs[-1].windows[-1].serialized_id = old_wid
        emitted_panes += 1
        if pane_titles is not None:
            pane_titles[hc_id] = term_window_titles(info, fallback=k.display)

    if snapshot is not None:
        for raw_idx, tab_spec in enumerate(snapshot["tabs"]):
            surviving: list[WindowSnap] = []
            for w in tab_spec["windows"]:
                hc_id = w["hc_id"]
                info = terms_by_addr.get(hc_id)
                if hc_id in used_addrs or info is None or not term_is_restorable(info):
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
            and term_is_restorable(info)
            and term_session_name(addr, terms_by_addr) == k.name
        ),
        key=lambda a: (
            int(term_is_task(terms_by_addr[a])),
            int(terms_by_addr[a].get("created_ms") or 0),
            a,
        ),
    )
    if session_orphans:
        session.add_tab(opts, "")
        session.set_layout("splits")
        session.set_enabled_layouts("splits,stack")
        for addr in session_orphans:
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
    pane_titles: dict[str, tuple[str, str]] | None = None,
) -> Any:
    hc_bin = find_hc_binary()
    kitty_opts = kitty_fdt().get_options()
    all_terms = store.client.terminals_by_addr(include_finished=True)
    snapshot = store.get_snapshot(key)

    session, pane_count = _build_kitty_session(
        key,
        snapshot,
        all_terms,
        hc_bin=hc_bin,
        opts=kitty_opts,
        pane_titles=pane_titles,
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
            pane_titles=pane_titles,
        )
    return session
