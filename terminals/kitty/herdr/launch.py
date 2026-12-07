from __future__ import annotations

import importlib
import os
from contextlib import suppress
from typing import Any

from .common import (
    LABEL_KITTY_SESSION,
    USER_VAR_HC_HUB,
    USER_VAR_HC_ID,
    USER_VAR_HC_SESSION,
    SessionKey,
    make_attach_exec_prefix,
    parse_session_spec,
)
from .kitty_bridge import (
    ensure_herdr_hooks,
    pick_new_session_key,
    register_pending_window_tag,
    resolve_window_cwd,
    tm_session_key,
    window_screen_size,
    window_session_key,
)
from .rpc import HerdrClient, find_hc_binary


def _herdr_watcher_enabled(fdt: Any) -> bool:
    with suppress(RuntimeError):
        opts = fdt.get_options()
        return any(
            "launch_wrapper.py" in str(w) for w in (getattr(opts, "watcher", ()) or ())
        )
    return False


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

    fdt = importlib.import_module("kitty.fast_data_types")
    if not _herdr_watcher_enabled(fdt):
        return None
    boss = fdt.get_boss()
    if boss is None:
        return None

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

    client = HerdrClient()
    is_os_window = ctx.launch_type == "os-window"
    if ctx.user_vars.get(USER_VAR_HC_SESSION):
        key: SessionKey | None = parse_session_spec(
            str(ctx.user_vars[USER_VAR_HC_SESSION])
        )
    elif is_os_window:
        src_key = window_session_key(src_win) or tm_session_key(tm)
        machine = src_key.machine if src_key is not None else None
        key = pick_new_session_key(boss, client, machine)
    else:
        key = window_session_key(src_win) or tm_session_key(tm)

    if key is None:
        return None

    hc_bin = find_hc_binary()
    real_cwd = resolve_window_cwd(
        src_win,
        client,
        target_machine=key.machine,
        fallback_cwd=ctx.cwd,
    )

    run_argv = None if ctx.is_default_shell else (list(ctx.argv) or None)
    created = client.terminal_run(
        on=key.machine,
        argv=run_argv,
        cwd=real_cwd,
        labels={LABEL_KITTY_SESSION: key.name},
        size=window_screen_size(src_win),
        keep=run_argv is None,
        rm=True,
    )
    address = str(created["address"])
    ensure_herdr_hooks(boss)
    register_pending_window_tag(
        int(ctx.window_id or 0), key, address, set_os_title=is_os_window
    )

    return make_attach_exec_prefix(hc_bin, address)
