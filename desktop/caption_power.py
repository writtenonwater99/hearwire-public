"""Suspend notifications for the speaker's caption publisher."""
import ctypes as c
import sys


def watch_caption_power(changed):
    if sys.platform == "win32":
        return _windows(changed)
    if sys.platform == "darwin":
        return _mac(changed)
    raise OSError("Caption power notifications unavailable")


def _bind(lib, name, result, *args):
    func = getattr(lib, name)
    func.restype, func.argtypes = result, args
    return func


def _windows(changed):
    from ctypes import wintypes as w

    power = c.WinDLL("powrprof")
    callback = c.WINFUNCTYPE(w.DWORD, c.c_void_p, w.DWORD, c.c_void_p)

    @callback
    def notify(_context, event, _setting):
        if event == 4:  # PBT_APMSUSPEND
            changed(True)
        elif event == 18:  # PBT_APMRESUMEAUTOMATIC
            changed(False)
        return 0

    class Subscription(c.Structure):
        _fields_ = [("callback", callback), ("context", c.c_void_p)]

    subscriber, handle = Subscription(notify, None), w.HANDLE()
    register = _bind(power, "PowerRegisterSuspendResumeNotification", w.DWORD,
                     w.DWORD, c.POINTER(Subscription), c.POINTER(w.HANDLE))
    unregister = _bind(power, "PowerUnregisterSuspendResumeNotification", w.DWORD, w.HANDLE)
    error = register(2, c.byref(subscriber), c.byref(handle))  # DEVICE_NOTIFY_CALLBACK
    if error:
        raise c.WinError(error)

    def close():
        unregister(handle)
        # Keep the native callback alive until unregistration completes.
        return subscriber

    return close


def _mac(changed):
    kit = c.CDLL("/System/Library/Frameworks/IOKit.framework/IOKit")
    dispatch = c.CDLL("/usr/lib/libSystem.B.dylib")
    ptr, uint = c.c_void_p, c.c_uint32
    callback = c.CFUNCTYPE(None, ptr, uint, uint, c.c_ssize_t)
    register = _bind(kit, "IORegisterForSystemPower", uint, ptr, c.POINTER(ptr), callback, c.POINTER(uint))
    deregister = _bind(kit, "IODeregisterForSystemPower", c.c_int, c.POINTER(uint))
    acknowledge = _bind(kit, "IOAllowPowerChange", c.c_int, uint, c.c_ssize_t)
    attach = _bind(kit, "IONotificationPortSetDispatchQueue", None, ptr, ptr)
    destroy = _bind(kit, "IONotificationPortDestroy", None, ptr)
    close_service = _bind(kit, "IOServiceClose", c.c_int, uint)
    create_queue = _bind(dispatch, "dispatch_queue_create", ptr, c.c_char_p, ptr)
    release_queue = _bind(dispatch, "dispatch_release", None, ptr)
    barrier = c.CFUNCTYPE(None, ptr)(lambda _context: None)
    drain_queue = _bind(dispatch, "dispatch_sync_f", None, ptr, ptr, type(barrier))
    port, notifier = ptr(), uint()

    @callback
    def notify(_context, _service, event, message):
        if event == 0xe0000300:  # kIOMessageSystemHasPoweredOn
            changed(False)
        elif event in (0xe0000270, 0xe0000280):  # CanSystemSleep, SystemWillSleep
            try:
                if event == 0xe0000280:
                    changed(True)
            finally:
                acknowledge(connection, message)

    queue = create_queue(b"Hearwire caption power", None)
    if not queue:
        raise OSError("Cannot create caption power queue")
    connection = register(None, c.byref(port), notify, c.byref(notifier))
    if not connection:
        release_queue(queue)
        raise OSError("Cannot register caption power notifications")
    attach(port, queue)

    def close():
        deregister(c.byref(notifier))
        attach(port, None)
        drain_queue(queue, None, barrier)
        destroy(port)
        close_service(connection)
        release_queue(queue)
        return notify

    return close
