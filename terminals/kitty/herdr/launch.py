from __future__ import annotations

import importlib
import os
from typing import Any

from .common import (
    LABEL_KITTY_SESSION,
    USER_VAR_HC_HUB,
    USER_VAR_HC_ID,
    USER_VAR_HC_SESSION,
    SessionKey,
    make_attach_exec_prefix,
    parse_session_spec,
    term_window_titles,
)
from .engine import get_engine
from .rpc import find_hc_binary


def prefix_for_launch(ctx: Any) -> list[str] | None:
    if ctx.launch_type not in ("window", "tab", "os-window"):
        return None
    if ctx.user_vars.get(USER_VAR_HC_ID) or ctx.user_vars.get(USER_VAR_HC_HUB):
        return None
    if ctx.argv and os.path.basename(ctx.argv[0]) in (
        "hc",
        "herdr-core",
        "kitty",
        "kitten",
    ):
        return None

    boss = importlib.import_module("kitty.fast_data_types").get_boss()
    if boss is None:
        return None
    engine = get_engine(boss)

    src_win = (
        boss.window_id_map.get(ctx.source_window_id)
        if ctx.source_window_id is not None
        else boss.active_window
    )
    tm = (
        boss.os_window_map.get(src_win.os_window_id)
        if src_win is not None
        else boss.active_tab_manager
    )

    is_os_window = ctx.launch_type == "os-window"
    if not is_os_window and (engine.is_hub_window(src_win) or engine.is_hub_tm(tm)):
        return ["/usr/bin/env", "true"]

    if raw_sess := ctx.user_vars.get(USER_VAR_HC_SESSION):
        key: SessionKey | None = parse_session_spec(str(raw_sess))
    elif is_os_window:
        src_key = engine.window_session_key(src_win) or engine.tm_session_key(tm)
        machine = src_key.machine if src_key is not None else None
        key = engine.pick_new_session_key(machine)
    else:
        key = engine.window_session_key(src_win) or engine.tm_session_key(tm)

    if key is None:
        return None

    hc_bin = find_hc_binary()
    real_cwd = engine.resolve_window_cwd(
        src_win,
        target_machine=key.machine,
        fallback_cwd=ctx.cwd,
    )

    run_argv = None if ctx.is_default_shell else (list(ctx.argv) or None)
    created = engine.client.terminal_run(
        on=key.machine,
        argv=run_argv,
        cwd=real_cwd,
        labels={LABEL_KITTY_SESSION: key.name},
        size=engine.window_screen_size(src_win),
        keep=run_argv is None,
        rm=True,
    )
    address = str(created["address"])
    default_title, initial_title = term_window_titles(
        created, fallback_argv=ctx.argv or (), fallback=key.display
    )
    engine.register_pending_tag(
        int(ctx.window_id or 0),
        key,
        address,
        is_os_window=is_os_window,
        default_title=default_title,
        initial_title=initial_title,
    )
    return make_attach_exec_prefix(hc_bin, address)
