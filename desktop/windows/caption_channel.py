"""Bounded, account-private Windows speech snapshots and a change event."""
import ctypes as c
from ctypes import wintypes as w
from dataclasses import dataclass, field
from hashlib import sha256
import os
import struct
from threading import Thread


_HEADER = struct.Struct("<IIQII")
_SIZE = 4096
_ZERO = bytes(_SIZE)
_READ_CONTROL = 0x20000
_SYNCHRONIZE = 0x100000
_WAIT_TIMEOUT = 258
_INFINITE = 0xffffffff
_OWNER_DACL = 5
# Generic all is mapped to the corresponding kernel-object access mask.
_SECTION_ALL_ACCESS = 0xf001f
_EVENT_ALL_ACCESS = 0x1f0003


@dataclass(frozen=True)
class Caption:
    pid: int
    utterance: int
    piece: int
    text: str = field(repr=False)


def payload(text):
    data = text[:_SIZE - _HEADER.size].encode("utf-8", "replace")[:_SIZE - _HEADER.size]
    return data.decode("utf-8", "ignore").encode("utf-8")


def snapshot(data):
    if len(data) < _HEADER.size:
        return None
    revision, pid, utterance, piece, size = _HEADER.unpack_from(data)
    if revision & 1 or not pid or not utterance or size > min(_SIZE, len(data)) - _HEADER.size:
        return None
    text = data[_HEADER.size:_HEADER.size + size].decode("utf-8", "ignore")
    return Caption(pid, utterance, piece, text)


class _Security(c.Structure):
    _fields_ = [("length", w.DWORD), ("descriptor", c.c_void_p), ("inherit", w.BOOL)]


class _Channel:
    def __init__(self, root, *, event_access=_EVENT_ALL_ACCESS):
        if os.name != "nt":
            raise OSError("Windows caption channel unavailable")
        from .tray import _bind

        k = c.WinDLL("kernel32", use_last_error=True)
        a = c.WinDLL("advapi32", use_last_error=True)
        h, d, b, p = w.HANDLE, w.DWORD, w.BOOL, c.c_void_p
        self.close_handle = _bind(k, "CloseHandle", b, h)
        self.free = _bind(k, "LocalFree", h, h)
        self.create_event = _bind(k, "CreateEventW", h, p, b, b, w.LPCWSTR)
        named_event = _bind(k, "CreateEventExW", h, p, w.LPCWSTR, d, d)
        self.signal = _bind(k, "SetEvent", b, h)
        self.create_map = _bind(k, "CreateFileMappingW", h, h, p, d, d, d, w.LPCWSTR)
        self.open_map = _bind(k, "OpenFileMappingW", h, d, b, w.LPCWSTR)
        self.view = _bind(k, "MapViewOfFile", p, h, d, d, d, c.c_size_t)
        self.unmap = _bind(k, "UnmapViewOfFile", b, p)
        self.open_process = _bind(k, "OpenProcess", h, d, b, d)
        self.wait = _bind(k, "WaitForMultipleObjects", d, d, c.POINTER(h), b, d)
        self.wait_one = _bind(k, "WaitForSingleObject", d, h, d)
        self.get_security = _bind(a, "GetKernelObjectSecurity", b, h, d, p, d, c.POINTER(d))
        self._to_sddl = _bind(a, "ConvertSecurityDescriptorToStringSecurityDescriptorW", b,
                             p, d, d, c.POINTER(w.LPWSTR), p)
        self._from_sddl = _bind(a, "ConvertStringSecurityDescriptorToSecurityDescriptorW", b,
                               w.LPCWSTR, d, c.POINTER(p), p)
        current = _bind(k, "GetCurrentProcess", h)
        token = h()
        if not _bind(a, "OpenProcessToken", b, h, d, c.POINTER(h))(current(), 8, c.byref(token)):
            raise c.WinError(c.get_last_error())
        try:
            info = _bind(a, "GetTokenInformation", b, h, d, p, d, c.POINTER(d))
            size = d()
            info(token, 1, None, 0, c.byref(size))
            buf = c.create_string_buffer(size.value)
            sid = w.LPWSTR()
            if not info(token, 1, buf, size, c.byref(size)) or not _bind(
                    a, "ConvertSidToStringSidW", b, p, c.POINTER(w.LPWSTR))(
                        c.cast(buf, c.POINTER(p))[0], c.byref(sid)):
                raise c.WinError(c.get_last_error())
            try:
                user = sid.value
            finally:
                self.free(c.cast(sid, h))
        finally:
            self.close_handle(token)
        key = sha256(os.fsencode(os.path.normcase(os.path.realpath(root))) + user.encode("ascii")).hexdigest()
        self.name = "Local\\HearwireCaption2-" + key
        self._policy = f"O:{user}D:P(A;;{{}};;;{user})"
        self.section_policy = self._expected(_SECTION_ALL_ACCESS)
        event_policy = self._expected(_EVENT_ALL_ACCESS)
        self.security = _Security(c.sizeof(_Security), self._descriptor("GA"), False)
        self.event = None
        try:
            self.event = named_event(c.byref(self.security), self.name + "-change", 0, event_access)
            if not self.event or not self._matches(self.event, event_policy):
                raise OSError("Cannot verify Windows caption event")
        except BaseException:
            self.close()
            raise

    def _descriptor(self, mask):
        descriptor = c.c_void_p()
        if not self._from_sddl(self._policy.format(mask), 1, c.byref(descriptor), None):
            raise c.WinError(c.get_last_error())
        return descriptor

    def _sddl(self, descriptor):
        sddl = w.LPWSTR()
        if not self._to_sddl(descriptor, 1, _OWNER_DACL, c.byref(sddl), None):
            return None
        try:
            return sddl.value
        finally:
            self.free(c.cast(sddl, w.HANDLE))

    def _expected(self, access):
        descriptor = self._descriptor(hex(access))
        try:
            policy = self._sddl(descriptor)
            if not policy:
                raise OSError("Cannot form Windows caption object policy")
            return policy
        finally:
            self.free(descriptor)

    def _matches(self, handle, policy):
        size = w.DWORD()
        self.get_security(handle, _OWNER_DACL, None, 0, c.byref(size))
        if not size.value:
            return False
        descriptor = c.create_string_buffer(size.value)
        return (self.get_security(handle, _OWNER_DACL, descriptor, size, c.byref(size))
                and self._sddl(descriptor) == policy)

    def live_process(self, pid):
        handle = self.open_process(_SYNCHRONIZE, False, pid)
        if handle and self.wait_one(handle, 0) != _WAIT_TIMEOUT:
            self.close_handle(handle)
            return None
        return handle

    def close(self):
        if self.event:
            self.close_handle(self.event)
            self.event = None
        if self.security.descriptor:
            self.free(self.security.descriptor)
            self.security.descriptor = None

    def read(self):
        handle = self.open_map(4 | _READ_CONTROL, False, self.name)
        if not handle:
            return None
        address = None
        try:
            if not self._matches(handle, self.section_policy):
                return None
            address = self.view(handle, 4, 0, 0, _SIZE)
            if address:
                for _ in range(3):
                    before = c.c_uint32.from_address(address).value
                    data = c.string_at(address, _SIZE)
                    if before == c.c_uint32.from_address(address).value == struct.unpack_from("<I", data)[0]:
                        frame = snapshot(data)
                        if frame:
                            return frame
        finally:
            if address:
                self.unmap(address)
            self.close_handle(handle)
        return None


class CaptionWriter:
    def __init__(self, root):
        self.channel = _Channel(root)
        self.rev = 0
        c.set_last_error(0)
        self.handle = self.channel.create_map(w.HANDLE(-1), c.byref(self.channel.security), 4, 0, _SIZE,
                                              self.channel.name)
        fresh = self.handle and c.get_last_error() != 183  # Never write to someone else's existing section.
        self.address = self.channel.view(self.handle, 2, 0, 0, _SIZE) if fresh else None
        if not self.address:
            self.close()
            raise OSError("Cannot map Windows captions")
        self.clear()

    def publish(self, utterance, piece, text):
        data = payload(text)
        header = _HEADER.pack(0, os.getpid(), utterance, piece, len(data))
        self._replace(header[4:] + data)

    def _replace(self, data):
        self.rev = (self.rev + 2) & 0xffffffff
        revision = c.c_uint32.from_address(self.address)
        revision.value = self.rev | 1
        c.memmove(self.address + 4, data + _ZERO[:_SIZE - 4 - len(data)], _SIZE - 4)
        revision.value = self.rev
        self.channel.signal(self.channel.event)

    def clear(self):
        if self.address:
            self._replace(b"")

    def close(self):
        if self.address:
            self.clear()
            self.channel.unmap(self.address)
            self.address = None
        if self.handle:
            self.channel.close_handle(self.handle)
            self.handle = None
        self.channel.close()


class CaptionReader:
    def __init__(self, root, changed):
        self.channel = _Channel(root, event_access=_SYNCHRONIZE | _READ_CONTROL)
        self.stop = self.channel.create_event(None, True, False, None)
        if not self.stop:
            self.channel.close()
            raise OSError("Cannot listen for Windows captions")
        self.rejected_pid = None
        self.thread = Thread(target=self._listen, args=(changed,), daemon=True)
        self.thread.start()

    def _listen(self, changed):
        ch = self.channel
        process = None
        try:
            while True:
                frame = ch.read()
                pid = frame.pid if frame else None
                del frame
                if pid != self.rejected_pid:
                    process = ch.live_process(pid) if pid else None
                    self.rejected_pid = None if process else pid
                changed()
                events = [self.stop, ch.event]
                if process:
                    events.append(process)
                result = ch.wait(len(events), (w.HANDLE * len(events))(*events), False, _INFINITE)
                if process:
                    # Stop watching a signalled handle. A retained mapping can still name this PID.
                    if result == 2 or ch.wait_one(process, 0) != _WAIT_TIMEOUT:
                        self.rejected_pid = pid
                    ch.close_handle(process)
                    process = None
                if result not in (1, 2):
                    break
        finally:
            if process:
                ch.close_handle(process)

    def read(self):
        frame = self.channel.read()
        if frame is not None and frame.pid != self.rejected_pid:
            process = self.channel.live_process(frame.pid)
            if process:
                self.channel.close_handle(process)
                return frame
        return None

    def close(self):
        self.channel.signal(self.stop)
        self.thread.join()
        self.channel.close_handle(self.stop)
        self.channel.close()
