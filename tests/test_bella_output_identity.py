"""Normal Windows speaker open and recovery against a changing PortAudio enumeration."""
import pytest

from desktop.windows import core_audio
from test_speaker_fakes import load_speaker
from test_speaker_outdev import DevSD, _speaker


def test_endpoint_pin_through_loss_and_reopen(tmp_path, monkeypatch):
    mod = load_speaker(tmp_path, monkeypatch)
    monkeypatch.setattr(mod, 'BACKOFF_S', (0,))
    monkeypatch.setattr(mod, '_flagged', lambda: False)
    row = ('USB Audio', 1, 2)
    sd = DevSD([row, row])
    ids = ['left', 'right']
    monkeypatch.setattr(core_audio, 'wasapi_endpoint_ids', lambda sd, indices: {i: ids[i] for i in indices})
    sp = _speaker(mod, sd, out='endpoint:RIGHT')
    sp._open()
    assert sd.kw['device'] == 1

    ids.reverse()
    sd.devices[0] = ('Renamed USB output', 1, 2)
    assert sp._recover(OSError('device changed'), 1) is True
    assert sd.kw['device'] == 0

    del ids[0], sd.devices[0]
    assert sp._recover(OSError('unplugged'), 2) is False
    assert sp.stream is None and sd.opens == 2

    ids.append('right')
    sd.devices.append(row)
    sp._open()
    assert sd.kw['device'] == 1 and sd.opens == 3


def test_legacy_name_exact_before_partial_and_ambiguous_in_either_order(tmp_path, monkeypatch):
    mod = load_speaker(tmp_path, monkeypatch)
    sd = DevSD([('USB Audio Pro', 1, 2), ('USB Audio', 1, 2)])
    sp = _speaker(mod, sd, out='usb audio')
    monkeypatch.setattr(core_audio, 'wasapi_endpoint_ids', lambda sd, indices: {i: str(i) for i in indices})
    for _ in range(2):
        sp.c['output_device'] = 'usb audio'
        assert sd.devices[sp._pinned_out()][0] == 'USB Audio'
        sp.c['output_device'] = 'usb'
        with pytest.raises(mod.audio_route.OutputSelectionError, match='Multiple.*endpoint:'):
            sp._open()
        sd.devices.reverse()
    sd.devices[:] = [('USB Audio', 1, 2)] * 2 + [('USB Audio', 0, 2)]
    sp.c['output_device'] = 'usb audio'
    with pytest.raises(mod.audio_route.OutputSelectionError, match='Multiple'):
        sp._open()
    assert sd.opens == 0
