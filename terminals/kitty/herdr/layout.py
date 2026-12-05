from __future__ import annotations

import importlib
import os
from typing import TYPE_CHECKING, Any

from .common import (
    LABEL_KITTY_SESSION,
    USER_VAR_HC_ID,
    USER_VAR_HC_SESSION,
    SessionKey,
    SessionSnapshot,
    WindowSnap,
    addr_machine,
    hc_term_jump_priority,
    history_lines,
    make_task_viewer_cmd,
    term_root_status_is_seen,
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
    seen_hc_ids: set[str] | None = None,
) -> tuple[Any, int]:
    session = importlib.import_module("kitty.session").Session()
    session.os_window_title = k.window_title

    used_addrs: set[str] = set()
    emitted_panes = 0
    # (priority, tab_idx): 6..2 = urgent/done/finished, 1 = saved active tab, 0 = default
    focus: tuple[int, int] = (0, 0)
    saved_active_tab_idx = snapshot["active_tab_index"] if snapshot is not None else 0

    def _add_pane(hc_id: str, old_wid: int = 0) -> int:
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
        if seen_hc_ids is not None and term_root_status_is_seen(info):
            seen_hc_ids.add(hc_id)
        return hc_term_jump_priority(info)

    if snapshot is not None:
        for raw_idx, tab_spec in enumerate(snapshot["tabs"]):
            surviving: list[WindowSnap] = []
            for w in tab_spec["windows"]:
                if w["hc_id"] in used_addrs or w["hc_id"] not in terms_by_addr:
                    continue
                used_addrs.add(w["hc_id"])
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

            pane_prio = 0
            for w in surviving:
                old_wid = w["kitty_window_id"] if has_layout_state else 0
                prio = max(
                    _add_pane(w["hc_id"], old_wid),
                    1 if w["hc_id"] == tab_spec["active_hc_id"] else 0,
                )
                if prio > pane_prio:
                    pane_prio = prio
                    session.tabs[-1].active_window_idx = (
                        len(session.tabs[-1].windows) - 1
                    )
            tab_prio = (
                pane_prio
                if pane_prio >= 2
                else (1 if raw_idx == saved_active_tab_idx else 0)
            )
            if tab_prio > focus[0]:
                focus = (tab_prio, len(session.tabs) - 1)

    session_orphans = [
        addr
        for addr, info in terms_by_addr.items()
        if addr not in used_addrs
        and (info.get("state") == "live" or not info.get("rm", True))
        and addr_machine(addr) == k.machine
        and (info.get("labels") or {}).get(LABEL_KITTY_SESSION) == k.name
    ]
    if session_orphans:
        session.add_tab(opts)
        session.set_layout("splits")
        session.set_enabled_layouts("splits,stack")
        pane_prio = 0
        for addr in session_orphans:
            if (prio := _add_pane(addr)) > pane_prio:
                pane_prio = prio
                session.tabs[-1].active_window_idx = len(session.tabs[-1].windows) - 1
        if pane_prio > focus[0]:
            focus = (pane_prio, len(session.tabs) - 1)

    if session.tabs:
        session.focus_tab(str(focus[1]))
        session.focus_os_window = True
    session.num_of_windows_in_definition = emitted_panes
    return session, emitted_panes


def build_or_create_session(
    store: WorkspaceStore,
    key: SessionKey,
    *,
    opts: Any = None,
    seen_hc_ids: set[str] | None = None,
) -> tuple[Any, int]:
    hc_bin = find_hc_binary()
    kitty_opts = (
        importlib.import_module("kitty.fast_data_types").get_options()
        if opts is None
        else opts
    )
    all_terms = store.client.terminals_by_addr(include_finished=True)
    snapshot = store.get_snapshot(key)

    session, pane_count = _build_kitty_session(
        key,
        snapshot,
        all_terms,
        hc_bin=hc_bin,
        opts=kitty_opts,
        seen_hc_ids=seen_hc_ids,
    )
    if pane_count == 0:
        created = store.client.terminal_run(
            on=key.machine,
            labels={LABEL_KITTY_SESSION: key.name},
            keep=True,
            rm=True,
        )
        all_terms[str(created["address"])] = created
        session, pane_count = _build_kitty_session(
            key,
            None,
            all_terms,
            hc_bin=hc_bin,
            opts=kitty_opts,
            seen_hc_ids=seen_hc_ids,
        )
    return session, pane_count
