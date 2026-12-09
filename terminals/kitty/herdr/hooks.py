from __future__ import annotations

import importlib
import os
from typing import TYPE_CHECKING, Any, TypeVar

from .common import (
    LABEL_KITTY_SESSION,
    RECOVERABLE_ERRORS,
    USER_VAR_HC_HUB,
    USER_VAR_HC_ID,
    USER_VAR_HC_SESSION,
    WRAPPER_BIN_NAMES,
    SessionKey,
    decode_hub_action,
    log_kitty_error,
    make_attach_exec_prefix,
    parse_session_spec,
    term_window_titles,
)
from .engine import get_engine
from .rpc import find_hc_binary

if TYPE_CHECKING:
    from collections.abc import Callable

_F = TypeVar("_F", bound="Callable[..., Any]")
_SKIP_LAUNCH_BINS = WRAPPER_BIN_NAMES | {"kitty", "kitten"}


def _load_result_handler() -> Any:
    try:
        return importlib.import_module("kittens.tui.handler").result_handler
    except ImportError:

        def _fallback(**kwargs: Any) -> Callable[[_F], _F]:
            def _decorator(fn: _F) -> _F:
                for k, v in kwargs.items():
                    setattr(fn, k, v)
                return fn

            return _decorator

        return _fallback


result_handler = _load_result_handler()


def prefix_for_launch(ctx: Any) -> list[str] | None:
    if ctx.launch_type not in ("window", "tab", "os-window"):
        return None
    if ctx.user_vars.get(USER_VAR_HC_ID) or ctx.user_vars.get(USER_VAR_HC_HUB):
        return None
    if ctx.argv and os.path.basename(ctx.argv[0]) in _SKIP_LAUNCH_BINS:
        return None

    boss = importlib.import_module("kitty.fast_data_types").get_boss()
    if boss is None:
        return None
    engine = get_engine(boss)
    src_win, tm = engine.resolve_source(ctx.source_window_id)

    is_os_window = ctx.launch_type == "os-window"
    if not is_os_window and engine.is_hub_window(src_win):
        return ["/usr/bin/env", "true"]

    if (
        is_os_window
        and ctx.is_default_shell
        and not ctx.user_vars.get(USER_VAR_HC_SESSION)
    ):
        startup_prefix = engine.claim_startup_attach(int(ctx.window_id or 0))
        if startup_prefix is not None:
            return startup_prefix

    if raw_sess := ctx.user_vars.get(USER_VAR_HC_SESSION):
        key: SessionKey | None = parse_session_spec(str(raw_sess))
    else:
        src_key = engine.window_session_key(src_win) or engine.tm_session_key(tm)
        key = (
            engine.pick_new_session_key(
                src_key.machine if src_key is not None else None
            )
            if is_os_window
            else src_key
        )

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


def main(_args: list[str]) -> str | None:
    return None


@result_handler(no_ui=True)
def handle_result(
    args: list[str], _answer: str | None, target_window_id: int, boss: Any
) -> None:
    cmd_args = args[1:]
    cmd = cmd_args[0] if cmd_args else ""
    engine = get_engine(boss)

    if cmd == "hub-action":
        if len(cmd_args) < 2:
            raise ValueError("Missing hub-action payload.")
        engine.handle_hub_action(decode_hub_action(cmd_args[1]))
        return

    if cmd == "engine-tick":
        try:
            engine.engine_tick()
        except RECOVERABLE_ERRORS as exc:
            log_kitty_error(f"herdr engine-tick failed: {exc}")
        return

    try:
        if cmd == "hub":
            engine.toggle_hub(
                toggle=False,
                view=cmd_args[1] if len(cmd_args) > 1 else None,
                source_window_id=target_window_id,
            )
        elif cmd == "hub-toggle":
            engine.toggle_hub(
                toggle=True,
                view=cmd_args[1] if len(cmd_args) > 1 else None,
                source_window_id=target_window_id,
            )
        elif cmd == "run":
            engine.run_task(target_window_id, cmd_args[1:])
        else:
            boss.show_error(
                "launch_wrapper.py",
                "Expected command: hub, hub-toggle, run, engine-tick, or hub-action.",
            )
    except RECOVERABLE_ERRORS as exc:
        boss.show_error(f"herdr-core ({cmd})", str(exc))


def on_load(boss: Any, data: dict[str, Any]) -> None:
    get_engine(boss).on_load(data)


def on_resize(boss: Any, window: Any, data: dict[str, Any]) -> None:
    get_engine(boss).on_resize(window, data)


def on_tab_bar_dirty(boss: Any, window: Any, data: dict[str, Any]) -> None:
    get_engine(boss).on_tab_bar_dirty(window, data)


def on_focus_change(boss: Any, window: Any, data: dict[str, Any]) -> None:
    get_engine(boss).on_focus_change(window, data)


def on_cwd_change(boss: Any, window: Any, data: dict[str, Any]) -> None:
    get_engine(boss).on_cwd_change(window, data)


def on_program_status_change(boss: Any, window: Any, data: dict[str, Any]) -> None:
    get_engine(boss).on_program_status_change(window, data)


def on_close(boss: Any, window: Any, data: dict[str, Any]) -> None:
    get_engine(boss).on_close(window, data)


def on_quit(boss: Any, window: Any, data: dict[str, Any]) -> None:
    get_engine(boss).on_quit(window, data)
