from __future__ import annotations

import base64
import importlib
import json
from typing import Any

from .common import LABEL_KITTY_SESSION, RECOVERABLE_ERRORS, parse_session_spec
from .kitty_bridge import (
    attach_hc_in_session,
    delete_session_in_kitty,
    focus_last_session,
    focus_window_in_kitty,
    launch_hc_window,
    open_or_focus_hub,
    open_session_in_new_kitty,
    register_hub_window,
    rename_session_in_kitty,
    resolve_window_cwd,
    tm_session_key,
    window_screen_size,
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
            created = store.client.terminal_run(
                on=key.machine,
                line=cmd_line,
                cwd=cwd,
                labels={LABEL_KITTY_SESSION: key.name},
                size=window_screen_size(src_win),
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


def _cmd_hub_action(boss: Any, argv: list[str]) -> None:
    if not argv:
        raise ValueError("Missing hub-action payload.")
    raw = argv[0]
    padded = raw + "=" * (-len(raw) % 4)
    payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode())
    action = payload.get("action")
    if action == "hub_ready":
        register_hub_window(
            boss, int(payload.get("window_id") or 0), int(payload.get("pid") or 0)
        )
    elif action == "back":
        focus_last_session(boss)
    elif action == "focus" and payload.get("window_id") is not None:
        focus_window_in_kitty(boss, int(payload["window_id"]))
    elif action == "open" and payload.get("session"):
        open_session_in_new_kitty(boss, parse_session_spec(str(payload["session"])))
    elif action == "attach" and payload.get("hc_id") and payload.get("session"):
        attach_hc_in_session(
            boss,
            parse_session_spec(str(payload["session"])),
            str(payload["hc_id"]),
            is_task=bool(payload.get("is_task")),
            cwd=str(payload.get("cwd") or "") or None,
            title=str(payload.get("title") or "") or None,
        )
    elif action == "rename" and payload.get("session") and payload.get("new_name"):
        rename_session_in_kitty(
            boss,
            parse_session_spec(str(payload["session"])),
            str(payload["new_name"]),
        )
    elif action == "rm" and payload.get("session"):
        delete_session_in_kitty(boss, parse_session_spec(str(payload["session"])))
    else:
        raise ValueError(f"Unsupported hub-action: {action!r}")


def main(_args: list[str]) -> str | None:
    return None


@result_handler(no_ui=True)
def handle_result(
    args: list[str], _answer: str | None, target_window_id: int, boss: Any
) -> None:
    cmd_args = args[1:] if len(args) > 1 else []
    cmd = cmd_args[0] if cmd_args else ""
    if cmd == "hub-action":
        _cmd_hub_action(boss, cmd_args[1:])
        return
    if cmd not in ("run", "hub", "hub-toggle"):
        boss.show_error(
            "launch_wrapper.py",
            "Expected command: hub, hub-toggle, run, or hub-action.",
        )
        return
    try:
        if cmd == "hub":
            open_or_focus_hub(boss, toggle=False)
        elif cmd == "hub-toggle":
            open_or_focus_hub(boss, toggle=True)
        else:
            _cmd_run(boss, target_window_id, cmd_args[1:])
    except RECOVERABLE_ERRORS as exc:
        boss.show_error(f"herdr-core ({cmd})", str(exc))
