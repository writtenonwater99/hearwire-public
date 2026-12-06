"""Headless renderer for events selected by the hub's local spool follower."""
if __name__ == "__main__":  # run by path from core/: hook/ and desktop/ live at the checkout root
    import sys as _sys
    from os.path import abspath as _abspath, dirname as _dirname
    if _dirname(_dirname(_abspath(__file__))) not in _sys.path:
        _sys.path.insert(1, _dirname(_dirname(_abspath(__file__))))
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import io
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
import wave

import numpy as np

import hub_store
import privacy
import speaker
from language import language_budget
from language_tts import job_language

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "hook"))
import remote_relay
import routing


class MonoPCM:
    def __init__(self, output):
        self.output = output

    def write(self, samples):
        if samples.ndim == 2:
            samples = samples.mean(axis=1)
        self.output.write(samples.astype("<f4", copy=False).tobytes())


LOUDNORM = "loudnorm=I=-16:TP=-1.5:LRA=11"


def renderer_run(command, **options):
    if os.name == "nt" and routing.hub_speaker(routing.settings):
        options["creationflags"] = subprocess.CREATE_NO_WINDOW
    return subprocess.run(command, **options)


def group_filter(command, pcm):
    # Measure the opener once. Use the same linear pass on all parts, with
    # a downstream limiter for a later syllable louder than the opener.
    result = renderer_run([*command, "-af", LOUDNORM + ":print_format=json", "-f", "null", "-"],
                            input=pcm, capture_output=True, check=True)
    stats = json.loads(result.stderr[result.stderr.rindex(b"{"):result.stderr.rindex(b"}") + 1])
    level = float(stats["input_i"])
    peak = float(stats["input_tp"])
    # Short or silent openers can fall below the integration gate.
    gain = min(20, -16 - level if math.isfinite(level) else 0, -1.5 - peak)
    # Linear loudnorm uses target I minus reference I as its fixed gain.
    # Reference values satisfy the linear-mode LRA and true-peak checks.
    return (LOUDNORM + f":linear=true:measured_I={-16 - gain}:measured_TP=-60"
            ":measured_LRA=1:measured_thresh=-50,alimiter=limit=0.8414:level=false:latency=true")


def ffmpeg_path(*, path=None):
    local = Path.home() / ".local/bin" / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
    executable = local.name if os.name == "nt" and routing.hub_speaker(routing.settings) else "ffmpeg"
    found = shutil.which(executable) if path is None else shutil.which(executable, path=path)
    return found or (str(local) if local.is_file() else None)


def render(engine, job, destination, audio_filter, *, preview_voice=None, strict_preview=True):
    wav_preview = preview_voice is not None and destination.suffix.lower() == ".wav"
    temp = destination.with_suffix(".tmp.wav" if wav_preview else ".tmp.m4a")
    session = engine.last_session
    pcm = io.BytesIO()
    engine.stream = MonoPCM(pcm)
    try:
        if preview_voice is None and speaker.wants_announce(job, session):
            engine._announce(job, *engine._switch_audio_safe(job))
            engine.last_session = job["session"]
        tone = speaker.Tone(engine.tone_sos, engine.c.get("output_gain_db", 0.0))
        voiced = False
        voice = engine._job_voice(job) if preview_voice is None else preview_voice
        lang = "en" if preview_voice is not None else job_language(job, engine.c)
        with closing(engine._synth_piece(job["text"], voice=voice, strict=preview_voice is not None and strict_preview,
                                         lang=lang)) as chunks:
            for samples in chunks:
                engine._write(tone(samples))
                voiced |= len(samples) > 0
        if not voiced:
            raise RuntimeError("synthesis returned no audio")
        engine._write(tone(engine.pause))
        data = pcm.getvalue()
        if wav_preview:
            samples = np.frombuffer(data, dtype="<f4")
            pcm16 = np.clip(samples * 32768, -32768, 32767).astype("<i2")
            with wave.open(str(temp), "wb") as output:
                output.setparams((1, 2, speaker.SR, 0, "NONE", "not compressed"))
                output.writeframes(pcm16.tobytes())
        else:
            command = [ffmpeg_path() or "ffmpeg", "-nostdin", "-hide_banner", "-nostats", "-y",
                       "-f", "f32le", "-ar", str(speaker.SR), "-ac", "1", "-i", "pipe:0"]
            if audio_filter is None:
                if job.get("_progress_kind") == "opening":
                    audio_filter = getattr(engine, "_last_phone_filter", None) or "alimiter=limit=0.8414:level=false:latency=true"
                else:
                    audio_filter = group_filter(command, data)
                    engine._last_phone_filter = audio_filter
            renderer_run([*command, "-loglevel", "error", "-af", audio_filter, "-c:a", "aac",
                            "-ar", "24000", "-ac", "1", str(temp)], input=data, check=True)
        os.replace(temp, destination)
        return audio_filter
    except Exception:
        engine.last_session = session
        raise
    finally:
        engine.stream = None
        temp.unlink(missing_ok=True)


_preview_lock = threading.Lock()
_preview_engine = None
_builtin_preview_engine = None
PREVIEW_TEXT = "Your build is ready. All the tests passed."


def render_voice_preview(library, name, destination):
    """Render the named installed voice to WAV or M4A, raising on synthesis failure."""
    global _preview_engine
    with _preview_lock:
        if _preview_engine is None or _preview_engine.voice_library is not library:
            _preview_engine = speaker.Speaker(headless=True, voice_library=library, preview_only=True)
        render(_preview_engine, {"text": PREVIEW_TEXT},
               Path(destination), None, preview_voice=name)


def render_builtin_voice_preview(library, destination):
    from voices import BUILTIN_VOICE

    global _builtin_preview_engine
    with _preview_lock:
        if _builtin_preview_engine is None or _builtin_preview_engine.voice_library is not library:
            _builtin_preview_engine = speaker.Speaker(headless=True, voice_library=library, preview_only=True,
                                                       kokoro_preview_voice=BUILTIN_VOICE)
        render(_builtin_preview_engine, {"text": PREVIEW_TEXT}, Path(destination), None,
               preview_voice="bella", strict_preview=False)


def jobs_for(event, key, accepted_at=None, render_dir=None):
    progress_marks = {}
    if event.get("_progress_key") and event.get("_progress_kind") == "opening":
        progress_marks["_progress_key"] = event["_progress_key"]
        progress_marks["_progress_kind"] = "opening"
        if type(event.get("_progress_turn_at")) in (int, float):
            progress_marks["_progress_turn_at"] = event["_progress_turn_at"]
        if event.get("_progress_multi_thread") is True:
            progress_marks["_progress_multi_thread"] = True
    script, payload = remote_relay.decide("renderer " + json.dumps(event), accepted_at or time.time(), me="renderer")
    if script is None:
        return
    if render_dir is None:
        render_dir = Path.home() / routing.directory / "render"
    hub_store.make_directory(render_dir, parents=True)
    with hub_store.temporary_directory(render_dir, prefix="phone-") as work:
        env = dict(os.environ, HEARWIRE_DIR=work, HEARWIRE_FROM_RELAY="1",
                   HEARWIRE_PHONE_SUMMARY=str(Path(work) / "summary.json"), HEARWIRE_PHONE_LINE=key, HEARWIRE_MODE="final")
        args = [sys.executable, script]
        if payload.get("version") == 1:
            args.append("event")
        renderer_run(args, input=json.dumps(payload), encoding="utf8", env=env, check=True, timeout=45)
        spool = Path(work) / "spool"

        def read(paths):
            jobs = [json.loads(path.read_text(encoding="utf8")) for path in sorted(paths)]
            matched = [job for job in jobs if job.get("line_id") == key]
            if progress_marks:
                for job in matched:
                    job.update(progress_marks)
            return matched

        paths = set(spool.glob("*.json"))
        summary = Path(env["HEARWIRE_PHONE_SUMMARY"])
        if not summary.exists():
            yield read(paths), True
            return
        with ThreadPoolExecutor(max_workers=1) as worker:
            tail = worker.submit(renderer_run, [sys.executable, str(Path(__file__).resolve().parents[1] / "hook/speak.py"),
                                                  "--summarize", str(summary)], env=env, check=True, timeout=45)
            yield read(paths), False
            tail.result()
            yield read(set(spool.glob("*.json")) - paths), True


def render_group(engine, root, path):
    part = 0
    audio_filter = None
    complete = False
    try:
        request = json.loads(path.read_text(encoding="utf8"))
        key = request["id"]
        if not hub_store.GROUP_ID.fullmatch(key):
            raise ValueError("invalid line id")
        accepted_at = int(path.name.split("-")[0]) / 1e9
        with closing(jobs_for(request["event"], key, accepted_at, root / "render")) as batches:
            for jobs, last in batches:
                owner = (root / "speaker").read_text().strip()
                if owner == "muted" or (not request.get("policy") and owner != request.get("device", "phone")):
                    break
                pieces = []
                for job in jobs:
                    lang = job["language"] = job_language(job, engine.c)
                    for piece in engine._pieces(job["text"], job["kind"], lang):
                        # Leave room for the cue and project name in the opener; openings stay single-part.
                        base_limit = 140 if job.get("_progress_kind") == "opening" else (85 if part == 0 and not pieces else 160)
                        limit = language_budget(base_limit, lang)
                        pieces.extend(dict(job, text=text) for text in engine.spk.group_sentences(
                            engine.spk.sentences(piece), target=limit, max_len=limit))
                for index, job in enumerate(pieces):
                    job["part"] = part
                    destination = root / "audio" / f"{key}-p{part}.m4a"
                    audio_filter = render(engine, job, destination, audio_filter)
                    final = last and index == len(pieces) - 1
                    metadata = dict(text=job["text"], language=job["language"], final=final)
                    hub_store.write(path.with_suffix(f".p{part}"), json.dumps(metadata))
                    part += 1
                    if final:
                        return
                if last:
                    complete = True
    except Exception as exc:
        print(f"Phone render failed for {path.name}: {type(exc).__name__}", file=sys.stderr)
    finally:
        engine._tail = None
    hub_store.write(path.with_suffix(f".p{part}"), json.dumps(dict(text="", final=True, complete=complete)))


def main():
    os.umask(0o077)
    root = Path.home() / routing.directory
    if os.name == "nt" and routing.hub_speaker(routing.settings):
        if routing.error:
            raise ValueError(routing.error)
        hub_store.require_private_windows_root(root)
    hub_store.initialize(root)
    from voices import VoiceLibrary
    engine = speaker.Speaker(headless=True, voice_library=VoiceLibrary(root))
    while True:
        for path in sorted((root / "render").glob("*.json")):
            render_group(engine, root, path)
            path.unlink(missing_ok=True)
        time.sleep(.15)


if __name__ == "__main__":
    main()
