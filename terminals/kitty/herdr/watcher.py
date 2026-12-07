from __future__ import annotations

from typing import Any

from .engine import get_engine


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
