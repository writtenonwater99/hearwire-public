"""bgfx.py -- "underwater" background while Bella speaks (Windows only, experimental).

Ducking can only change another app's volume. To *filter* other apps they have to play through us:

    every app --> CABLE Input (VB-Audio Virtual Cable, made the Windows default by this process)
              --> CABLE Output (recorded here) --> low-pass that closes while `speaking` exists
              --> your real device (config bgfx_out, e.g. "USB Headphones")
    Bella     --> speaker.py with config output_device = the same real device (never filtered)

    python bgfx.py run      supervisor (the logon task runs this); spawns `worker`, owns the default device
    python bgfx.py off      stop it and give Windows its real default output back
    python bgfx.py status

Safety, because a dead filter with the cable as default would mean silence:
- the supervisor makes the cable the default only after the worker reports its streams running,
  and puts the real device back the moment the worker exits or its heartbeat goes stale;
- in follow mode the worker moves to the selected real output; a pinned worker pauses
  until its device is the default again;
- if the real device disappears (headphones off), the cable never stays default.

Config (config.local.json): bgfx (true to run), bgfx_out, bgfx_cutoff_hz (closed), bgfx_q,
bgfx_gain_db (extra level while closed), bgfx_attack_ms, bgfx_release_ms, bgfx_latency_ms.
Once the listener saves a sound mix (sound_mix.py, Settings > Sound mix), its muffle and background
level replace bgfx_cutoff_hz and bgfx_gain_db, and the worker follows changes without a restart.
"""
if __name__ == "__main__":  # run by path from core/: hook/ and desktop/ live at the checkout root
    import sys as _sys
    from os.path import abspath as _abspath, dirname as _dirname
    if _dirname(_dirname(_abspath(__file__))) not in _sys.path:
        _sys.path.insert(1, _dirname(_dirname(_abspath(__file__))))
import json, os, subprocess, sys, threading, time

import audio_route
import sound_mix
from audio_route import is_virtual
from hook.auxiliary_log import append_log

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # the checkout root (this file is in core/)
SPEAKING = os.path.join(HERE, "speaking")          # held by speaker.py while audio is out
LOG = os.path.join(HERE, "hearwire-bgfx.log")
LOG_LOCK = threading.Lock()
HEART = os.path.join(HERE, "bgfx-heartbeat")
READY = os.path.join(HERE, "bgfx-ready")
STOP = os.path.join(HERE, "bgfx-stop")
CABLE_RENDER = "cable input"                        # the endpoint apps play into
CABLE_CAPTURE = "cable output"                      # the same audio, as a recording device


def fallback_id(ep):
    """A real output to use when bgfx_out is missing (prefer non-virtual, non-streaming)."""
    names = [(i, n) for i, n in ep.names.items() if not is_virtual(n)]
    return next((i for i, n in names if "steam streaming" not in n.lower()), names[0][0] if names else None)
SR = 48000
BLOCK = 480                                         # 10 ms
OPEN_HZ = 20000.0

DEFAULTS = dict(bgfx=False, bgfx_out="", bgfx_cutoff_hz=600.0, bgfx_q=0.8,
                bgfx_gain_db=-2.0, bgfx_attack_ms=180, bgfx_release_ms=900, bgfx_latency_ms=30,
                bgfx_diffuse=0.0,     # 0..1: how much of the muffled background is reverb ("far away")
                bgfx_room=0.78)       # reverb feedback 0..0.9: longer tail = bigger room


def cfg():
    c = dict(DEFAULTS)
    for name in ("config.json", "config.local.json"):
        try:
            with open(os.path.join(HERE, name), encoding="utf-8") as f:
                c.update(json.load(f))
        except Exception:
            pass
    return c


def log(msg):
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + msg
    if os.environ.get("HEARWIRE_BGFX_WORKER_LOG"):
        print(line, file=sys.stderr, flush=True)
        return
    with LOG_LOCK:
        append_log(LOG, line)


def log_worker_errors(stream):
    with stream:
        while data := stream.readline(4096):
            with LOG_LOCK:
                append_log(LOG, data.decode("utf-8", errors="replace").rstrip())


def _touch(path):
    with open(path, "w") as f:
        f.write(str(time.time()))


def _age(path):
    try:
        return time.time() - os.path.getmtime(path)
    except OSError:
        return 1e9


def _rm(path):
    try:
        os.remove(path)
    except OSError:
        pass


# ------------------------------------------------------------------ Windows endpoints

class Endpoints:
    """Render endpoints by id and name. The default id is asked of the enumerator (about 1 ms);
    names (slow: property store) are cached and re-read only when an unknown id shows up."""

    def __init__(self):
        import comtypes
        comtypes.CoInitialize()
        self.names = {}
        self.refresh()

    def refresh(self):
        """Read the friendly name of each active render endpoint, and nothing else.
        pycaw's GetAllDevices() loads every property of every endpoint, which took 0.46 to 0.74 s
        with six endpoints on a test PC. The supervisor does this every two seconds and the speaker
        before the first sound of each burst."""
        try:
            names = self._friendly_names()
        except Exception:
            names = self._friendly_names_pycaw()
        self.names = names

    def _friendly_names(self):
        from ctypes import byref
        from pycaw.api.mmdeviceapi.depend.structures import PROPERTYKEY
        from comtypes import GUID
        device = GUID("{a45c254e-df1c-4efd-8020-67d146a850e0}")
        names = {}
        found = self._enum().EnumAudioEndpoints(0, 1)        # eRender, DEVICE_STATE_ACTIVE
        for index in range(found.GetCount()):
            endpoint = found.Item(index)
            store = endpoint.OpenPropertyStore(0)            # STGM_READ
            name = ""
            for pid in (14, 2):                              # FriendlyName, then DeviceDesc, as pycaw does
                key = PROPERTYKEY()
                key.fmtid, key.pid = device, pid
                value = store.GetValue(byref(key))
                try:
                    name = value.GetValue()
                finally:
                    value.clear()
                if isinstance(name, str) and name:
                    break
            names[endpoint.GetId()] = name if isinstance(name, str) else ""
        return names

    @staticmethod
    def _friendly_names_pycaw():
        from pycaw.pycaw import AudioUtilities
        from pycaw.constants import EDataFlow, DEVICE_STATE
        names = {}
        for d in AudioUtilities.GetAllDevices(EDataFlow.eRender.value, DEVICE_STATE.ACTIVE.value):
            try:
                names[d.id] = d.FriendlyName or ""
            except Exception:
                pass
        return names

    def default_id(self):
        import comtypes
        from pycaw.constants import CLSID_MMDeviceEnumerator
        from pycaw.pycaw import IMMDeviceEnumerator
        enum = comtypes.CoCreateInstance(CLSID_MMDeviceEnumerator, IMMDeviceEnumerator,
                                         comtypes.CLSCTX_INPROC_SERVER)
        try:
            i = enum.GetDefaultAudioEndpoint(0, 1).GetId()      # eRender, eMultimedia
        except Exception:
            return None
        if i not in self.names:
            self.refresh()
        return i

    def find(self, substr):
        s = substr.lower()
        for i, n in self.names.items():
            if s in n.lower():
                return i
        return None

    def name(self, i):
        return self.names.get(i, "?")

    def set_default(self, i):
        from pycaw.pycaw import AudioUtilities
        from pycaw.constants import ERole
        AudioUtilities.SetDefaultDevice(i, [ERole.eConsole, ERole.eMultimedia, ERole.eCommunications])

    def _enum(self):
        import comtypes
        from pycaw.constants import CLSID_MMDeviceEnumerator
        from pycaw.pycaw import IMMDeviceEnumerator
        return comtypes.CoCreateInstance(CLSID_MMDeviceEnumerator, IMMDeviceEnumerator,
                                         comtypes.CLSCTX_INPROC_SERVER)

    def volume(self, i):
        """The endpoint's own volume: what the Windows slider moves when it is the default."""
        import comtypes
        from pycaw.pycaw import IAudioEndpointVolume
        return self._enum().GetDevice(i).Activate(
            IAudioEndpointVolume._iid_, comtypes.CLSCTX_ALL, None).QueryInterface(IAudioEndpointVolume)

    def sessions(self, i, pid):
        """Per-app volume controls of process `pid` on endpoint `i`."""
        import comtypes
        from pycaw.pycaw import IAudioSessionManager2, IAudioSessionControl2, ISimpleAudioVolume
        mgr = self._enum().GetDevice(i).Activate(
            IAudioSessionManager2._iid_, comtypes.CLSCTX_ALL, None).QueryInterface(IAudioSessionManager2)
        e, out = mgr.GetSessionEnumerator(), []
        for k in range(e.GetCount()):
            c = e.GetSession(k).QueryInterface(IAudioSessionControl2)
            if c.GetProcessId() == pid:
                out.append(c.QueryInterface(ISimpleAudioVolume))
        return out


# ------------------------------------------------------------------ volume
# With the cable as the default, the Windows slider (and the volume keys) move the CABLE's volume,
# which already scales every app on the way in. The real device's own volume is hidden from the user,
# so it is parked at 100 % while the effect is live and the slider position travels with the switch.
# Bella plays straight to the real device: her per-app volume follows the cable's slider instead.

def hand_volume(ep, src, dst, why):
    """Copy the slider position (level and mute) from endpoint src to dst."""
    try:
        s, d = ep.volume(src), ep.volume(dst)
        lvl, mute = s.GetMasterVolumeLevelScalar(), s.GetMute()
        d.SetMasterVolumeLevelScalar(lvl, None)
        d.SetMute(mute, None)
        log(f"volume {lvl:.2f}{' muted' if mute else ''}: {ep.name(src)!r} -> {ep.name(dst)!r} ({why})")
    except Exception as e:
        log(f"volume handover failed {e!r}")


def speaker_pid():
    try:
        with open(os.path.join(HERE, "speaker.pid")) as f:
            return int(f.read().split()[0])
    except Exception:
        return None


def set_bella(ep, real, gain, *, pid=None):
    """Bella's per-app volume on the real device. Returns True if anything was set."""
    pid = speaker_pid() if pid is None else pid
    if not pid or not real:
        return False
    changed = False
    for sv in ep.sessions(real, pid):
        if abs(sv.GetMasterVolume() - gain) > 0.005:
            sv.SetMasterVolume(gain, None)
            changed = True
    return changed


def follow_slider(ep, cable, real, *, pid=None):
    """While live: Bella's level = the cable slider's level (dB for dB), muted with it."""
    v = ep.volume(cable)
    gain = 0.0 if v.GetMute() else min(1.0, 10 ** (v.GetMasterVolumeLevel() / 20))
    if pid is None:
        return set_bella(ep, real, gain)
    return set_bella(ep, real, gain, pid=pid)


def sync_bella_on_open(output, ep=None):
    """Apply the live cable slider after WASAPI creates Bella's session, before audio writes."""
    if not os.path.exists(READY) or _age(HEART) > 3:
        return ep
    try:
        if ep is None:
            ep = Endpoints()
        else:
            ep.refresh()
        cable = ep.find(CABLE_RENDER)
        if cable and ep.default_id() == cable:
            for endpoint, name in ep.names.items():
                if name.casefold() == output.casefold() and endpoint != cable:
                    follow_slider(ep, cable, endpoint, pid=os.getpid())
    except Exception as exc:
        log(f"Bella startup session gain failed {exc!r}")
    return ep


# ------------------------------------------------------------------ worker (the audio path)

def _lowpass(fc, q):
    import numpy as np
    b0, b1, b2, a1, a2 = sound_mix.lowpass(fc, q, SR)
    return np.array([b0, b1, b2]), np.array([1.0, a1, a2])


class Diffuser:
    """Small Schroeder reverb (4 combs + 2 allpasses per channel) for the "far away" smear.
    Every delay is longer than a block, so each block is computed from history alone: no
    per-sample loop in Python. Input and output are (frames, 2) float64."""

    COMBS = (1557, 1617, 1491, 1422)
    ALLPASSES = (556, 641)
    SPREAD = 23                                     # right channel delays: a little longer, for width

    def __init__(self, feedback=0.78, ap_gain=0.5):
        import numpy as np
        self.np, self.fb, self.g = np, feedback, ap_gain
        self.comb = [[np.zeros(d + s * self.SPREAD) for d in self.COMBS] for s in (0, 1)]
        self.ap_x = [[np.zeros(d + s * self.SPREAD) for d in self.ALLPASSES] for s in (0, 1)]
        self.ap_y = [[np.zeros(d + s * self.SPREAD) for d in self.ALLPASSES] for s in (0, 1)]

    def process(self, x):
        np, n = self.np, len(x)
        out = np.empty_like(x)
        for ch in (0, 1):
            acc = np.zeros(n)
            for k, buf in enumerate(self.comb[ch]):            # y[n] = x[n] + fb * y[n-D]
                y = x[:, ch] + self.fb * buf[:n]
                self.comb[ch][k] = np.concatenate((buf[n:], y))
                acc += y
            s = acc / len(self.COMBS)
            for k in range(len(self.ALLPASSES)):              # y[n] = -g x[n] + x[n-D] + g y[n-D]
                bx, by = self.ap_x[ch][k], self.ap_y[ch][k]
                y = -self.g * s + bx[:n] + self.g * by[:n]
                self.ap_x[ch][k] = np.concatenate((bx[n:], s))
                self.ap_y[ch][k] = np.concatenate((by[n:], y))
                s = y
            out[:, ch] = s
        return out


class BackgroundFilter:
    """The per-block DSP: low-pass + level that close while Bella speaks, then the Windows slider.
    The closed corner and level are goals the filter glides to (150 ms), so moving a Settings
    slider mid-sentence sounds like a smooth fade, never a step. Input/output: (frames, 2)."""

    GLIDE_MS = 150

    def __init__(self, c, closed_hz, closed_gain, vol=1.0):
        import numpy as np
        from scipy.signal import lfilter
        self.np, self.lfilter = np, lfilter
        self.q = float(c["bgfx_q"])
        self.att = 1 - np.exp(-BLOCK / (SR * max(1, c["bgfx_attack_ms"]) / 1000))   # per-block glide
        self.rel = 1 - np.exp(-BLOCK / (SR * max(1, c["bgfx_release_ms"]) / 1000))
        self.glide = 1 - np.exp(-BLOCK / (SR * self.GLIDE_MS / 1000))
        self.diffuse = max(0.0, min(1.0, float(c["bgfx_diffuse"])))
        self.diff = Diffuser(feedback=max(0.0, min(0.9, float(c["bgfx_room"]))))
        self.zi = [np.zeros((2, 2), dtype=np.float64), np.zeros((2, 2), dtype=np.float64)]  # 2 biquads x 2 ch
        self.amt = 0.0
        self.hz = self.hz_goal = float(closed_hz)
        self.gain = self.gain_goal = float(closed_gain)
        self.gcur = vol

    def target(self, closed_hz, closed_gain):
        self.hz_goal = min(OPEN_HZ, max(20.0, float(closed_hz)))
        self.gain_goal = max(0.0, min(1.0, float(closed_gain)))

    def process(self, x, speaking, vol):
        np, frames = self.np, len(x)
        goal = 1.0 if speaking else 0.0
        self.amt += (goal - self.amt) * (self.att if goal > self.amt else self.rel)
        self.hz = float(np.exp(np.log(self.hz) + (np.log(self.hz_goal) - np.log(self.hz)) * self.glide))
        floor = 1e-4                                  # glide in dB: even fades, also toward silence
        g, goal_g = max(self.gain, floor), max(self.gain_goal, floor)
        self.gain = float(np.exp(np.log(g) + (np.log(goal_g) - np.log(g)) * self.glide))
        if self.gain_goal == 0.0 and self.gain <= 2 * floor:
            self.gain = 0.0
        a = self.amt
        fc = float(np.exp(np.log(OPEN_HZ) + a * (np.log(self.hz) - np.log(OPEN_HZ))))
        b, a2 = _lowpass(fc, self.q)
        y = x
        for s in range(2):
            y, self.zi[s] = self.lfilter(b, a2, y, axis=0, zi=self.zi[s])
        wet = self.diff.process(y)                    # always run, so the tail is ready when it fades in
        y = y * (1.0 - a * self.diffuse * 0.5) + wet * (a * self.diffuse)
        y *= 1.0 + a * (self.gain - 1.0)
        g0, g1 = self.gcur, vol                       # the Windows slider, ramped over the block
        y = y * (np.linspace(g0, g1, frames)[:, None] if g0 != g1 else g1)
        self.gcur = g1
        return y


def _parent_watch(pid):
    """Return a no-arg callable: False once supervisor `pid` has exited.

    Windows never re-parents orphans, so os.getppid() keeps naming a dead supervisor;
    hold a SYNCHRONIZE handle opened while it is alive instead (also immune to PID reuse)."""
    if not pid:
        return lambda: True
    if os.name == "nt":
        try:
            import ctypes as c
            from ctypes import wintypes as w

            k32 = c.WinDLL("kernel32")
            k32.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
            k32.OpenProcess.restype = w.HANDLE
            k32.WaitForSingleObject.argtypes = [w.HANDLE, w.DWORD]
            k32.WaitForSingleObject.restype = w.DWORD
            handle = k32.OpenProcess(0x00100000, False, int(pid))   # SYNCHRONIZE
            if not handle:
                return lambda: False
            return lambda: k32.WaitForSingleObject(handle, 0) == 0x102  # WAIT_TIMEOUT: still running
        except Exception:
            return lambda: True
    return lambda: os.getppid() == int(pid)


def worker(output, supervisor_pid=None):
    import numpy as np
    import sounddevice as sd

    supervisor_alive = _parent_watch(supervisor_pid)

    c = cfg()
    mixes = sound_mix.Watcher(HERE, c)
    mix = mixes.current()
    closed_hz, closed_gain = sound_mix.filter_targets(mix, c)
    target = int(SR * float(c["bgfx_latency_ms"]) / 1000)

    def dev(substr, out):
        ha = [i for i, h in enumerate(sd.query_hostapis()) if "WASAPI" in h["name"]][0]
        for i, d in enumerate(sd.query_devices()):
            ch = d["max_output_channels"] if out else d["max_input_channels"]
            match = (substr.casefold() == d["name"].casefold() if out else
                     substr.lower() in d["name"].lower())
            if d["hostapi"] == ha and ch >= 2 and match:
                return i
        raise RuntimeError(f"no WASAPI {'output' if out else 'input'} device matching {substr!r}")

    i_in, i_out = dev(CABLE_CAPTURE, False), dev(output, True)

    ring = np.zeros((SR, 2), dtype=np.float32)       # 1 s
    st = dict(w=0, r=0, under=0, over=0, drift=0, speaking=False, vol=1.0)
    # VB-Cable claims hardware volume (QueryHardwareSupport 0x7), so Windows never applies the cable's
    # slider to the audio and the driver ignores it: the slider is applied here instead, dB for dB.
    ep = Endpoints()
    cable_vol = ep.volume(ep.find(CABLE_RENDER))
    outputs = [key for key, name in ep.names.items() if name.casefold() == output.casefold()]
    pid = os.getpid()
    gain_restore_failed = False

    def restore_output_gain():
        # Windows can persist Python's previous session gain on this endpoint.
        # The worker already applies the cable slider in DSP, so its gain is unity.
        nonlocal gain_restore_failed
        try:
            for endpoint in outputs:
                for volume in ep.sessions(endpoint, pid):
                    if volume.GetMasterVolume() != 1.0:
                        volume.SetMasterVolume(1.0, None)
        except Exception as exc:
            if not gain_restore_failed:
                log(f"worker: output session gain restore failed {exc!r}")
            gain_restore_failed = True
        else:
            gain_restore_failed = False

    def slider_gain():
        try:
            return 0.0 if cable_vol.GetMute() else min(1.0, 10 ** (cable_vol.GetMasterVolumeLevel() / 20))
        except Exception:
            return st["vol"]
    st["vol"] = slider_gain()
    fx = BackgroundFilter(c, closed_hz, closed_gain, st["vol"])
    lock = threading.Lock()

    def fill():
        return st["w"] - st["r"]

    def on_in(indata, frames, t, status):
        with lock:
            n = len(ring)
            if fill() + frames > n:                  # reader stalled: drop the oldest
                st["r"] = st["w"] + frames - n
                st["over"] += 1
            idx = (st["w"] + np.arange(frames)) % n
            ring[idx] = indata[:, :2]
            st["w"] += frames

    def on_out(outdata, frames, t, status):
        with lock:
            f = fill()
            if f < frames:                           # not enough yet: silence, keep buffering
                outdata[:] = 0
                st["under"] += 1
                return
            take = frames
            if f > target + BLOCK * 2:               # clocks drift apart: read one extra / one fewer
                take, st["drift"] = frames + 1, st["drift"] + 1
            elif f < target - BLOCK and f >= frames + 1:
                take = frames - 1
                st["drift"] -= 1
            idx = (st["r"] + np.arange(take)) % len(ring)
            x = ring[idx].astype(np.float64)
            st["r"] += take
        if take != frames:                           # stretch/squeeze one sample: linear, inaudible
            pos = np.linspace(0, take - 1, frames)
            x = np.stack([np.interp(pos, np.arange(take), x[:, k]) for k in range(2)], axis=1)
        outdata[:] = fx.process(x, st["speaking"], st["vol"]).astype(np.float32)

    def describe(m):
        hz, gain = sound_mix.filter_targets(m, c)
        return (f"cutoff={hz:.0f}Hz level={20 * np.log10(max(gain, 1e-6)):+.1f}dB "
                + ("(config)" if m.legacy else f"(mix muffle={m.muffle} level={m.background_level}%)"))

    ws = sd.WasapiSettings(auto_convert=True)
    log(f"worker: in={sd.query_devices(i_in)['name']!r} out={sd.query_devices(i_out)['name']!r} "
        f"{describe(mix)} q={c['bgfx_q']} diffuse={fx.diffuse} room={c['bgfx_room']} "
        f"target={c['bgfx_latency_ms']}ms")
    with sd.InputStream(device=i_in, samplerate=SR, channels=2, dtype="float32", blocksize=BLOCK,
                        latency="low", extra_settings=ws, callback=on_in), \
         sd.OutputStream(device=i_out, samplerate=SR, channels=2, dtype="float32", blocksize=BLOCK,
                         latency="low", extra_settings=ws, callback=on_out):
        restore_output_gain()
        _touch(HEART)                                # before READY: the supervisor checks it from then on
        _touch(READY)
        last_stat = last_beat = time.time()
        while not os.path.exists(STOP):
            if time.time() - last_beat > 0.5 and not supervisor_alive():
                log("worker: supervisor is gone; exiting")   # nobody would ever stop this orphan
                break
            st["speaking"] = os.path.exists(SPEAKING)
            st["vol"] = slider_gain()
            latest = mixes.current()                 # a stat at most every 0.25 s; re-read on change
            if latest is not mix:
                mix = latest
                fx.target(*sound_mix.filter_targets(mix, c))
                log(f"worker: mix {describe(mix)}")
            if time.time() - last_beat > 0.5:
                restore_output_gain()
                _touch(HEART)
                last_beat = time.time()
            if time.time() - last_stat > 300:
                log(f"worker: under={st['under']} over={st['over']} drift={st['drift']} fill={fill()}")
                last_stat = time.time()
            time.sleep(0.02)


# ------------------------------------------------------------------ supervisor

class FollowTarget:
    """Remember the preferred endpoint while a temporary unplug fallback is playing."""

    def __init__(self, ep):
        saved = audio_route.read_target()
        cur = ep.default_id()
        real = self.real(ep, cur)
        self.preferred = cur if real else saved.get("preferred") or saved.get("id")
        target = self.preferred
        if not self.real(ep, target):
            target = saved.get("id")
        if not self.real(ep, target):
            target = next((i for i, n in ep.names.items() if n == saved.get("name") and
                           self.real(ep, i)), None)
            if target and self.preferred == saved.get("id"):
                self.preferred = target
            target = target or fallback_id(ep)
        self.preferred = self.preferred or target
        self.active = None
        self.pending = None
        self.since = 0
        self.select(ep, target)

    @staticmethod
    def real(ep, endpoint):
        return bool(ep.names.get(endpoint)) and not is_virtual(ep.name(endpoint))

    def select(self, ep, target, *, remember=False):
        if self.active != target or remember:
            if remember:
                self.preferred = target
            audio_route.write_target(target, ep.name(target) if target else "", self.preferred)
            self.active = target
            log(f"follow: target -> {ep.name(target)!r}")

    def observe(self, ep, cur, now, parked=None):
        # Windows may already have picked the stand-in when a USB device disappears.
        if not self.real(ep, self.active):
            target = cur if self.real(ep, cur) else fallback_id(ep)
            self.preferred = self.preferred or target
            self.select(ep, target)
        # Picking the stand-in from the tray while the cable owns the default is
        # also an explicit choice, even though the worker is already playing there.
        selected = cur != self.active or (parked == cur and cur != self.preferred)
        candidate = cur if self.real(ep, cur) and selected else None
        if candidate != self.pending:
            self.pending, self.since = candidate, now
        if candidate and now - self.since >= 1:
            self.select(ep, candidate, remember=True)
            self.pending = None
        elif not candidate and self.real(ep, self.preferred):
            self.select(ep, self.preferred)


def supervise():
    if not cfg()["bgfx"]:
        log("run: bgfx is off in config; nothing to do")
        return 0
    _rm(STOP)
    ep = Endpoints()
    follow = FollowTarget(ep) if audio_route.follows(cfg(), "bgfx_out") else None
    published = None
    parked = None
    proc, backoff, retry_at, last_follow = None, 2.0, 0.0, 0.0
    fell_back = None             # stand-in default we chose while bgfx_out was missing
    last_scan = time.time()
    log(f"run: pid={os.getpid()} output={'follow' if follow else cfg()['bgfx_out']!r}")

    def real_id():
        if follow:
            return follow.active
        pin = cfg()["bgfx_out"].lower()
        return next((i for i, n in ep.names.items() if pin in n.lower()
                     and not is_virtual(n)), None)

    def give_back(why):
        """Never leave the cable as the default without a worker behind it."""
        nonlocal fell_back, parked
        cur, real = ep.default_id(), real_id()
        if cur and is_virtual(ep.name(cur)):
            target = real or fallback_id(ep)
            if target:
                try:
                    hand_volume(ep, cur, target, why)
                    if real:
                        set_bella(ep, real, 1.0)
                    ep.set_default(target)
                    parked = None
                    fell_back = None if real else target
                    log(f"default -> {ep.name(target)!r} ({why})")
                except Exception as e:
                    log(f"default restore failed {e!r}")

    def restore_parked(cable):
        nonlocal parked
        if parked in ep.names and cable:
            hand_volume(ep, cable, parked, "leaving effect")
            try:
                set_bella(ep, parked, 1.0)
            except Exception as e:
                log(f"Bella volume restore failed {e!r}")
        parked = None

    def stop_worker():
        nonlocal proc
        if proc and proc.poll() is None:
            proc.kill()
            try:
                proc.wait(5)
            except Exception:
                pass
        proc = None
        _rm(READY)

    try:
        while not os.path.exists(STOP):
            time.sleep(0.25)
            try:
                if time.time() - last_scan > 2:              # notice devices plugged in / removed
                    ep.refresh()
                    last_scan = time.time()
                cur = ep.default_id()
                cable, real = ep.find(CABLE_RENDER), real_id()
                if follow:
                    previous = real
                    if cur != cable and cur != previous and cur != follow.pending:
                        ep.refresh()
                    follow.observe(ep, cur, time.monotonic(), parked)
                    real = follow.active
                    if previous != real:
                        restore_parked(cable)
                        stop_worker()
                        retry_at = 0
                        if cur and cur == previous and real:
                            hand_volume(ep, cur, real, "device back")
                            ep.set_default(real)
                            cur = real
                if parked and cur != cable and cable and not (follow and follow.pending):
                    restore_parked(cable)
                if not follow and (real or fallback_id(ep)) != published:
                    target = real or fallback_id(ep)
                    audio_route.write_target(target, ep.name(target) if target else "", real)
                    published = target
                if proc is not None:
                    dead = proc.poll() is not None
                    stale = os.path.exists(READY) and _age(HEART) > 3
                    if dead or stale:
                        log(f"worker {'exited rc=' + str(proc.returncode) if dead else 'hung'}; backoff {backoff:.0f}s")
                        stop_worker()
                        give_back("worker down")
                        retry_at, backoff = time.time() + backoff, min(backoff * 2, 60)
                        continue
                    if os.path.exists(READY):
                        if cur == real and cable and not (follow and follow.pending):            # streams up: route everything through us
                            hand_volume(ep, real, cable, "going live")
                            ep.volume(real).SetMasterVolumeLevelScalar(1.0, None)
                            ep.volume(real).SetMute(0, None)
                            parked = real
                            ep.set_default(cable)
                            log(f"default -> {ep.name(cable)!r}; effect live; {ep.name(real)!r} parked at 100%")
                            backoff = 2.0
                        elif cur == cable:
                            if time.time() - last_follow > 0.5:
                                follow_slider(ep, cable, real)
                                last_follow = time.time()
                        elif cur != cable and not (follow and follow.pending):
                            log(f"output changed to {ep.name(cur)!r}; effect paused until "
                                f"{cfg()['bgfx_out']!r} is the default again")
                            stop_worker()
                    continue
                give_back("no worker")
                if fell_back and real and cur == fell_back:   # headphones are back: return to them
                    hand_volume(ep, cur, real, "device back")
                    ep.set_default(real)
                    log(f"default -> {ep.name(real)!r} (device back)")
                    fell_back, cur = None, real
                if not cable or not real or cur != real or time.time() < retry_at:
                    continue
                _rm(READY); _rm(HEART)
                flags = 0x08000000                            # CREATE_NO_WINDOW
                proc = subprocess.Popen([sys.executable, os.path.abspath(__file__), "worker", ep.name(real)],
                                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.PIPE, creationflags=flags,
                                        env=dict(os.environ, HEARWIRE_BGFX_WORKER_LOG="1",
                                                 HEARWIRE_BGFX_SUPERVISOR=str(os.getpid())))
                threading.Thread(target=log_worker_errors, args=(proc.stderr,), daemon=True).start()
                t0 = time.time()
                while time.time() - t0 < 15 and proc.poll() is None and not os.path.exists(READY):
                    time.sleep(0.1)
                if not os.path.exists(READY):
                    log("worker did not come up")
                    stop_worker()
                    retry_at, backoff = time.time() + backoff, min(backoff * 2, 60)
            except Exception as e:
                log(f"run: loop error {e!r}")
                time.sleep(1)
    finally:
        stop_worker()
        try:
            give_back("stopping")
            output = ep.default_id()
            if os.path.exists(STOP) and output and not is_virtual(ep.name(output)):
                with open(STOP, "w") as flag:
                    flag.write("restored")
        except Exception as e:
            log(f"run: final restore failed {e!r}")
        log("run: stopped")
    return 0


def confirm_physical_output():
    """Verify the Windows default after cleanup when Python audio packages are absent."""
    command = r"""
$ErrorActionPreference = 'Stop'
$type = [Windows.Media.Devices.MediaDevice,Windows.Media.Devices,ContentType=WindowsRuntime]
$id = $type::GetDefaultAudioRenderId(0)
if ($id -notmatch '\{0\.0\.0\.00000000\}\.(\{[a-fA-F0-9-]+\})') { exit 1 }
$key = "HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\MMDevices\Audio\Render\$($Matches[1])\Properties"
(Get-ItemProperty -LiteralPath $key).'{a45c254e-df1c-4efd-8020-67d146a850e0},14'
"""
    result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
                            capture_output=True, text=True)
    name = result.stdout.strip()
    if result.returncode == 0 and name and not is_virtual(name):
        return 0
    print("Select the physical default output in Windows Sound settings, then retry the uninstall.")
    return 1


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "run":
        return supervise()
    if cmd == "worker":
        try:
            sup = os.environ.get("HEARWIRE_BGFX_SUPERVISOR", "")
            worker(sys.argv[2], int(sup) if sup.isdigit() else None)
            return 0
        except Exception as e:
            log(f"worker: error {e!r}")
            return 1
    if cmd == "off":
        _touch(STOP)
        t0 = time.time()
        while time.time() - t0 < 6:
            with open(STOP) as flag:
                if flag.read() == "restored":
                    return 0
            time.sleep(0.2)
        # the supervisor restores the default; if it is not running, do it here
        try:
            ep = Endpoints()
        except ModuleNotFoundError:
            return confirm_physical_output()
        cur = ep.default_id()
        if cur and is_virtual(ep.name(cur)):
            real = (FollowTarget(ep).active if audio_route.follows(cfg(), "bgfx_out") else
                    ep.find(cfg()["bgfx_out"]))
            if not real or is_virtual(ep.name(real)):
                real = fallback_id(ep)
            if real:
                hand_volume(ep, cur, real, "off")
                ep.set_default(real)
        if is_virtual(ep.name(ep.default_id())):
            print("Select a physical default output in Windows Sound settings, then retry.")
            return 1
        print(f"off; default output: {ep.name(ep.default_id())}")
        return 0
    if cmd == "status":
        ep = Endpoints()
        live = audio_route.live()
        print(f"bgfx: {'live' if live else 'not running'}  config bgfx={cfg()['bgfx']}  "
              f"default output: {ep.name(ep.default_id())}")
        return 0 if live else 1
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
