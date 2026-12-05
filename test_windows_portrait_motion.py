import sys
from concurrent.futures import Future
from types import SimpleNamespace
from unittest.mock import Mock

from desktop.windows import portrait_player as player
from desktop.windows.delivery import DeliveryResult
from desktop.windows.talk import Talk
from desktop.windows.tray import Tray


def test_packaged_portrait_loops_with_fixed_eyes_and_separate_playback_light():
    art = player.artwork()
    first = art.frame(0, size=68)
    gust = art.frame(20, size=68)
    assert first.size == (68, 68) and first.mode == "RGBA"
    assert first.tobytes() != gust.tobytes()
    assert first.tobytes() == art.frame(art.frame_count, size=68).tobytes()
    still = art.frame(None, size=68)
    for pose in ("attentive", "waiting", "settled", "half", "closed"):
        assert art.frame(None, pose=pose, size=68).tobytes() != still.tobytes()
    assert art.frame(0, glow=1).tobytes() != first.tobytes()
    assert art.frame(0, pose="closed", glow=1).tobytes() == art.frame(0, pose="closed").tobytes()


def test_open_irises_stay_registered_through_every_hair_exposure():
    art = player.artwork()
    # Web art contains a baked blink. On Windows the same hair exposure can
    # instead accompany a microphone event, a pending request or a live blink.
    for box in [(21, 44, 26, 47), (41, 41, 44, 44)]:
        region = art.frame(0, size=68).crop(box).tobytes()
        assert all(art.frame(i, size=68).crop(box).tobytes() == region
                   for i in range(art.frame_count))


def test_held_talk_refreshes_portrait_in_place_before_releasing_control(monkeypatch):
    monkeypatch.setitem(sys.modules, "tkinter", SimpleNamespace(ttk=SimpleNamespace()))
    monkeypatch.setitem(sys.modules, "desktop.windows.pages", SimpleNamespace(inside=Mock()))
    tray = Mock(compact_drag=None)
    tray.pages.current = tray.pages.home
    tray.controller.panel_data.return_value = dict(mic=True, opening=False, elapsed=2)
    Tray.paint_top(tray)
    tray.patch_outputs.assert_called_once_with(dict(mic=True, opening=False))
    tray.paint_talk.assert_called_once_with(dict(mic=True, opening=False, elapsed=2))
    assert tray.rendered is None


def test_bella_uses_confirmed_events_for_expressions():
    model = dict(connected=True, portrait_confirmed_at=10)
    assert player.eye_pose(model, 10.1, 0, True) == "settled"
    assert player.eye_pose(model, 11, 0, True) == "open"
    assert player.eye_pose(dict(model, pending=["Review"]), 10.1, 0, False) == "waiting"
    assert player.eye_pose(dict(model, pending=["Review"], mic=True), 10.1, 0, True) == "attentive"
    assert player.eye_pose({}, 11, 4.02, True) == "closed"
    assert player.eye_pose({}, 11, 4.02, False) == "open"


def test_blink_reads_half_closed_then_half_at_every_cel_clock_offset():
    period = 1 / player.artwork().fps
    for start in (3.95, 10.6):
        for offset_ms in range(round(1000 * period)):
            poses = [
                player.eye_pose({}, 0, start + offset_ms / 1000 + step * period, True)
                for step in range(5)
            ]
            peak = poses.index("closed")
            assert "half" in poses[:peak] and "half" in poses[peak + 1:]


def test_talk_only_marks_verified_outcomes_including_recovered_answers():
    desk = object()
    clock = [1.]
    talk = Talk(desk, device="desk", speaker_status=lambda: (True, False), notice=Mock(),
                echo=Mock(), recording=Mock(), executor=Mock(), clock=lambda: clock[0])
    for status in ("unknown", "refused", "queued"):
        talk.finish_tell(DeliveryResult(status))
        assert talk.last_confirmed_at is None
    talk.finish_tell(DeliveryResult("delivered"))
    assert talk.last_confirmed_at == 1.
    clock[0] = 4.
    future = Future()
    future.set_result(DeliveryResult("settled"))
    talk.pending = future, None, 10.
    talk._check_results(clock[0])
    assert talk.last_confirmed_at == 4.
    clock[0] = 8.
    talk.upload_result(future, desk, cancelled=True)
    assert talk.last_confirmed_at == 8.


def test_mapped_animation_reuses_its_image_and_stops_when_hidden(monkeypatch):
    clock = [100.]
    allowed = [True]
    monkeypatch.setattr(player, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(player, "_allows_motion", lambda: allowed[0])
    monkeypatch.setattr(player, "artwork", lambda: SimpleNamespace(fps=20, frame_count=80))
    render = Mock(return_value=b"png")
    monkeypatch.setattr(player, "_frame_png", render)
    image = Mock()
    monkeypatch.setitem(sys.modules, "tkinter", SimpleNamespace(PhotoImage=image))
    root, label = Mock(), Mock()
    label.nametowidget.return_value = root
    label.winfo_viewable.return_value = True
    root.after.return_value = "job"
    panel = player.PortraitPlayer(label, SimpleNamespace(mode="dark", px=int), 68, {})
    events = {args[0]: args[1] for args, _ in label.bind.call_args_list}
    label.winfo_viewable.return_value = False
    events["<Map>"]()
    assert panel.started is None and panel.timer is None
    label.winfo_viewable.return_value = True
    events["<Visibility>"]()
    events["<Visibility>"]()
    render.assert_called_once_with(0, "open", 68, 0)
    clock[0] += .125
    panel._tick()
    render.assert_called_with(2, "open", 68, 0)
    image.assert_called_once()
    allowed[0] = False
    clock[0] += 1
    panel._tick()
    render.assert_called_with(None, "open", 68, 0)
    panel.update({"mic": True}, 0)
    # Listening without motion: attentive eyes and a steady glow, distinct from idle and from speech.
    render.assert_called_with(None, "attentive", 68, player.LISTEN_STILL)
    allowed[0] = True
    panel.theme.mode = "contrast"
    panel.update({"mic": False}, 0)
    render.assert_called_with(None, "open", 68, 0)
    panel._unmap()
    root.after_cancel.assert_called_once_with("job")
    render.reset_mock()
    panel.update({"mic": False}, 0)
    render.assert_not_called()
    assert panel.timer is None
    panel._destroy()
    assert panel.photo is None
