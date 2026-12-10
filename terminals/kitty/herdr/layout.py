from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

from .common import (
    LABEL_KITTY_SESSION,
    RECOVERABLE_ERRORS,
    SessionKey,
    SessionSnapshot,
    WindowSnap,
    addr_machine,
    kitty_fdt,
    listing_machine_states,
    listing_terms_by_addr,
    make_initial_snapshot,
    make_pane_cmd,
    pane_launch_args,
    session_restorable_terms,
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
            for addr, _ in session_restorable_terms(k, terms_by_addr)
            if addr not in used_addrs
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
    all_terms = store.client.terminals_by_addr()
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
        session, _ = _build_kitty_session(
            key,
            make_initial_snapshot(addr),
            all_terms,
            hc_bin=hc_bin,
            opts=kitty_opts,
            pane_titles=pane_titles,
        )
    return session


def pick_recent_detached_session(
    store: WorkspaceStore,
) -> tuple[SessionKey, SessionSnapshot | None, dict[str, dict[str, Any]]] | None:
    try:
        listing = store.client.terminal_list()
    except RECOVERABLE_ERRORS:
        return None

    machine_states = listing_machine_states(listing)
    terms_by_addr = listing_terms_by_addr(listing)

    candidates: dict[SessionKey, int] = {}
    for addr, term in terms_by_addr.items():
        machine = addr_machine(addr)
        if (
            machine is not None
            and machine_states.get(machine, "connected") != "connected"
        ):
            continue
        if not term_is_restorable(term):
            continue
        if not (sess_name := term_session_name(addr, terms_by_addr)):
            continue
        key = SessionKey(machine, sess_name)
        fallback_ms = candidates.get(key, 0)
        for ts_key in ("status_ms", "finished_ms", "created_ms"):
            raw_ts = term.get(ts_key)
            if isinstance(raw_ts, (int, float)):
                fallback_ms = max(fallback_ms, int(raw_ts))
        candidates[key] = fallback_ms

    if not candidates:
        return None

    snaps_by_machine: dict[str | None, dict[str, SessionSnapshot]] = {}
    for machine in {k.machine for k in candidates}:
        try:
            snaps_by_machine[machine] = store.get_all_snapshots(on=machine)
        except RECOVERABLE_ERRORS:
            snaps_by_machine[machine] = {}

    def _rank(key: SessionKey) -> tuple[int, int, str]:
        snap = snaps_by_machine.get(key.machine, {}).get(key.name)
        updated_ms = int(snap.get("updated_ms") or 0) if snap is not None else 0
        return (updated_ms, candidates[key], key.display)

    best = max(candidates, key=_rank)
    return (
        best,
        snaps_by_machine.get(best.machine, {}).get(best.name),
        terms_by_addr,
    )


def single_shell_pane_for_session(
    key: SessionKey,
    snapshot: SessionSnapshot | None,
    terms_by_addr: dict[str, dict[str, Any]],
) -> tuple[str, dict[str, Any]] | None:
    session_terms = session_restorable_terms(key, terms_by_addr)
    if len(session_terms) != 1:
        return None
    addr, term = session_terms[0]
    if term_is_task(term):
        return None
    if snapshot is not None:
        for tab in snapshot["tabs"]:
            if any(w["hc_id"] == addr for w in tab["windows"]) and tab["title"]:
                return None
    return addr, term
