from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import pytest

import speech_policy as policy


NIGHT = {"start": "22:00", "end": "07:00"}
STATE = {
    "speaker": "desk", "muted": False,
    "devices": [
        dict(id="desk", transport="ssh", form="desktop", online=None),
        dict(id="phone", transport="app", form="phone", online=True),
        dict(id="offline", transport="ssh", form="laptop", online=False),
        dict(id="never", transport="app", form="phone", online=None),
    ],
}


def route(event=None, *, settings=None, hhmm="12:00", state=STATE, **kwargs):
    return policy.route({**policy.DEFAULTS, **(settings or {})}, state, event or {},
                        now=datetime.fromisoformat("2026-01-01T" + hhmm), **kwargs)


@pytest.mark.parametrize("event,expected", [
    (dict(hook_event_name="PermissionRequest", priority="routine", message="Done"), "permission"),
    (dict(hook_event_name="Notification", notification_type="permission_prompt"), "permission"),
    (dict(hook_event_name="Notification", notification_type="idle_prompt"), "routine"),
    (dict(text="继续吗？"), "question"),
    (dict(last_assistant_message="¿Seguimos?"), "question"),
    (dict(text="Done."), "routine"),
    (dict(message="The permission check is done."), "reply"),
    (dict(message="Changed foo?bar in the tests."), "reply"),
])
def test_classify(event, expected):
    assert policy.classify(event) == expected


def test_event_text_fallback():
    assert policy.event_text(dict(message=[], text=" テスト ")) == "テスト"


def test_quiet_hours_re_evaluate_the_same_event_at_boundaries():
    settings = dict(quiet_hours={**NIGHT, "allow": ["reply"]})
    for time, reason in [("21:59", None), ("22:00", "quiet_hours"),
                         ("06:59", "quiet_hours"), ("07:00", None)]:
        result = route(dict(text="Done"), hhmm=time, settings=settings)
        assert result == dict(priority="routine", targets=[] if reason else ["desk"], reason=reason)
    assert route(dict(text="An update."), hhmm="23:00", settings=settings)["targets"] == ["desk"]


def test_first_matching_rule_uses_source_and_time():
    match = dict(agent="codex", origin="desk", priority="reply", source_form="desktop", time=NIGHT)
    rules = [dict(id="first", match=match, action=dict(speakers=["phone"])),
             dict(id="second", match={}, action=dict(hold=True))]
    event = {"_origin": "desk", "_source": "codex"}
    assert route(event, hhmm="01:00", settings=dict(rules=rules))["targets"] == ["phone"]
    assert route(event, hhmm="08:00", settings=dict(rules=rules))["reason"] == "rule_hold"


@pytest.mark.parametrize("event", [dict(text="進めますか？"), dict(hook_event_name="PermissionRequest")])
def test_urgent_obeys_mute_and_explicit_routes(event):
    rule = dict(id="one", match={}, action=dict(hold=True))
    settings = dict(quiet_hours=NIGHT, rules=[rule], speakers=["phone"])
    assert route(event, hhmm="23:00", settings=settings)["targets"] == ["phone"]
    rule["action"] = dict(speakers=["desk"])
    assert route(event, hhmm="23:00", settings=settings)["targets"] == ["desk"]
    assert route(event, state={**STATE, "muted": True}, settings=settings)["reason"] == "muted"


def test_follow_and_explicit_speakers_and_eligibility():
    assert route(follow="phone")["targets"] == ["desk"]
    settings = dict(follow_me=True)
    assert route(settings=settings, follow="phone")["targets"] == ["phone"]
    settings.update(speakers=["desk", "offline", "unknown", "phone", "never"])
    assert route(settings=settings, follow="phone")["targets"] == ["desk", "phone"]
    settings.update(headphones_only=True)
    assert route(settings=settings)["targets"] == ["phone"]
    assert route(settings=settings, headphones=["desk"])["targets"] == ["desk", "phone"]


def test_persistence_marker_and_recovery(tmp_path):
    marker = tmp_path / "policy-active"
    assert policy.load(tmp_path) == policy.DEFAULTS
    assert not policy.active(policy.update(tmp_path, dict(follow_grace_seconds=8)))
    assert not marker.exists()
    rule = dict(id="日本語", match={}, action=dict(hold=True))
    settings = policy.edit_rules(tmp_path, "add", rule)
    assert marker.exists()
    marker.unlink()
    assert policy.load(tmp_path) == settings
    assert marker.exists()
    assert "日本語" in (tmp_path / policy.FILE).read_text(encoding="utf8")
    with pytest.raises(ValueError):
        policy.edit_rules(tmp_path, "add", rule)
    assert policy.load(tmp_path) == settings
    policy.edit_rules(tmp_path, "remove", rule["id"])
    assert not marker.exists()


@pytest.mark.parametrize("patch", [
    [], {"unknown": True}, {"follow_me": 1}, {"speakers": [1]},
    {"speakers": ["muted"]}, {"speakers": ["desk", "desk"]},
    {"follow_grace_seconds": True}, {"follow_grace_seconds": -1},
    {"quiet_hours": dict(start="9:00", end="21:00")}, {"quiet_hours": {**NIGHT, "allow": [{}]}},
    {"rules": [dict(id="x", match=dict(tmie=NIGHT), action=dict(hold=True))]},
    {"rules": [dict(id="x", match={}, action=dict(hold=True, speakers=["desk"]))]},
    {"rules": [dict(id="x", match={}, action=dict(hold=1))]},
])
def test_invalid_patch_preserves_store(tmp_path, patch):
    saved = policy.update(tmp_path, dict(replay=True))
    with pytest.raises(ValueError):
        policy.update(tmp_path, patch)
    assert policy.load(tmp_path) == saved


def test_concurrent_rule_appends_preserve_both(tmp_path):
    rule = dict(match={}, action=dict(hold=True))
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda _: policy.edit_rules(tmp_path, "add", rule), range(2)))
    ids = [r["id"] for r in policy.load(tmp_path)["rules"]]
    assert len(set(ids)) == 2


def test_failed_activation_preserves_legacy_routing(tmp_path, monkeypatch):
    write = policy.store.write

    def fail_config(path, data):
        if path.name == policy.FILE:
            raise OSError("simulated disk failure")
        write(path, data)

    monkeypatch.setattr(policy.store, "write", fail_config)
    with pytest.raises(OSError):
        policy.update(tmp_path, dict(digest=True))
    assert not (tmp_path / "policy-active").exists()
    assert policy.load(tmp_path) == policy.DEFAULTS


def test_unavailable_reasons_distinguish_headphones_from_absent_devices():
    assert route(settings=dict(headphones_only=True))["reason"] == "headphones"
    assert route(settings=dict(speakers=["unknown", "offline"]))["reason"] == "offline"
