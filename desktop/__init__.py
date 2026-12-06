"""Optional desktop applications for Hearwire."""
import os as _os
import sys as _sys

# The checkout's Python modules live in core/; the desktop apps import them by name.
_CORE = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), "core")
if _os.path.isdir(_CORE) and _CORE not in _sys.path:
    _sys.path.insert(0, _CORE)
