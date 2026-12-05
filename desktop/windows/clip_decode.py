"""Decode a hub voice preview (AAC in MP4) to mono float samples with Media Foundation, ctypes only.

The decoded line is played through mix_route, the Sound mix preview's route, so a voice audition
reaches the output Bella speaks on (her physical headphones) and not whatever Windows calls the
default, which is the virtual cable while the background filter is live. Media Foundation is part
of Windows, so the signed tray runtime needs no extra native module.

Nothing here plays, records or writes outside a private temporary folder.
"""
import array
import ctypes as c
from ctypes import wintypes as w
from pathlib import Path
from tempfile import TemporaryDirectory

from .accessibility import Guid, method
from .tray import _bind

MAX_SECONDS = 20                    # a preview is one short line; never decode or play more than this
MF_VERSION = 0x00020070
FIRST_AUDIO_STREAM = 0xFFFFFFFD
ALL_STREAMS = 0xFFFFFFFE
END_OF_STREAM, TYPE_CHANGED = 0x2, 0x20
MAJOR_TYPE = Guid.parse("48eba18e-f8c9-4687-bf11-0a74c9f96a8f")
SUBTYPE = Guid.parse("f7e34c9a-42e8-4714-b74b-cb29d72c35e5")
CHANNELS = Guid.parse("37e48bf5-645e-4c5b-89de-ada9e29b696a")
RATE = Guid.parse("5faeeae7-0290-4c31-9e8a-c534f68d9dba")
AUDIO = Guid.parse("73647561-0000-0010-8000-00aa00389b71")
FLOAT = Guid.parse("00000003-0000-0010-8000-00aa00389b71")


class DecodeError(OSError):
    """Windows could not turn the preview into sound."""


def _release(pointer):
    if pointer:
        method(pointer, 2, w.ULONG)(pointer)


def _check(result, message):
    if result < 0:
        raise DecodeError(message)


def _format(reader):
    """(channels, rate) of the reader's current float output."""
    kind = c.c_void_p()
    _check(method(reader, 6, c.c_long, w.DWORD, c.POINTER(c.c_void_p))(reader, FIRST_AUDIO_STREAM, c.byref(kind)),
           "Windows could not read the voice preview's format.")
    try:
        get = method(kind, 7, c.c_long, c.POINTER(Guid), c.POINTER(c.c_uint32))   # IMFAttributes::GetUINT32
        channels, rate = c.c_uint32(), c.c_uint32()
        _check(get(kind, c.byref(CHANNELS), c.byref(channels)), "The voice preview has no channel count.")
        _check(get(kind, c.byref(RATE), c.byref(rate)), "The voice preview has no sample rate.")
    finally:
        _release(kind)
    if not 1 <= channels.value <= 8 or not 8000 <= rate.value <= 192000:
        raise DecodeError("The voice preview has an unusable format.")
    return channels.value, rate.value


def decode(clip, stop=None, *, suffix=".m4a", max_seconds=MAX_SECONDS):
    """(samples, rate): the clip as mono float32 (array 'f'), at most ``max_seconds``
    long — ``None`` decodes the whole clip, which a full thread reply uses so a
    spoken reply is never silently truncated at the voice-preview cap.

    Returns (None, 0) when `stop` is set first. Raises DecodeError when Windows cannot decode it."""
    plat = c.WinDLL("mfplat")
    startup = _bind(plat, "MFStartup", c.c_long, w.ULONG, w.DWORD)
    shutdown = _bind(plat, "MFShutdown", c.c_long)
    create_type = _bind(plat, "MFCreateMediaType", c.c_long, c.POINTER(c.c_void_p))
    create_reader = _bind(c.WinDLL("mfreadwrite"), "MFCreateSourceReaderFromURL", c.c_long,
                          w.LPCWSTR, c.c_void_p, c.POINTER(c.c_void_p))
    ole = c.WinDLL("ole32")
    initialize = _bind(ole, "CoInitializeEx", c.c_long, c.c_void_p, w.DWORD)
    uninitialize = _bind(ole, "CoUninitialize", None)
    com = initialize(None, 0) >= 0
    try:
        _check(startup(MF_VERSION, 0), "Windows Media Foundation is not available.")
        try:
            with TemporaryDirectory(prefix="hearwire-preview-") as folder:
                file = Path(folder) / f"voice{suffix}"
                file.write_bytes(clip)
                reader, wanted = c.c_void_p(), c.c_void_p()
                try:
                    if create_reader(str(file), None, c.byref(reader)) < 0 or not reader:
                        raise DecodeError("Windows could not open the voice preview.")
                    select = method(reader, 4, c.c_long, w.DWORD, w.BOOL)
                    select(reader, ALL_STREAMS, False)
                    _check(select(reader, FIRST_AUDIO_STREAM, True), "The voice preview has no sound.")
                    _check(create_type(c.byref(wanted)), "Windows could not prepare the voice preview.")
                    set_guid = method(wanted, 24, c.c_long, c.POINTER(Guid), c.POINTER(Guid))
                    _check(set_guid(wanted, c.byref(MAJOR_TYPE), c.byref(AUDIO)), "Windows could not prepare audio.")
                    _check(set_guid(wanted, c.byref(SUBTYPE), c.byref(FLOAT)), "Windows could not prepare audio.")
                    _check(method(reader, 7, c.c_long, w.DWORD, c.c_void_p, c.c_void_p)(
                        reader, FIRST_AUDIO_STREAM, None, wanted), "Windows could not decode the voice preview.")
                    return _read(reader, stop, max_seconds)
                finally:
                    _release(wanted)
                    _release(reader)
        finally:
            shutdown()
    finally:
        if com:
            uninitialize()


def _read(reader, stop, max_seconds):
    channels, rate = _format(reader)
    read = method(reader, 9, c.c_long, w.DWORD, w.DWORD, c.POINTER(w.DWORD), c.POINTER(w.DWORD),
                  c.POINTER(c.c_longlong), c.POINTER(c.c_void_p))
    mono = array.array("f")
    limit = None if max_seconds is None else max_seconds * rate
    while limit is None or len(mono) < limit:
        if stop is not None and stop.is_set():
            return None, 0
        index, flags, stamp, sample = w.DWORD(), w.DWORD(), c.c_longlong(), c.c_void_p()
        _check(read(reader, FIRST_AUDIO_STREAM, 0, c.byref(index), c.byref(flags), c.byref(stamp),
                    c.byref(sample)), "Windows could not decode the voice preview.")
        try:
            if flags.value & TYPE_CHANGED:
                if len(mono):
                    raise DecodeError("The voice preview changed format midway.")
                channels, rate = _format(reader)
                limit = None if max_seconds is None else max_seconds * rate
            if sample:
                buffer = c.c_void_p()
                _check(method(sample, 41, c.c_long, c.POINTER(c.c_void_p))(sample, c.byref(buffer)),
                       "Windows could not read the decoded preview.")
                try:
                    data, length = c.POINTER(c.c_ubyte)(), w.DWORD()
                    _check(method(buffer, 3, c.c_long, c.POINTER(c.POINTER(c.c_ubyte)), c.c_void_p,
                                  c.POINTER(w.DWORD))(buffer, c.byref(data), None, c.byref(length)),
                           "Windows could not read the decoded preview.")
                    try:
                        frames = array.array("f", c.string_at(data, length.value - length.value % (4 * channels)))
                    finally:
                        method(buffer, 4, c.c_long)(buffer)
                finally:
                    _release(buffer)
                if channels == 1:
                    mono.extend(frames)
                else:
                    scale = 1.0 / channels
                    mono.extend(sum(frames[k:k + channels]) * scale for k in range(0, len(frames), channels))
        finally:
            _release(sample)
        if flags.value & END_OF_STREAM:
            break
    if limit is not None:
        del mono[limit:]
    if not mono:
        raise DecodeError("The voice preview is empty.")
    return mono, rate
