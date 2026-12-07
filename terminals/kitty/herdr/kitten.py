from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any, TypeVar

from .common import RECOVERABLE_ERRORS, decode_hub_action
from .engine import get_engine

if TYPE_CHECKING:
    from collections.abc import Callable

_F = TypeVar("_F", bound="Callable[..., Any]")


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


def main(_args: list[str]) -> str | None:
    return None


@result_handler(no_ui=True)
def handle_result(
    args: list[str], _answer: str | None, target_window_id: int, boss: Any
) -> None:
    cmd_args = args[1:] if len(args) > 1 else []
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
            try:
                importlib.import_module("kitty.utils").log_error(
                    f"herdr engine-tick failed: {exc}"
                )
            except ImportError:
                pass
        return

    if cmd not in ("boot", "hub", "hub-toggle", "run"):
        boss.show_error(
            "launch_wrapper.py",
            "Expected command: boot, hub, hub-toggle, run, engine-tick, or hub-action.",
        )
        return

    try:
        if cmd == "boot":
            mode = cmd_args[1] if len(cmd_args) > 1 else "session"
            engine.boot(mode)
        elif cmd == "hub":
            engine.toggle_hub(toggle=False)
        elif cmd == "hub-toggle":
            engine.toggle_hub(toggle=True)
        else:
            engine.run_task(target_window_id, cmd_args[1:])
    except RECOVERABLE_ERRORS as exc:
        boss.show_error(f"herdr-core ({cmd})", str(exc))
