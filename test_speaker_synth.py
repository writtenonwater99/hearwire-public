"""S1: synthesis is one-at-a-time and the producer never outlives speak()."""
import os
import threading
import time

import pytest

from test_speaker_fakes import FakeEngine, load_speaker, make_speaker, spoken_pieces


@pytest.fixture
def mod(tmp_path, monkeypatch):
    return load_speaker(tmp_path, monkeypatch)


def _flag(path):
    with open(path, "w") as f:
        f.write("1")


def test_normal_playback_order_unchanged(mod):
    sp = make_speaker(mod, FakeEngine(chunks=2))
    sp.speak({"kind": "speak", "text": "one | two | three", "ts": time.time()})
    assert spoken_pieces(sp) == [("one", 0), ("one", 1), ("two", 0), ("two", 1),
                                 ("three", 0), ("three", 1)]
    # every piece is followed by its pause write
    kinds = ["speech" if sp.fake.decode(a) else "pause" for a in sp.sd.writes]
    assert kinds == ["speech", "speech", "pause"] * 3


def test_barge_leaves_no_live_producer(mod):
    eng = FakeEngine(chunks=40, delay=0.02)
    sp = make_speaker(mod, eng)

    def on_write(_stream, _a):
        if sp.sd.n_writes == 1:
            _flag(mod.BARGE)
    sp.sd.on_write = on_write
    sp.speak({"kind": "speak", "text": "aaa | bbb | ccc", "ts": time.time()})
    assert eng.threads and not any(t.is_alive() for t in eng.threads)
    assert eng.calls == ["aaa"]          # stopped inside the first piece, nothing synthesized ahead


def test_write_error_leaves_no_live_producer(mod, monkeypatch):
    monkeypatch.setattr(mod, "BACKOFF_S", (0.0,))
    eng = FakeEngine(chunks=40, delay=0.02)
    sp = make_speaker(mod, eng)

    def on_write(_stream, _a):
        raise RuntimeError("boom")
    sp.sd.on_write = on_write
    assert sp.speak({"kind": "speak", "text": "aaa | bbb", "ts": time.time()}) is False
    assert not any(t.is_alive() for t in eng.threads if t is not threading.main_thread())


def test_stopped_job_does_not_overlap_the_next_job(mod):
    eng = FakeEngine(chunks=30, delay=0.01)
    sp = make_speaker(mod, eng)

    def on_write(_stream, _a):
        if sp.sd.n_writes == 1 and not os.path.exists(mod.BARGE + ".done"):
            _flag(mod.BARGE)
            _flag(mod.BARGE + ".done")
    sp.sd.on_write = on_write
    sp.speak({"kind": "speak", "text": "first | second", "ts": time.time()})
    os.remove(mod.BARGE)
    sp.speak({"kind": "speak", "text": "third | fourth", "ts": time.time()})
    assert not eng.overlap
    assert not any(t.is_alive() for t in eng.threads if t is not threading.main_thread())


def test_inline_notify_never_synthesizes_alongside_the_producer(mod):
    eng = FakeEngine(chunks=6, delay=0.01)
    sp = make_speaker(mod, eng)
    mod.enqueue("note one | note two", kind="notify")
    sp.speak({"kind": "speak", "text": "alpha | beta | gamma", "ts": time.time()})
    assert not eng.overlap
    got = [k[0] for k in spoken_pieces(sp)]
    order = []
    for p in got:
        if not order or order[-1] != p:
            order.append(p)
    assert order == ["alpha", "note one", "note two", "beta", "gamma"]
    assert not any(t.is_alive() for t in eng.threads if t is not threading.main_thread())


# ---------------------------------------------------- regression checks

def test_a_piece_the_engine_cannot_say_does_not_take_the_rest(mod):
    """A producer exception used to end the job silently; the remaining pieces were lost."""
    eng = FakeEngine(chunks=1)
    real = eng.stream

    def stream(piece):
        if piece == "bad":
            raise RuntimeError("engine hiccup")
        return real(piece)
    sp = make_speaker(mod, eng)
    sp._synth_stream = stream
    logged = []
    real_log = mod.log
    mod.log = lambda msg: (logged.append(msg), real_log(msg))   # in memory: a file read raced on Windows
    try:
        assert sp.speak({"kind": "speak", "text": "one | bad | three", "ts": time.time()}) is True
    finally:
        mod.log = real_log
    assert spoken_pieces(sp) == [("one", 0), ("three", 0)]
    assert any("synth: piece failed" in m for m in logged)


def test_pocket_gain_trims_the_engine_output(mod):
    """A newer model can be several dB louder than the last; pocket_gain_db keeps the level."""
    import numpy as np

    class Engine:
        def generate_audio_stream(self, state, text):
            yield np.full(8, 0.5, np.float32)
    sp = make_speaker(mod)
    sp.engine, sp.pocket, sp.pocket_state = "pocket", Engine(), object()
    out = list(mod.Speaker._synth_stream(sp, "x"))
    assert np.allclose(out[0], 0.5)                       # no setting: untouched
    sp.pocket_gain = 10 ** (-6.0 / 20)
    out = list(mod.Speaker._synth_stream(sp, "x"))
    assert np.allclose(out[0], 0.5 * 10 ** (-6.0 / 20)) and out[0].dtype == np.float32
