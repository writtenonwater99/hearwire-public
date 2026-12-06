"""Shared fakes for the test_speaker_* files: no audio hardware, no pycaw, no model.

Not a test module itself (it defines no tests); the others import it."""
import importlib.util
import os
import threading
import time
import types

import numpy as np

SPEAKER_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "core", "speaker.py")


def load_speaker(tmp_path, monkeypatch):
    """A fresh speaker module whose files all live in tmp_path."""
    spec = importlib.util.spec_from_file_location("speaker_under_test", SPEAKER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for attr, name in (("SPOOL", "spool"), ("HEARTBEAT", "heartbeat"), ("OFF", "off"),
                       ("LOG", "hearwire-speaker.log"), ("LEDGER", "duck_ledger.json"),
                       ("NORMALS", "duck_normals.json"), ("PIDFILE", "speaker.pid"),
                       ("STOPFLAG", "stop"), ("BARGE", "barge"), ("FLUSH", "flush"),
                       ("SPEAKING", "speaking"), ("SPOKEN", "hearwire-spoken.log"),
                       ("HOLD", "hold"), ("SKIP", "skip")):
        if hasattr(module, attr):
            monkeypatch.setattr(module, attr, str(tmp_path / name))
    os.makedirs(module.SPOOL, exist_ok=True)
    # The same tests run on the laptop and on the Mac. They take the Windows device path (follow
    # the default output, re-initialise only on a change) wherever they run; the Mac's path
    # (re-read the device list on every open) is asked for explicitly in test_speaker_machine.py.
    monkeypatch.setattr(module, "MACOS", False)
    monkeypatch.setattr(module, "WINDOWS", True)
    return module


class FakeStream:
    def __init__(self, sd):
        self.sd = sd
        self.closed = False

    def start(self):
        if self.sd.open_fails > 0:
            self.sd.open_fails -= 1
            raise RuntimeError("fake: device down")

    def write(self, a):
        if self.sd.on_write is not None:
            self.sd.on_write(self, a)
        if self.sd.write_fails_at is not None and self.sd.n_writes == self.sd.write_fails_at:
            self.sd.write_fails_at = None
            self.sd.n_writes += 1
            raise RuntimeError("fake: There is no driver installed on your system.")
        self.sd.n_writes += 1
        self.sd.writes.append(np.array(a, dtype=np.float32, copy=True))
        self.sd.events.append(("write", len(a)))
        return False

    def stop(self):
        pass

    def abort(self):
        pass

    def close(self):
        self.closed = True


class FakeSD:
    """sounddevice stand-in: records writes, opens, and PortAudio re-inits."""

    def __init__(self):
        self.writes = []
        self.events = []
        self.opens = 0
        self.reinits = 0
        self.n_writes = 0
        self.write_fails_at = None    # index of the write that raises once
        self.open_fails = 0           # how many next opens raise
        self.on_write = None

    def OutputStream(self, **kw):
        self.kw = kw                  # how the stream was opened (channels)
        self.opens += 1
        self.events.append(("open",))
        return FakeStream(self)

    def _terminate(self):
        self.events.append(("terminate",))

    def _initialize(self):
        self.reinits += 1
        self.events.append(("initialize",))

    default = types.SimpleNamespace(hostapi=0)

    def query_hostapis(self):
        return [{"name": "MME", "default_output_device": 0}]

    def query_devices(self, device=None, kind=None):
        row = {"name": "Fake Speakers", "hostapi": 0, "max_output_channels": 2}
        return row if kind or device is not None else [row]


class FakeEngine:
    """Synthesis stand-in. Each piece yields `chunks` arrays whose value encodes
    (piece text, chunk index); records any overlap between two syntheses."""

    def __init__(self, chunks=2, delay=0.0, size=8):
        self.chunks, self.delay, self.size = chunks, delay, size
        self.active = 0
        self.overlap = False
        self.calls = []
        self.threads = []
        self.codes = {}
        self.guard = threading.Lock()

    def code(self, piece, i):
        key = (piece, i)
        if key not in self.codes:
            self.codes[key] = 0.001 * (len(self.codes) + 1)
        return self.codes[key]

    def decode(self, a):
        """The (piece, chunk) a written array came from, or None (pause/cue/silence)."""
        if len(a) == 0:
            return None
        v = float(a[0])
        for key, code in self.codes.items():
            if abs(v - code) < 1e-7 and np.all(np.abs(a - code) < 1e-7):
                return key
        return None

    def stream(self, piece):
        with self.guard:
            self.active += 1
            if self.active > 1:
                self.overlap = True
            self.calls.append(piece)
            self.threads.append(threading.current_thread())
        try:
            for i in range(self.chunks):
                if self.delay:
                    time.sleep(self.delay)
                yield np.full(self.size, self.code(piece, i), dtype=np.float32)
        finally:
            with self.guard:
                self.active -= 1


class FakeDuck:
    def __init__(self):
        self.holds = 0
        self.releases = []

    def hold(self):
        self.holds += 1

    def release(self, *, all_endpoints=False):
        self.releases.append(time.time())

    def retry_repair(self):
        pass


def fake_spk():
    """speakability stand-in: text passes through; '|' separates sentences."""
    return types.SimpleNamespace(
        speakable=lambda t, budget=None, lang="en": t,
        phrase=lambda t, budget=None, lang="en": t,
        transport_safe=lambda t, lang="en": t,
        sentences=lambda t: [s.strip() for s in t.split("|") if s.strip()],
    )


def make_speaker(module, engine=None, sd=None, config=None):
    """A Speaker without __init__ (which would load the model)."""
    sp = object.__new__(module.Speaker)
    sp.spool_reader = module.SpoolReader()
    sp.c = dict(module.DEFAULTS)
    sp.c.update(sentence_pause_ms=10, tone_eq=False, poll_ms=10)
    if config:
        sp.c.update(config)
    sp.np = np
    sp.sd = sd or FakeSD()
    sp.spk = fake_spk()
    sp.duck = FakeDuck()
    sp.stream = None
    sp.pause = np.zeros(int(module.SR * sp.c["sentence_pause_ms"] / 1000), dtype=np.float32)
    sp.tone_sos = None
    sp.engine = "fake"
    sp.synth_lock = threading.Lock()
    sp.fake = engine or FakeEngine()
    sp._synth_stream = sp.fake.stream
    for attr, value in (("last_session", None), ("_names", None), ("_out_id", None)):
        setattr(sp, attr, value)
    sp._default_out_id = lambda: None
    return sp


def spoken_pieces(sp):
    """The (piece, chunk) keys written to the fake stream, in order (pauses dropped)."""
    out = []
    for a in sp.sd.writes:
        key = sp.fake.decode(a)
        if key is not None:
            out.append(key)
    return out
