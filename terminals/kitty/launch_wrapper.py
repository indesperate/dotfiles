from __future__ import annotations

import importlib
import importlib.util
import os
import sys
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable


def _herdr_enabled() -> bool:
    try:
        opts = importlib.import_module("kitty.fast_data_types").get_options()
    except (ImportError, RuntimeError, AttributeError):
        return False
    return any(
        "launch_wrapper.py" in str(w) for w in (getattr(opts, "watcher", ()) or ())
    )


def _register_herdr_package() -> None:
    if "herdr" in sys.modules:
        return
    # Use __code__.co_filename instead of __file__ because Kitty's kitten loader omits __file__.
    herdr_dir = os.path.join(
        os.path.dirname(os.path.abspath(_register_herdr_package.__code__.co_filename)),
        "herdr",
    )
    spec = importlib.util.spec_from_file_location(
        "herdr",
        os.path.join(herdr_dir, "__init__.py"),
        submodule_search_locations=[herdr_dir],
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load herdr package from {herdr_dir}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["herdr"] = module
    spec.loader.exec_module(module)


def _noop_prefix(_ctx: Any) -> list[str] | None:
    return None


prefix_for_launch: Callable[[Any], list[str] | None] = _noop_prefix

if __name__ in ("__kitty_watcher__", "kitten", "__run_kitten__") or _herdr_enabled():
    _register_herdr_package()
    from herdr.hooks import (
        handle_result,
        main,
        on_close,
        on_cwd_change,
        on_focus_change,
        on_load,
        on_program_status_change,
        on_quit,
        on_resize,
        on_set_user_var,
        on_tab_bar_dirty,
    )
    from herdr.hooks import prefix_for_launch as _herdr_prefix_for_launch

    prefix_for_launch = _herdr_prefix_for_launch

    __all__ = [
        "handle_result",
        "main",
        "on_close",
        "on_cwd_change",
        "on_focus_change",
        "on_load",
        "on_program_status_change",
        "on_quit",
        "on_resize",
        "on_set_user_var",
        "on_tab_bar_dirty",
        "prefix_for_launch",
    ]
else:
    __all__ = ["prefix_for_launch"]
