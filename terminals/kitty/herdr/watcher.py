from __future__ import annotations

from typing import Any

from .common import OSC_UNSEEN_STATES, RECOVERABLE_ERRORS
from .kitty_bridge import (
    clear_reopen_seen,
    consume_reopen_seen,
    ensure_herdr_hooks,
    find_hub_tm,
    forget_os_window,
    forget_window_state,
    is_hub_window,
    is_os_window_detaching,
    log_kitty_error,
    mark_hc_terminal_seen,
    mark_os_window_detaching,
    note_last_session_os_window,
    notify_hub_focus,
    notify_hub_refresh,
    open_or_focus_hub,
    reconcile_empty_session,
    save_tm_session,
    schedule_autosave,
    tm_session_key,
    unregister_hub_window,
    update_window_unseen_state,
    window_hc_id,
    window_session_key,
)
from .store import WorkspaceStore


def _window_tm(boss: Any, window: Any) -> Any:
    if (tm := boss.os_window_map.get(window.os_window_id)) is not None:
        return tm
    # boss.on_os_window_closed pops os_window_map before calling tm.destroy().
    tab = window.tabref()
    return tab.tab_manager_ref() if tab is not None else None


def on_load(boss: Any, _data: dict[str, Any]) -> None:
    ensure_herdr_hooks(boss)


def on_resize(boss: Any, window: Any, _data: dict[str, Any]) -> None:
    # New tabs/splits/sessions all fire on_resize, which debounces layout saves.
    if window_hc_id(window):
        schedule_autosave(boss, boss.os_window_map.get(window.os_window_id))


def on_focus_change(boss: Any, window: Any, data: dict[str, Any]) -> None:
    focused = bool(data.get("focused"))
    if is_hub_window(window):
        notify_hub_focus(window, focused)
        return
    if not focused:
        return
    if (
        window_session_key(window) is not None
        or tm_session_key(_window_tm(boss, window)) is not None
    ):
        note_last_session_os_window(int(window.os_window_id))


def on_program_status_change(_boss: Any, window: Any, data: dict[str, Any]) -> None:
    hc_id = window_hc_id(window)
    if not hc_id:
        return
    wid = int(window.id)
    recs = data.get("program_status") or []
    has_unseen = any(str(r.get("state") or "") in OSC_UNSEEN_STATES for r in recs)
    prev_unseen = update_window_unseen_state(wid, has_unseen)

    if has_unseen:
        if consume_reopen_seen(hc_id):
            update_window_unseen_state(wid, False)
            if hasattr(window, "program_status_seen_by_user"):
                window.program_status_seen_by_user()
        return

    clear_reopen_seen(hc_id)
    if prev_unseen:
        mark_hc_terminal_seen(hc_id)


def on_close(boss: Any, window: Any, data: dict[str, Any]) -> None:
    wid = int(window.id)
    hc_id = window_hc_id(window)
    forget_window_state(wid, hc_id)
    unregister_hub_window(wid)

    tm = _window_tm(boss, window)
    if tm is None or is_os_window_detaching(tm):
        return

    key = window_session_key(window) or tm_session_key(tm)
    if key is None:
        return

    reason = data.get("reason")
    if reason in ("os_window", "quit"):
        # Save once before Kitty destroys this OS window's tabs/windows.
        mark_os_window_detaching(tm)
        forget_os_window(int(window.os_window_id))
        try:
            save_tm_session(tm, WorkspaceStore(), key_override=key)
        except RECOVERABLE_ERRORS as exc:
            log_kitty_error(f"herdr on_close save failed: {exc}")
        has_other_session = any(
            other is not tm
            and not is_os_window_detaching(other)
            and tm_session_key(other) is not None
            for other in boss.all_tab_managers
        )
        if reason == "os_window" and not has_other_session and find_hub_tm(boss):
            open_or_focus_hub(boss)
        else:
            notify_hub_refresh(boss)
    elif reason == "window" and hc_id:
        store = WorkspaceStore()
        # Explicit close_window / close_tab kills and removes the backend hc terminal.
        if data.get("cause") == "closed":
            try:
                store.client.terminal_kill(hc_id, remove=True)
            except RECOVERABLE_ERRORS as exc:
                log_kitty_error(f"herdr on_close kill failed for {hc_id}: {exc}")

        other_hc_windows = any(
            w is not window and window_hc_id(w)
            for t in getattr(tm, "tabs", ())
            for w in t
        )
        if other_hc_windows:
            schedule_autosave(boss, tm, key_hint=key)
        else:
            try:
                reconcile_empty_session(key, store, tm=tm)
            except RECOVERABLE_ERRORS as exc:
                log_kitty_error(
                    f"herdr on_close reconcile failed for {key.display}: {exc}"
                )
            notify_hub_refresh(boss)
