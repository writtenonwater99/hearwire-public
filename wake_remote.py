"""Stable entry point for core/wake_remote.py.

Spokes on the legacy SSH wake relay run `.venv/bin/python wake_remote.py` in the hub checkout, and
older spokes still do after the hub updates, so it stays at the checkout root. Run as a script, it
executes core/wake_remote.py as __main__ (sys.argv[0] keeps this path). Imported, it loads
core/wake_remote.py under the same module name."""
import importlib.util
import os
import sys

_CORE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "core")
if _CORE not in sys.path:
    sys.path.insert(0, _CORE)
_SOURCE = os.path.join(_CORE, "wake_remote.py")

if __name__ == "__main__":
    __file__ = _SOURCE
    with open(_SOURCE, "rb") as _handle:
        _code = compile(_handle.read(), _SOURCE, "exec")
    del _handle
    exec(_code)
else:
    _spec = importlib.util.spec_from_file_location(__name__, _SOURCE)
    _module = importlib.util.module_from_spec(_spec)
    sys.modules[__name__] = _module
    _spec.loader.exec_module(_module)
