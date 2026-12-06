"""Stable entry point for core/relay_broker.py.

Services, scheduled tasks, agent hooks and installers launch this path, so it stays at the
checkout root. Run as a script, it executes core/relay_broker.py as __main__ (sys.argv[0] keeps this
path). Imported, it loads core/relay_broker.py under the same module name."""
import importlib.util
import os
import sys

_CORE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "core")
if _CORE not in sys.path:
    sys.path.insert(0, _CORE)
_SOURCE = os.path.join(_CORE, "relay_broker.py")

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
