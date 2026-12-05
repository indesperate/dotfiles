from __future__ import annotations

import importlib
from typing import Any

from .common import LABEL_KITTY_SESSION
from .kitty_bridge import (
    RECOVERABLE_ERRORS,
    launch_hc_window,
    resolve_window_cwd,
    tm_session_key,
)
from .store import WorkspaceStore

result_handler = importlib.import_module("kittens.tui.handler").result_handler


def _cmd_run(boss: Any, target_window_id: int, argv: list[str]) -> None:
    location = "tab"
    cmd_parts: list[str] = []

    i = 0
    while i < len(argv):
        tok = argv[i]
        if not cmd_parts and tok == "--location" and i + 1 < len(argv):
            location = argv[i + 1]
            i += 2
            continue
        cmd_parts.append(tok)
        i += 1

    src_win = boss.window_id_map.get(target_window_id) or boss.active_window
    tm = (
        boss.os_window_map.get(src_win.os_window_id)
        if src_win is not None
        else boss.active_tab_manager
    )
    key = tm_session_key(tm)
    if key is None:
        boss.show_error(
            "herdr-core run",
            "Current Kitty OS window is not attached to a herdr-core session.",
        )
        return

    store = WorkspaceStore()
    cwd = resolve_window_cwd(src_win, store.client, target_machine=key.machine)

    def _run_line(raw_line: str) -> None:
        cmd_line = (raw_line or "").strip()
        if not cmd_line:
            return
        try:
            size: tuple[int, int] | None = None
            if src_win is not None and getattr(src_win, "screen", None) is not None:
                size = (
                    max(20, int(src_win.screen.columns)),
                    max(5, int(src_win.screen.lines)),
                )
            created = store.client.terminal_run(
                on=key.machine,
                line=cmd_line,
                cwd=cwd,
                labels={LABEL_KITTY_SESSION: key.name},
                size=size,
            )
            launch_hc_window(
                boss,
                key,
                str(created["address"]),
                cwd=cwd,
                location=location,
                src_win=src_win,
                title=cmd_line[:40],
            )
        except RECOVERABLE_ERRORS as exc:
            boss.show_error("herdr-core (run)", str(exc))

    if cmd_parts:
        _run_line(" ".join(cmd_parts))
        return

    where = f" on {key.machine}" if key.machine else ""
    boss.get_line(
        f"Run command{where}:",
        _run_line,
        window=src_win,
        prompt=f"{key.machine}$ " if key.machine else "$ ",
        window_title=f"Run herdr-core command ({key.machine or 'local'})",
    )


def main(_args: list[str]) -> str | None:
    return None


@result_handler(no_ui=True)
def handle_result(
    args: list[str], _answer: str | None, target_window_id: int, boss: Any
) -> None:
    cmd_args = args[1:] if len(args) > 1 else []
    if not cmd_args or cmd_args[0] != "run":
        boss.show_error("launch_wrapper.py", "Expected command: run.")
        return
    try:
        _cmd_run(boss, target_window_id, cmd_args[1:])
    except RECOVERABLE_ERRORS as exc:
        boss.show_error("herdr-core (run)", str(exc))
