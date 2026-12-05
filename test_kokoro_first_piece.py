from contextlib import closing
import threading

import numpy as np

import speaker


def test_kokoro_yields_the_closing_clause_before_synthesizing_the_rest():
    instance = object.__new__(speaker.Speaker)
    instance.np = np
    instance.engine = "kokoro"
    instance.synth_lock = threading.Lock()
    calls = []

    def synth(text):
        calls.append(text)
        return np.ones(240, dtype=np.float32)

    instance._synth = synth
    text = "The build completed and all checks passed."
    with closing(instance._synth_piece(text, first_piece=True)) as chunks:
        first = next(chunks)
        assert calls == ["The build completed"]
        rest, = chunks
        assert calls == ["The build completed", "and all checks passed."]
        assert first[-1] == rest[0] == 0
        assert first[0] == rest[-1] == 1
    assert len(list(instance._synth_piece(text))) == 1
    assert calls[-1] == text
