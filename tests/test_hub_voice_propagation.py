"""The hub's voice picker choice reaches the speaker that plays relayed speech.

Two real VoiceLibrary configurations stand in for the hub and the laptop. The
hub's restricted broker and legacy shell tail produce relay lines, the real relay
client hands them to the real speak.py enqueue, and a real Speaker resolves the job
against the laptop library and writes PCM to a fake device. No SSH, audio device,
network, service or live preference is touched.
"""
from collections import OrderedDict
from contextlib import nullcontext
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import time
from types import SimpleNamespace

import numpy as np
import pytest

import relay_broker
import voices
from hook import remote_relay as relay
from test_speaker_fakes import load_speaker, make_speaker

HERE = Path(__file__).resolve().parents[1]
NAMES = ("bella", "george", "emma", "owen", "nova", "iris", "finn")
DEVICE = "desk"
CHUNK = 160
AMPLITUDE = {name: round(0.13 + 0.11 * index, 2) for index, name in enumerate(NAMES)}


@pytest.fixture
def checkout(tmp_path):
    """A catalog of seven Pocket states, each with distinct bytes, shared by both machines."""
    folder = tmp_path / "checkout" / "voices"
    folder.mkdir(parents=True)
    shipped = json.loads((HERE / "voices" / "catalog.json").read_text(encoding="utf-8"))["voices"][0]
    rows = []
    for name in NAMES:
        data = name.encode()
        (folder / f"{name}.safetensors").write_bytes(data)
        row = {key: value for key, value in shipped.items() if key not in ("url", "filename")}
        rows.append(dict(row, id=name, name=name.title(), sha256=hashlib.sha256(data).hexdigest(),
                         size=len(data), gain_db=0))
    # An eighth voice the laptop has not downloaded. Speakers must never download for the hub.
    rows.append(dict(rows[0], id="ada", name="Ada", sha256="0" * 64, size=3,
                     url="https://example.invalid/ada.safetensors"))
    (folder / "catalog.json").write_text(json.dumps({"voices": rows}), encoding="utf-8")
    return tmp_path / "checkout"


@pytest.fixture
def hub(tmp_path, checkout):
    lib = voices.VoiceLibrary(tmp_path / "hub" / ".voice-spool", checkout=checkout, cache=tmp_path / "hub-cache")
    lib.root.mkdir(parents=True)
    (lib.root / "speaker").write_bytes(b"desk\n")
    (lib.root / "events.jsonl").touch()
    return lib


@pytest.fixture
def laptop(tmp_path, checkout):
    lib = voices.VoiceLibrary(tmp_path / "laptop" / ".hearwire", checkout=checkout, cache=tmp_path / "laptop-cache")
    lib.select("bella")
    return lib


@pytest.fixture
def configured(tmp_path, monkeypatch):
    settings = {"hub_locked_down": True, "device_name": "Desk", "device_form": "desktop"}
    monkeypatch.setattr(relay.routing, "ROOT", tmp_path / "laptop-checkout")
    monkeypatch.setattr(relay.routing, "settings", settings)
    monkeypatch.setattr(relay.routing, "host", "hub")
    monkeypatch.setattr(relay.routing, "device", DEVICE)
    monkeypatch.setattr(relay, "HOST", "hub")
    monkeypatch.setattr(relay, "ME", DEVICE)
    monkeypatch.setattr(relay, "LOG", str(tmp_path / "relay.log"))
    monkeypatch.setattr(relay.decide, "__defaults__", (DEVICE, relay.MODE))   # bound at import
    monkeypatch.delenv(voices.HUB_VOICES_ENV, raising=False)
    (tmp_path / "laptop-checkout").mkdir()
    return settings


def stop(text, source="claude", **extra):
    return dict(hook_event_name="Stop", session_id="s-" + source, last_assistant_message=text,
                _source=source, _origin=DEVICE, _spooled_at=time.time(), **extra)


def broker_lines(root, records, monkeypatch):
    """Run the restricted broker's tail loop over appended records; return its stdout lines."""
    stream = relay_broker.Follower(root / "events.jsonl")
    with (root / "events.jsonl").open("a", encoding="utf-8") as f:
        for record in records:
            f.write(json.dumps(record) + "\n")
    out, polls = [], iter([False, False, True])
    monkeypatch.setattr(relay_broker, "disconnected", lambda: next(polls))
    monkeypatch.setattr(relay_broker, "emit", lambda target, line: out.append(line) if target is sys.stdout else None)
    try:
        relay_broker._tail(root, DEVICE, True, stream, None)
    finally:
        stream.close()
    return out


def relayed(lines, monkeypatch):
    """Feed relay lines through the real relay client. Return (event, env) per hook it starts.

    The event carries the source the started hook gives it (codex.py marks Codex)."""
    started = []

    def run(argv, **opts):
        if argv[-1] != "hearwire-relay-v1 register":
            event = json.loads(opts["input"])
            if Path(argv[1]).name == "codex.py":
                event["_source"] = "codex"
            started.append((event, opts["env"]))
        return SimpleNamespace(returncode=0, stdout=b'{"ok":true}')

    def wait(timeout=None):
        return 0

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(subprocess, "Popen", lambda argv, **kw: nullcontext(
        SimpleNamespace(stdout=iter(lines), stdin=io.StringIO(), stderr=[], wait=wait)))
    assert relay.relay_once() == 0
    return started


@pytest.fixture
def speak_module(tmp_path, monkeypatch, configured):
    monkeypatch.delenv("T3CODE_THREAD_ID", raising=False)
    monkeypatch.setenv("T3CODE_HOME", str(tmp_path / "t3"))
    spec = importlib.util.spec_from_file_location("speak_voice_test", HERE / "hook" / "speak.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "SPOOL", str(tmp_path / "laptop-spool"))
    monkeypatch.setattr(module, "STATE", str(tmp_path / "laptop-state"))
    monkeypatch.setattr(module, "_ensure_speaker", lambda: None)
    monkeypatch.setattr(module.routing, "settings", {**module.routing.settings, "language": "en"})
    monkeypatch.setattr(module.routing, "host", "hub")
    return module


def spool_job(speak_module, event, env, monkeypatch):
    """What the relayed hook writes to the laptop spool for this event."""
    for key in ("HEARWIRE_FROM_RELAY", voices.HUB_VOICES_ENV):
        if key in env:
            monkeypatch.setenv(key, env[key])
        else:
            monkeypatch.delenv(key, raising=False)
    shutil.rmtree(speak_module.SPOOL, ignore_errors=True)
    who = speak_module.ident(event, event.get("_source", "claude"))
    # English lines: the Pocket voices are English and a language pack would bypass them.
    speak_module.enqueue(event["last_assistant_message"], who=who, start_speaker=False, language="en")
    [name] = os.listdir(speak_module.SPOOL)
    return json.loads(Path(speak_module.SPOOL, name).read_text(encoding="utf-8"))


class Pocket:
    """Synthesis double: every state renders its own constant amplitude."""

    def get_state_for_audio_prompt(self, path):
        return Path(path).read_bytes().decode()

    def generate_audio_stream(self, state, text):
        yield np.full(CHUNK, AMPLITUDE[state], np.float32)


@pytest.fixture
def speaker(tmp_path, monkeypatch, laptop):
    module = load_speaker(tmp_path / "speaker", monkeypatch)
    engine = make_speaker(module, config={"switch_name_agent_voice": True})
    del engine._synth_stream
    engine.engine = "pocket"
    engine.pocket = Pocket()
    engine.pocket_gain = 1
    engine.pocket_state = "legacy"
    engine.voice_library = laptop
    engine._states = OrderedDict()
    return engine


def heard(engine, job):
    """The voices whose PCM reached the output device for one job."""
    engine.sd.writes.clear()
    engine.speak(dict(job, session=job.get("session") or "s"))
    # Synthesized chunks only: the thread-change cue is a longer, different signal.
    found = {round(float(np.max(np.abs(chunk))), 2) for chunk in engine.sd.writes if len(chunk) == CHUNK}
    return {name for name, level in AMPLITUDE.items() if level in found}


def end_to_end(hub, records, monkeypatch, speak_module, speaker):
    lines = broker_lines(hub.root, records, monkeypatch)
    started = relayed(lines, monkeypatch)
    jobs = [spool_job(speak_module, event, env, monkeypatch) for event, env in started]
    return lines, jobs, [heard(speaker, job) for job in jobs]


def test_hub_default_and_agent_override_reach_the_laptop_speaker(
        hub, laptop, configured, monkeypatch, speak_module, speaker):
    hub.select("george")
    hub.select("owen", agent="codex")
    assert laptop.resolve({"source": "claude"}) == "bella"   # the defect: local preferences differ

    lines, jobs, voices_heard = end_to_end(
        hub, [stop("Claude done."), stop("Codex done.", "codex")], monkeypatch, speak_module, speaker)

    assert [line.split(" ", 1)[0] for line in lines] == ["hearwire-voices", DEVICE] * 2
    assert [job["hub_voices"] for job in jobs] == [{"default": "george", "agents": {"codex": "owen"}}] * 2
    assert voices_heard == [{"george"}, {"owen"}]
    # The laptop's own preference file is untouched.
    assert laptop.snapshot()["default"] == "bella" and laptop.snapshot()["agents"] == {}


def test_hot_change_and_cleared_override_apply_to_the_next_line(
        hub, laptop, configured, monkeypatch, speak_module, speaker):
    hub.select("george")
    hub.select("owen", agent="codex")
    *_, before = end_to_end(hub, [stop("One.", "codex")], monkeypatch, speak_module, speaker)
    hub.select("emma")
    hub.select("default", agent="codex")
    *_, after = end_to_end(hub, [stop("Two.", "codex"), stop("Three.")], monkeypatch, speak_module, speaker)
    assert before == [{"owen"}]
    assert after == [{"emma"}, {"emma"}]


def test_restart_and_reconnect_need_no_cached_state(
        hub, laptop, configured, monkeypatch, speak_module, speaker):
    hub.select("nova")
    *_, first = end_to_end(hub, [stop("Before restart.")], monkeypatch, speak_module, speaker)
    # A new connection after a relay restart, with a choice made while the relay was down.
    hub.select("iris")
    *_, second = end_to_end(hub, [stop("After restart.")], monkeypatch, speak_module, speaker)
    assert first == [{"nova"}] and second == [{"iris"}]


def test_hub_without_a_choice_and_old_broker_keep_local_preferences(
        hub, laptop, configured, monkeypatch, speak_module, speaker):
    laptop.select("finn")
    # Hub has never stored a choice: no voice line, the laptop keeps its own.
    lines, jobs, result = end_to_end(hub, [stop("No hub choice.")], monkeypatch, speak_module, speaker)
    assert [line.split(" ", 1)[0] for line in lines] == [DEVICE]
    assert "hub_voices" not in jobs[0] and result == [{"finn"}]
    # An old broker emits event lines only.
    hub.select("george")
    old = [relay_broker.event_line(hub.root, DEVICE, stop("Old broker."))]
    started = relayed(old, monkeypatch)
    job = spool_job(speak_module, *started[0], monkeypatch)
    assert voices.HUB_VOICES_ENV not in started[0][1]
    assert "hub_voices" not in job and heard(speaker, job) == {"finn"}


def test_old_relay_client_drops_the_new_voice_line(hub, configured):
    hub.select("george")
    voice_line = relay_broker.voice_line(hub.root)
    assert voice_line.startswith("hearwire-voices ")
    # The decision code older clients run treats the prefix as a different owner.
    assert relay.decide(voice_line, time.time())[0] is None


def test_only_the_hub_line_sets_the_voice(hub, laptop, configured, monkeypatch, speak_module, speaker):
    laptop.select("finn")
    # A peer cannot choose the voice by stamping the field into its own event.
    forged = stop("Forged.", hub_voices={"default": "george", "agents": {}},
                  _hub_voices={"default": "george", "agents": {}})
    monkeypatch.setenv(voices.HUB_VOICES_ENV, '{"default":"george","agents":{}}')  # stale relay env
    started = relayed([relay_broker.event_line(hub.root, DEVICE, forged)], monkeypatch)
    assert voices.HUB_VOICES_ENV not in started[0][1]
    job = spool_job(speak_module, *started[0], monkeypatch)
    assert "hub_voices" not in job and heard(speaker, job) == {"finn"}
    # A voice line applies to the next line only, even when that line is dropped.
    hub.select("george")
    dropped = relay_broker.voice_line(hub.root) + "\n" + DEVICE + " " + json.dumps(dict(stop("x"), _spooled_at=1))
    started = relayed([*dropped.splitlines(), relay_broker.event_line(hub.root, DEVICE, stop("Later."))], monkeypatch)
    assert len(started) == 1 and voices.HUB_VOICES_ENV not in started[0][1]


def test_unavailable_or_unknown_hub_voices_fall_back_without_downloads(laptop, monkeypatch):
    laptop.select("finn")
    monkeypatch.setattr(voices, "_open_asset", lambda *a: pytest.fail("speaker downloaded a hub voice"))
    shared = {"default": "ada", "agents": {"codex": "george", "gemini": "ada"}}
    assert laptop.resolve({"source": "codex", "hub_voices": shared}) == "george"
    assert laptop.resolve({"source": "gemini", "hub_voices": shared}) == "finn"   # not downloaded here
    assert laptop.resolve({"source": "claude", "hub_voices": dict(shared, default="iris")}) == "iris"
    assert laptop.resolve({"hub_voices": {"default": "nobody", "agents": {}}}) == "finn"
    for bad in ({"default": "../george", "agents": {}}, {"default": "george"}, "not json", 7,
                {"default": "george", "agents": {"x": "C:/state.safetensors"}},
                {"default": "george", "agents": {f"a{i}": "owen" for i in range(65)}}):
        assert laptop.resolve({"hub_voices": bad}) == "finn"
    job = {"source": "codex", "hub_voices": shared}
    assert laptop.resolve(job, announcement=True, announce_agent=False) == "bella"
    assert not (laptop.cache / "ada.safetensors").exists()


def test_legacy_shell_tail_sends_the_hub_choice(hub, tmp_path, monkeypatch):
    shell_name = "sh"
    if os.name == "nt":
        shell = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Git/usr/bin/sh.exe"
        if not shell.is_file():
            pytest.skip("Git for Windows sh is unavailable")
    else:
        shell = shutil.which(shell_name)
        if not shell:
            pytest.skip("sh is unavailable")
    monkeypatch.setattr(relay.routing, "directory", hub.root.as_posix())
    monkeypatch.setattr(relay.routing, "device", DEVICE)
    spec = importlib.util.spec_from_file_location("relay_tail_test", HERE / "hook" / "remote_relay.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    tail = module.TAIL
    setup = 'tail() { [ "$*" = "-n 0 -F events.jsonl" ] && cat; }; sleep() { exec sleep "$@"; }; '
    env = dict(os.environ, HOME=tmp_path.as_posix())
    if os.name == "nt":
        env["PATH"] = str(Path(shell).parent) + os.pathsep + env["PATH"]
    record = json.dumps(stop("Legacy.")).encode()

    def run():
        result = subprocess.run([str(shell), "-c", setup + tail], input=record + b"\n",
                                capture_output=True, timeout=20, env=env)
        assert result.returncode == 0, result.stderr
        return result.stdout.decode().splitlines()

    assert run() == [DEVICE + " " + record.decode()]
    hub.select("george")
    hub.select("owen", agent="codex")
    voice, event = run()
    assert voice.startswith("hearwire-voices ") and event == DEVICE + " " + record.decode()
    assert json.loads(relay.hub_voice_choice(voice)) == {"default": "george", "agents": {"codex": "owen"}}


def test_summary_tail_keeps_the_hub_choice(speak_module, monkeypatch):
    """A long reply's summary is enqueued later by a detached child of the relayed hook."""
    monkeypatch.setenv("HEARWIRE_FROM_RELAY", "1")
    monkeypatch.setenv(voices.HUB_VOICES_ENV, '{"default":"george","agents":{"codex":"owen"}}')
    launched = []
    monkeypatch.setattr(speak_module.subprocess, "Popen", lambda argv, **kw: launched.append(kw["env"]))
    speak_module.detach([sys.executable, "-c", "pass"])
    [env] = launched
    assert env[voices.HUB_VOICES_ENV] == '{"default":"george","agents":{"codex":"owen"}}'
    # In that child, enqueue stamps the same choice.
    for key in ("HEARWIRE_FROM_RELAY", voices.HUB_VOICES_ENV):
        monkeypatch.setenv(key, env[key])
    speak_module.enqueue("The rest, summarized.", who={"source": "codex"}, start_speaker=False, language="en")
    [name] = os.listdir(speak_module.SPOOL)
    job = json.loads(Path(speak_module.SPOOL, name).read_text(encoding="utf-8"))
    assert job["hub_voices"] == {"default": "george", "agents": {"codex": "owen"}}
    # Outside a relayed hook the variable is ignored.
    monkeypatch.delenv("HEARWIRE_FROM_RELAY")
    assert speak_module._hub_voices() is None


# --- The direct owner: the hub answers "speak it yourself" and the laptop speaks without a relay.

import desktop_policy
import relay_client
import relay_writes
from test_desktop_policy import progress as policy_progress

REAL_RUN = subprocess.run
REAL_POPEN = subprocess.Popen


def posix_shell():
    if os.name == "nt":
        shell = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Git/usr/bin/sh.exe"
        return str(shell) if shell.is_file() else None
    return shutil.which("sh")


@pytest.fixture
def direct(hub, laptop, speak_module, monkeypatch, tmp_path, ssh_python):
    """The laptop's own hook, as the deferred child runs it, against the hub over either transport.

    The restricted transport runs the real relay_writes forward. The legacy one runs the real
    unrestricted admission command in a POSIX shell inside the hub directory. No SSH is started."""
    monkeypatch.setattr(speak_module, "FORWARD_HOST", "hub")
    monkeypatch.setattr(speak_module, "FORWARD_ME", DEVICE)
    monkeypatch.setenv(speak_module.DEFER_ENV, "1")
    monkeypatch.setattr(speak_module, "LOG", str(tmp_path / "hook.log"))
    for key in ("HEARWIRE_FROM_RELAY", voices.HUB_VOICES_ENV, "HEARWIRE_DIR"):
        monkeypatch.delenv(key, raising=False)
    calls = []
    real_forward = speak_module.forward_if_owned_elsewhere

    def forward(event, source=None, *, legacy=False, playback=True, hub_answer=None):
        monkeypatch.setitem(speak_module.routing.settings, "hub_locked_down", not legacy)
        monkeypatch.setattr("desktop_control.supports_playback_id", lambda *args: playback)

        def run(argv, *, input, **kw):
            if not legacy:
                answer = relay_writes.dispatch(hub.root, DEVICE, "forward", json.loads(input))
                answer = answer if hub_answer is None else hub_answer(answer)
                calls.append(answer)
                return subprocess.CompletedProcess(argv, 0, json.dumps(answer).encode(), b"")
            shell = posix_shell()
            if shell is None:
                pytest.skip("POSIX shell unavailable")
            command = argv[-1].replace("cd " + speak_module.routing.directory + " ",
                                       "cd " + shlex.quote(hub.root.as_posix()) + " ", 1)
            env = dict(os.environ, PATH=str(Path(shell).parent) + os.pathsep + os.environ["PATH"])
            result = REAL_RUN([shell, "-c", command], input=input, capture_output=True, encoding="utf-8",
                              timeout=20, env=env)
            calls.append(result)
            return hub_answer(result) if hub_answer else result

        monkeypatch.setattr(subprocess, "run", run)
        try:
            if source:
                return real_forward(event, source=source)
            return real_forward(event)
        finally:
            monkeypatch.setattr(subprocess, "run", REAL_RUN)

    forward.calls = calls
    return forward


def hook_stop(text, source="claude", **extra):
    """A Stop payload as the agent hands it to the laptop's hook: no hub fields."""
    return dict(hook_event_name="Stop", session_id="s-" + source, last_assistant_message=text, **extra)


@pytest.mark.parametrize('selected,transport,kind', [('second', 'ssh', 'DesktopReply'),
                                                   ('phone', 'app', 'AppReply'),
                                                   ('muted', None, 'CaptionReply')])
@pytest.mark.parametrize('lose_answer', [False, True])
def test_unrestricted_reply_admission(hub, direct, speak_module, selected, transport, kind, lose_answer):
    root = hub.root
    (root / '.bound-hub-v1').touch()
    if transport == 'ssh':
        (root / 'bound-followers-v1').mkdir()
        (root / 'bound-followers-v1' / selected).touch()
    (root / 'speaker').write_bytes(selected.encode())
    if transport:
        (root / 'devices.json').write_text(json.dumps([dict(id=selected, transport=transport)]))
    text = 'Disposable private reply. $HOME \n Unicode é.'
    event = hook_stop(text)
    events = root / 'events.jsonl'
    partial = b'{"hook_event_name":"Stop","last_assistant_message":"discard this"}'
    # Start the follower BEFORE the partial write, so it holds otherwise valid JSON.
    follower = relay_broker.Follower(events)
    try:
        events.write_bytes(partial)
        assert follower.read() == [] and follower.pending == partial

        def answer(result):
            assert result.returncode == 0, result.stderr
            assert text not in result.args[-1] and 'Disposable private reply' not in result.args[-1]
            if lose_answer:
                raise subprocess.TimeoutExpired('fixture ssh', 6)
            return result

        assert direct(event, legacy=True, hub_answer=answer) is True
        assert len(direct.calls) == 1 and not spoken_jobs(speak_module)
        fragment, admitted = follower.read()
    finally:
        follower.close()
    with pytest.raises(ValueError):
        json.loads(fragment)
    record = json.loads(admitted)
    assert (record['hook_event_name'], record['to']) == (kind, selected)
    assert record['speech']['last_assistant_message'] == text
    assert bool(relay_broker.event_line(root, selected, record)) == (transport == 'ssh')
    (root / 'speaker').write_bytes(b'replacement')
    assert relay_broker.event_line(root, 'replacement', record) is None
    assert relay.decide('replacement ' + admitted.decode(), time.time(), me='replacement')[0] is None


def spoken_jobs(speak_module):
    folder = Path(speak_module.SPOOL)
    if not folder.is_dir():
        return []
    return [json.loads(path.read_text(encoding="utf-8")) for path in sorted(folder.glob("*.json"))]


def speak_final_locally(speak_module, direct, text, source="claude", **opts):
    """What speak.py and codex.py do: forward, then speak the final reply when the hub answers local."""
    shutil.rmtree(speak_module.SPOOL, ignore_errors=True)
    event = hook_stop(text, source)
    assert direct(event, "codex" if source == "codex" else None, **opts) is False
    speak_module._speak_final(event, source)
    [job] = spoken_jobs(speak_module)
    return job


@pytest.mark.parametrize("legacy", [True, False], ids=["legacy-shell", "restricted"])
def test_direct_owner_final_speaks_in_the_hub_choice(hub, laptop, direct, speak_module, speaker, legacy):
    laptop.select("finn")
    laptop_before = laptop.settings.read_bytes()
    hub.select("george")
    hub.select("owen", agent="codex")
    hub_before = hub.settings.read_bytes()

    claude = speak_final_locally(speak_module, direct, "Claude done.", legacy=legacy)
    codex = speak_final_locally(speak_module, direct, "Codex done.", "codex", legacy=legacy)

    if legacy:
        assert [r.stdout for r in direct.calls] == [":local-offer"] * 2
    shared = {"default": "george", "agents": {"codex": "owen"}}
    assert claude["hub_voices"] == shared and codex["hub_voices"] == shared
    assert heard(speaker, claude) == {"george"} and heard(speaker, codex) == {"owen"}
    # Neither machine's picker file changes: the choice rides on the job only.
    assert laptop.settings.read_bytes() == laptop_before and hub.settings.read_bytes() == hub_before
    # The hub took no speech for another speaker.
    assert '"hook_event_name":"Stop"' not in (hub.root / "events.jsonl").read_text().replace(" ", "")


@pytest.mark.parametrize("legacy", [True, False], ids=["legacy-shell", "restricted"])
def test_direct_owner_say_without_an_offer_gets_the_hub_choice(
        hub, laptop, direct, speak_module, speaker, monkeypatch, legacy):
    """hearwire say with no playback id: the legacy forwarder answers by exit status alone."""
    import hearwire

    laptop.select("finn")
    hub.select("iris")
    monkeypatch.setattr(hearwire, "speak", speak_module)
    monkeypatch.setattr(speak_module, "forward_if_owned_elsewhere",
                        lambda event: direct(event, legacy=legacy, playback=False))
    shutil.rmtree(speak_module.SPOOL, ignore_errors=True)
    hearwire.deliver(dict(version=1, text="Build finished.", agent="gemini", language="en"))
    [job] = spoken_jobs(speak_module)
    if legacy:
        # POSIX pipes give the forwarder an empty offer line: it answers by exit status. A Windows
        # text-mode pipe sends a bare CR for that line, and the forwarder answers :local-offer.
        answer = direct.calls[-1]
        assert (answer.returncode, answer.stdout) in ((3, ""), (0, ":local-offer"))
        assert "hearwire-voices " in answer.stderr
    assert job["hub_voices"] == {"default": "iris", "agents": {}} and heard(speaker, job) == {"iris"}
    # say --here never asks the hub and keeps local preferences, even after a hub answer.
    shutil.rmtree(speak_module.SPOOL, ignore_errors=True)
    hearwire.deliver(dict(version=1, text="Local only.", agent="gemini", language="en"), here=True)
    [job] = spoken_jobs(speak_module)
    assert "hub_voices" not in job and heard(speaker, job) == {"finn"}


@pytest.mark.parametrize("legacy", [True, False], ids=["legacy-shell", "restricted"])
def test_direct_owner_with_no_hub_choice_or_an_old_hub_keeps_local_preferences(
        hub, laptop, direct, speak_module, speaker, legacy):
    laptop.select("finn")
    # The hub never stored a choice.
    job = speak_final_locally(speak_module, direct, "The hub has not chosen a voice yet.", legacy=legacy)
    assert "hub_voices" not in job and heard(speaker, job) == {"finn"}
    hub.select("george")
    if not legacy:
        def old(answer):
            assert answer == {"ok": True, "handled": False, "voices": {"default": "george", "agents": {}}}
            return {"ok": True, "handled": False}   # an older restricted hub
        job = speak_final_locally(speak_module, direct, "This hub is an older release.", hub_answer=old)
        assert "hub_voices" not in job and heard(speaker, job) == {"finn"}
    # A hub choice from one event never leaks into the next.
    assert "hub_voices" in speak_final_locally(speak_module, direct, "The hub chose this voice.", legacy=legacy)
    hub.settings.unlink()
    job = speak_final_locally(speak_module, direct, "The hub cleared its choice.", legacy=legacy)
    assert "hub_voices" not in job and heard(speaker, job) == {"finn"}


def test_old_relay_client_ignores_the_new_forward_field(hub, monkeypatch):
    """A laptop that predates the field reads only "handled" and still speaks the line itself."""
    hub.select("george")
    event = dict(version=1, text="Hello.", _origin=DEVICE, _spooled_at=time.time())
    answer = relay_writes.dispatch(hub.root, DEVICE, "forward", dict(event=event, session=None))
    assert answer == {"ok": True, "handled": False, "voices": {"default": "george", "agents": {}}}
    monkeypatch.setattr(relay_client, "request", lambda *a, **kw: answer)
    config = SimpleNamespace(host="hub", settings={}, directory="spool")
    assert relay_client.reserve_speech(config, DEVICE, event, "", lambda _: None) is False


@pytest.mark.parametrize("legacy", [True, False], ids=["legacy-shell", "restricted"])
def test_direct_owner_never_trusts_a_source_supplied_choice(
        hub, laptop, direct, speak_module, speaker, monkeypatch, legacy):
    laptop.select("finn")
    forged = {"default": "george", "agents": {"claude": "george"}}
    # The agent's environment and payload both try to pick the voice. The hub has no choice.
    monkeypatch.setenv(voices.HUB_VOICES_ENV, json.dumps(forged))
    shutil.rmtree(speak_module.SPOOL, ignore_errors=True)
    event = hook_stop("Forged.", hub_voices=forged, _hub_voices=forged)
    assert direct(event, legacy=legacy) is False
    speak_module._speak_final(event, "claude")
    [job] = spoken_jobs(speak_module)
    assert "hub_voices" not in job and heard(speaker, job) == {"finn"}
    if not legacy:
        assert "voices" not in direct.calls[-1]
        # A malformed hub answer is ignored, not trusted in part.
        bad = {"default": "../george", "agents": {}}
        job = speak_final_locally(speak_module, direct, "Bad answer.",
                                  hub_answer=lambda answer: dict(answer, voices=bad))
        assert "hub_voices" not in job and heard(speaker, job) == {"finn"}


def test_a_choice_on_a_handled_answer_is_ignored(hub, direct, speak_module):
    """Only the direct-owner answer carries a choice for local speech."""
    choice = {"default": "george", "agents": {}}
    answer = {"ok": True, "handled": True, "voices": choice}
    assert direct(hook_stop("Elsewhere."), hub_answer=lambda _: answer) is True
    assert speak_module._hub_voices() is None


@pytest.mark.parametrize("answer", [(3, ""), (0, ":local-offer")], ids=["exit-status", "windows-pipe"])
def test_legacy_owner_answer_without_an_offer_is_spoken_here(direct, speak_module, monkeypatch, answer):
    """Both legacy owner answers to an offerless line mean speak here, in the hub's choice."""
    monkeypatch.setitem(speak_module.routing.settings, "hub_locked_down", False)
    monkeypatch.setattr("desktop_control.supports_playback_id", lambda *args: False)
    sent = []

    def run(argv, *, input, **kw):
        sent.append(input)
        return subprocess.CompletedProcess(argv, answer[0], answer[1],
                                           'hearwire-state 0 0 1\nhearwire-voices {"default":"iris","agents":{}}\n')

    monkeypatch.setattr(subprocess, "run", run)
    assert speak_module.forward_if_owned_elsewhere(dict(version=1, text="Build finished.")) is False
    assert sent[0].endswith("\n\n")   # no offer line content was sent
    assert speak_module._hub_voices() == {"default": "iris", "agents": {}}


def test_legacy_forwarder_needs_exactly_one_voice_line(speak_module):
    reply = SimpleNamespace(stderr='hearwire-state 0 0 1\nhearwire-voices {"a":1}\r\n')
    assert speak_module._legacy_hub_voices(reply) == '{"a":1}'
    assert speak_module._legacy_hub_voices(SimpleNamespace(stderr="hearwire-voices {}\nhearwire-voices {}\n")) is None
    assert speak_module._legacy_hub_voices(SimpleNamespace(stderr="")) is None


@pytest.mark.parametrize("legacy", [True, False], ids=["legacy-shell", "restricted"])
def test_direct_owner_summary_tail_keeps_the_hub_choice(
        hub, laptop, direct, speak_module, speaker, monkeypatch, legacy):
    """A long final reply's summary is enqueued later by a detached child of the direct hook."""
    laptop.select("finn")
    hub.select("george")
    hub.select("owen", agent="codex")
    monkeypatch.setattr(speak_module.summary_backend, "permitted", lambda *a, **kw: True)
    monkeypatch.setattr(speak_module, "request_summary", lambda *a, **kw: "Short summary.")
    launched = []
    monkeypatch.setattr(speak_module, "detach", lambda argv, **env: launched.append(argv))
    shutil.rmtree(speak_module.SPOOL, ignore_errors=True)
    long_reply = "First part is said here. " * 30 + "\n\n" + "More detail follows in this part. " * 60
    event = hook_stop(long_reply, "codex")
    assert direct(event, "codex", legacy=legacy) is False
    speak_module._speak_final(event, "codex")
    [argv] = launched
    # The child is a fresh process: no in-process choice, and an inherited variable is not trusted.
    speak_module._set_direct_hub_voices(None)
    monkeypatch.setenv(voices.HUB_VOICES_ENV, '{"default":"nova","agents":{}}')
    speak_module.summarize(argv[-1])
    head, tail = spoken_jobs(speak_module)
    assert head["hub_voices"] == tail["hub_voices"] == {"default": "george", "agents": {"codex": "owen"}}
    assert heard(speaker, head) == heard(speaker, tail) == {"owen"}


@pytest.mark.parametrize("legacy", [True, False], ids=["legacy-shell", "restricted"])
def test_direct_owner_progress_and_final_share_the_hub_voice(
        hub, laptop, configured, direct, speak_module, speaker, monkeypatch, legacy):
    """The hub relays progress to its selected speaker; that speaker's own final is spoken directly."""
    import hearwire

    laptop.select("finn")
    hub.select("george")
    now = time.time()
    record = dict(policy_progress(), targets=[DEVICE], _spooled_at=now, headphones_only=False)
    record["speech"].update(_progress_until=now + 12, _origin=DEVICE)
    lines = broker_lines(hub.root, [record], monkeypatch)
    assert [line.split(" ", 1)[0] for line in lines] == ["hearwire-voices", DEVICE]
    [(event, env)] = relayed(lines, monkeypatch)
    monkeypatch.setattr(subprocess, "Popen", REAL_POPEN)
    assert "_progress_key" in event and json.loads(env[voices.HUB_VOICES_ENV])["default"] == "george"
    # The relayed hearwire.py event, in the environment the relay gave it.
    monkeypatch.setattr(hearwire, "speak", speak_module)
    for key in ("HEARWIRE_FROM_RELAY", voices.HUB_VOICES_ENV):
        monkeypatch.setenv(key, env[key])
    shutil.rmtree(speak_module.SPOOL, ignore_errors=True)
    hearwire.deliver(dict(event, language="en"))
    [progress_job] = spoken_jobs(speak_module)
    assert "_progress_key" in progress_job and progress_job["hub_voices"] == {"default": "george", "agents": {}}
    # The relay holds this lease while it stays connected.
    speaker_spool = type(speaker).speak.__globals__["SPOOL"]
    Path(speaker_spool, desktop_policy.LINK_PREFIX + progress_job["_progress_link"]).touch()
    for key in ("HEARWIRE_FROM_RELAY", voices.HUB_VOICES_ENV):
        monkeypatch.delenv(key)
    final = speak_final_locally(speak_module, direct, "All done.", legacy=legacy)
    assert heard(speaker, progress_job) == heard(speaker, final) == {"george"}
