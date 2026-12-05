"""Read the Windows default playback endpoint with ctypes alone: its id, name and slider level.

The signed tray runtime has ctypes but not comtypes or pycaw (the speaker's venv has those). This
reads and never writes: no endpoint, default device or per-app (session) volume is changed.
"""
from contextlib import contextmanager
import ctypes as c
from ctypes import wintypes as w
from dataclasses import dataclass

from .accessibility import Guid, method
from .tray import _bind

CLSID_ENUMERATOR = Guid.parse("bcde0395-e52f-467c-8e3d-c4579291692e")
IID_ENUMERATOR = Guid.parse("a95664d2-9614-4f35-a746-de8db63617e6")
IID_ENDPOINT_VOLUME = Guid.parse("5cdf2c82-841e-4546-9722-0cf74078229a")
DEVICE_PROPERTIES = Guid.parse("a45c254e-df1c-4efd-8020-67d146a850e0")
FRIENDLY_NAME, DEVICE_DESC = 14, 2
CLSCTX_ALL = 0x17
VT_LPWSTR = 31


class PropertyKey(c.Structure):
    _fields_ = [("fmtid", Guid), ("pid", w.DWORD)]


class PropVariant(c.Structure):
    _fields_ = [("vt", w.WORD), ("reserved", w.WORD * 3), ("value", c.c_void_p), ("extra", c.c_void_p)]


@dataclass(frozen=True)
class Endpoint:
    id: str
    name: str
    level_db: float
    muted: bool

    @property
    def gain(self):
        """The slider as an amplitude factor, dB for dB, as bgfx.follow_slider gives Bella."""
        return 0.0 if self.muted else min(1.0, 10 ** (self.level_db / 20))


def _ole():
    return c.WinDLL("ole32")


@contextmanager
def apartment():
    """COM (multithreaded) for the calling thread, undone on exit; a no-op where COM won't start."""
    ole = _ole()
    started = _bind(ole, "CoInitializeEx", c.c_long, c.c_void_p, w.DWORD)(None, 0) >= 0
    try:
        yield
    finally:
        if started:
            _bind(ole, "CoUninitialize", None)()


def _release(pointer):
    if pointer:
        method(pointer, 2, w.ULONG)(pointer)


def _check(hr, what):
    if hr < 0:
        raise OSError(f"{what} failed (0x{hr & 0xFFFFFFFF:08X})")


def _name(device, ole):
    store = c.c_void_p()
    _check(method(device, 4, c.c_long, w.DWORD, c.POINTER(c.c_void_p))(device, 0, c.byref(store)),
           "OpenPropertyStore")
    clear = _bind(ole, "PropVariantClear", c.c_long, c.POINTER(PropVariant))
    get = method(store, 5, c.c_long, c.POINTER(PropertyKey), c.POINTER(PropVariant))
    try:
        for pid in (FRIENDLY_NAME, DEVICE_DESC):                  # as bgfx.Endpoints reads it
            value = PropVariant()
            if get(store, c.byref(PropertyKey(DEVICE_PROPERTIES, pid)), c.byref(value)) < 0:
                continue
            try:
                if value.vt == VT_LPWSTR and value.value:
                    name = c.wstring_at(value.value)
                    if name:
                        return name
            finally:
                clear(c.byref(value))
        return ""
    finally:
        _release(store)


def _volume(device):
    volume = c.c_void_p()
    _check(method(device, 3, c.c_long, c.POINTER(Guid), w.DWORD, c.c_void_p, c.POINTER(c.c_void_p))(
        device, c.byref(IID_ENDPOINT_VOLUME), CLSCTX_ALL, None, c.byref(volume)), "Activate")
    try:
        level, muted = c.c_float(), w.BOOL()
        _check(method(volume, 8, c.c_long, c.POINTER(c.c_float))(volume, c.byref(level)),
               "GetMasterVolumeLevel")
        _check(method(volume, 15, c.c_long, c.POINTER(w.BOOL))(volume, c.byref(muted)), "GetMute")
        return level.value, bool(muted.value)
    finally:
        _release(volume)


def _device_id(device, free):
    raw = c.c_void_p()
    try:
        if method(device, 5, c.c_long, c.POINTER(c.c_void_p))(device, c.byref(raw)) >= 0 and raw:
            return c.wstring_at(raw.value)
    finally:
        if raw:
            free(raw)
    return None


def wasapi_endpoint_ids(sd, indices):
    """Map this PortAudio enumeration's global WASAPI indices to IMMDevice IDs."""
    # Use the library sounddevice already selected (including ASIO builds).
    # PaWasapi_GetIMMDevice lends its pointer until PortAudio is reinitialized.
    lib = c.CDLL(sd._libname)
    get = _bind(lib, "PaWasapi_GetIMMDevice", c.c_int, c.c_int, c.POINTER(c.c_void_p))
    free = _bind(_ole(), "CoTaskMemFree", None, c.c_void_p)
    ids = {}
    with apartment():
        for index in indices:
            device = c.c_void_p()
            if get(index, c.byref(device)) == 0 and device:
                endpoint = _device_id(device, free)
                if endpoint:
                    ids[index] = endpoint
    return ids


def default_render(*, details=True):
    """The default multimedia playback endpoint, or None when Windows has none (all unplugged) or
    won't say. details=False skips the name and volume: about 1 ms, for polling the id."""
    ole = _ole()
    create = _bind(ole, "CoCreateInstance", c.c_long, c.POINTER(Guid), c.c_void_p, w.DWORD,
                   c.POINTER(Guid), c.POINTER(c.c_void_p))
    free = _bind(ole, "CoTaskMemFree", None, c.c_void_p)
    enum, device = c.c_void_p(), c.c_void_p()
    try:
        if create(c.byref(CLSID_ENUMERATOR), None, CLSCTX_ALL, c.byref(IID_ENUMERATOR), c.byref(enum)) < 0:
            return None
        get_default = method(enum, 4, c.c_long, c.c_int, c.c_int, c.POINTER(c.c_void_p))
        if get_default(enum, 0, 1, c.byref(device)) < 0 or not device:      # eRender, eMultimedia
            return None
        endpoint_id = _device_id(device, free)
        if not endpoint_id:
            return None
        if not details:
            return Endpoint(endpoint_id, "", 0.0, False)
        level, muted = _volume(device)
        return Endpoint(endpoint_id, _name(device, ole), level, muted)
    except OSError:
        return None
    finally:
        _release(device)
        _release(enum)
