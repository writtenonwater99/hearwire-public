"""Check spatial separation, real bands, and the visible tray's Tk lifecycle."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from desktop.windows import playback_motion as motion


def crest_count(heat):
    # A single crest may occupy several bins at the same display brightness.
    slopes = [value - heat[i - 1] for i, value in enumerate(heat) if value != heat[i - 1]]
    return sum(slopes[i - 1] > 0 and slope < 0 for i, slope in enumerate(slopes))


def test_sixteen_distinct_peaks_stay_still_for_reduced_motion():
    envelope = motion._Envelope()
    low = envelope.step(1., (.1, .1, .1, .1), True)
    first = envelope.edge(low, True)
    high = envelope.step(1.2, (1., 1., 1., 1.), True)
    assert first == envelope.edge(high, True)
    assert len(low) == len(motion._POOLS) == 16
    assert crest_count(first) == 16
    assert .3 * max(first) <= min(first) <= .7 * max(first)


def test_all_sixteen_highlights_remain_separate_through_a_full_rotation():
    envelope = motion._Envelope()
    for i in range(40):
        levels = envelope.step(i * .04, (1.,) * 4, False)
    for phase in range(65):
        envelope.phase = phase / 64
        heat = envelope.edge(levels, False)
        assert crest_count(heat) == 16
        assert .3 * max(heat) <= min(heat) <= .7 * max(heat)


def test_the_four_lights_for_each_frequency_respond_to_a_burst_at_different_times():
    for band in range(4):
        envelope = motion._Envelope()
        samples = []
        for tick in range(60):
            burst = tuple(float(channel == band and 10 <= tick < 18) for channel in range(4))
            samples.append(tuple(envelope.step(tick * .04, burst, False)))

        responding = [i for i, pool in enumerate(motion._POOLS) if pool[2] == band]
        maxima = [max(range(len(samples)), key=lambda t: samples[t][i]) for i in responding]
        strengths = [samples[t][i] for t, i in zip(maxima, responding)]
        assert len(set(maxima)) == 4                   # Direct voice plus distinct trailing accents.
        assert max(strengths) - min(strengths) > .25
        assert all(samples[t][i] == 0. for t in range(10) for i in responding)
        for other, pool in enumerate(motion._WAVEFORM_POOLS):
            if other != band:
                assert all(frame[pool] == 0. for frame in samples)


def test_frequency_peaks_follow_speech_and_decay_in_silence():
    envelope = motion._Envelope()
    bands = (.8, .12, .29, .05)
    for i in range(22):
        levels = envelope.step(i * .04, bands, False)
    for frequency, pool in enumerate(motion._WAVEFORM_POOLS):
        assert motion._POOLS[pool][2:4] == (frequency, 0)
    bass, low_mid, high_mid, treble = (levels[pool] for pool in motion._WAVEFORM_POOLS)
    assert bass > high_mid > low_mid > treble
    before = envelope.edge(levels, False)
    for i in range(22, 42):
        levels = envelope.step(i * .04, bands, False)
    assert envelope.edge(levels, False) != before
    for i in range(42, 100):
        levels = envelope.step(i * .04, (0.,) * 4, False)
    assert max(levels) < .01


def test_home_waveform_lights_and_stops_polling_when_hidden(tk_root, monkeypatch):
    import tkinter as tk

    theme = SimpleNamespace(mode="dark", colors={"bg": "#212224"}, px=round)
    frame = SimpleNamespace(title="Set up sound", agent="Codex", voice="Heart", bands=(.8, .4, .3, .6))
    home = tk.Frame(tk_root, bg=theme.colors["bg"])
    home.pack(fill="both", expand=True)
    tk_root.geometry("406x385+20000+20000")
    tk_root.deiconify()
    calls, changes, closed, eyes = [], [], [], []
    allowed = [True]
    monkeypatch.setattr(motion, "_allows_motion", lambda: False)
    outer = Mock()
    monkeypatch.setattr(motion, "OuterGlow", lambda: outer)
    lights = motion.EdgeLights(home, theme, read=lambda: calls.append(1) or frame,
                               on_change=changes.append, on_close=lambda: closed.append(1),
                               allowed=lambda: allowed[0], on_eye_change=eyes.append)
    mark = lights.waveform(home)
    mark.place(x=18, y=18)
    try:
        tk_root.update()
        lights.refresh()
        assert changes == [frame] and lights.lit
        assert eyes == [2 + round((motion.EYE_STEPS - 2) * max(motion._STILL))]
        assert mark.itemcget(lights.bars[0], "state") == "normal"
        assert not lights.mapping  # No duplicate inner outline while the desktop layer is drawing.
        owner, heat, mode = outer.paint.call_args.args
        assert owner == tk_root.winfo_id() and mode == "dark"
        assert list(heat) == motion._Envelope().edge(motion._STILL, True)
        # A static reduced-motion frame must follow drag without repainting.
        outer.paint.reset_mock()
        lights.sync_position()
        lights.refresh()
        outer.sync_position.assert_called_once_with()
        outer.paint.assert_not_called()
        assert len(eyes) == 1
        allowed[0] = False
        outer.hide.reset_mock()
        lights.refresh()
        assert changes[-1] is None and not lights.lit
        assert eyes[-1] == 0
        outer.hide.assert_called_once_with()
        assert mark.itemcget(lights.bars[0], "state") == "hidden"
        allowed[0] = True
        theme.mode, theme.colors["fg"] = "contrast", "#FFFFFF"
        lights.refresh()
        outer.paint.assert_not_called()
        assert lights.lit and mark.itemcget(lights.bars[0], "state") == "normal"
        assert len(lights.mapping) == 4 and lights.fallback_lit
        assert not lights.mapping[0][0].transparency_get(61, 1)
        theme.mode = "light"
        outer.paint.return_value = False  # Native surface unavailable: the inner ink must survive.
        lights.refresh()
        assert outer.paint.call_args.args[2] == "light" and lights.lit
        photo = lights.mapping[0][0]
        assert not photo.transparency_get(61, 1)
        outer.paint.return_value = True
        lights.motion_check = 0
        monkeypatch.setattr(motion, "_allows_motion", lambda: True)
        lights.refresh()
        assert not lights.fallback_lit and photo.transparency_get(61, 1)
        assert eyes[-1] == 2 + round((motion.EYE_STEPS - 2) * max(lights.envelope.levels))
        outer.hide.reset_mock()
        home.pack_forget()
        tk_root.update()
        assert lights.timer is None and not lights.lit
        assert eyes[-1] == 0
        outer.hide.assert_called()
        count = len(calls)
        lights.refresh()
        assert len(calls) == count
    finally:
        lights.close()
        home.destroy()
    assert closed == [1]
    outer.close.assert_called_once_with()


@pytest.fixture
def meter(tk_root, monkeypatch):
    import tkinter as tk

    home = tk.Frame(tk_root)
    home.pack(fill="both", expand=True)
    tk_root.geometry("408x456+20000+20000")
    tk_root.deiconify()
    tk_root.update()
    source = SimpleNamespace(now=10., allowed=True, motion=True,
                             frame=SimpleNamespace(title="Mix", agent="Codex", voice="Bella", bands=(1., .5, .6, .8)))
    theme = SimpleNamespace(mode="light", colors={"bg": "#ffffff", "signal_ink": "#334400"}, px=round)
    outer, changes = Mock(), []
    monkeypatch.setattr(motion, "_allows_motion", lambda: source.motion)
    monkeypatch.setattr(motion, "OuterGlow", lambda: outer)
    lights = motion.EdgeLights(home, theme, read=lambda: source.frame, allowed=lambda: source.allowed,
                               on_change=lambda frame: changes.append((frame, lights.releasing, lights.ended_naturally)))
    lights.clock = lambda: source.now
    lights.waveform(home).place(x=0, y=0)
    tk_root.update()
    try:
        for i in range(18):
            source.now += .04
            lights.refresh()
        yield source, lights, outer, changes
    finally:
        lights.close()
        home.destroy()


def test_natural_end_fades_the_displayed_profile_and_keeps_its_title(meter):
    source, lights, outer, changes = meter
    frame, source.frame = source.frame, None
    full = outer.paint.call_args.args[1]
    peak = lights.eye_step
    t0 = source.now
    lights.refresh()
    assert changes[-1] == (frame, True, False)
    assert outer.paint.call_args.args[1] == full
    assert lights.eye_step == peak

    for fraction in (.1, .35, .5, .85):
        source.now = t0 + fraction * motion._FADE_SECONDS
        lights.refresh()
        heat = outer.paint.call_args.args[1]
        gain = 1. - fraction * fraction * (3. - 2. * fraction)
        assert all(abs(actual - level * gain) <= .51 for actual, level in zip(heat, full))
        assert abs(lights.eye_step - peak * gain) <= .51
        assert lights.frame is frame and lights.releasing and lights.lit
    source.now = t0 + motion._FADE_SECONDS + .02
    lights.refresh()
    assert changes == [(frame, False, False), (frame, True, False), (None, False, True)]
    assert lights.eye_step == 0 and not lights.lit
    assert lights.mark.itemcget(lights.bars[0], "state") == "hidden"
    outer.hide.assert_called()
    lights.refresh()
    assert len(changes) == 3


@pytest.mark.parametrize("interruption", ["new", "blocked", "unmap", "close", "reduced"])
def test_active_release_can_be_superseded_or_stopped_immediately(meter, interruption):
    source, lights, outer, changes = meter
    source.frame = None
    lights.refresh()
    source.now += motion._FADE_SECONDS * .4
    lights.refresh()
    assert lights.releasing and lights.lit
    if interruption == "new":
        source.frame = SimpleNamespace(title="Fresh", agent="Claude", voice="Heart", bands=(.3,) * 4)
        lights.refresh()
        assert changes[-1] == (source.frame, False, False)
        assert lights.frame is source.frame and lights.lit
        assert all(entry[0] is not None for entry in changes)
    elif interruption == "close":
        lights.close()
        assert not lights.lit and not lights.releasing and lights.timer is None
        outer.close.assert_called_once_with()
    else:
        if interruption == "unmap":
            lights._unmap(None)
            assert lights.timer is None
        else:
            if interruption == "blocked":
                source.allowed = False
            else:
                source.motion = False
            lights.refresh()
        assert lights.frame is None and not lights.releasing and not lights.lit
        assert changes[-1] == (None, False, interruption == "reduced")
        assert lights.eye_step == 0
        outer.hide.assert_called()


def test_speech_spills_further_in_at_the_corners_and_less_in_compact():
    np = pytest.importorskip("numpy")
    from desktop.windows.outer_glow import _pixel_map

    def reach(spill):
        depth, corner, extent = spill
        pixels_, _, _ = _pixel_map(np, 408, 300, 24, 8, depth, corner, extent)
        y, x = np.divmod(pixels_, 408 + 48)
        x, y = x - 24, y - 24
        upper_left = (x >= 0) & (y >= 0) & (x < 100) & (y < 100)
        corner_depth = np.max(np.minimum(x, y)[upper_left & (abs(x - y) <= 1)])
        edge_depth = np.max(y[(x == 204) & (y >= 0) & (y < 100)])
        return corner_depth, edge_depth

    full_corner, full_edge = reach(motion.spill(False))
    compact_corner, compact_edge = reach(motion.spill(True))
    assert full_corner > full_edge and compact_corner > compact_edge
    assert compact_corner < full_corner and compact_edge < full_edge
