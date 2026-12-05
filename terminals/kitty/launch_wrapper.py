from __future__ import annotations

import importlib.util
import os
import sys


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


_register_herdr_package()

from herdr.kitten import handle_result, main
from herdr.launch import prefix_for_launch
from herdr.watcher import (
    on_close,
    on_focus_change,
    on_load,
    on_program_status_change,
    on_resize,
)

__all__ = [
    "handle_result",
    "main",
    "on_close",
    "on_focus_change",
    "on_load",
    "on_program_status_change",
    "on_resize",
    "prefix_for_launch",
]
