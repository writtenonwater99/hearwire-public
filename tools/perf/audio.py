"""Captured playback, offline dictation, and safe installer stages."""
from contextlib import closing
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time

from run import ROOT, distribution, ms

SHORT = "The build completed and all checks passed."
LONG = ("The packaging step completed successfully. The integration checks passed on the isolated machine. "
        "The next step is to inspect the release package and confirm the settings match the build. "
        "The original checkout and user settings remain unchanged. The logs are available for comparison.") * 2


def publish(path, result):
    path.write_text(json.dumps(result), encoding="utf8")


def memory():
    import psutil

    return psutil.Process().memory_info().rss


def idle(before, previous, marks, seconds):
    import psutil

    process = psutil.Process()
    start = time.perf_counter()
    time.sleep(seconds)
    elapsed = time.perf_counter() - start
    now = process.as_dict(attrs=["cpu_times", "memory_info", "num_ctx_switches"])
    writes = process.io_counters() if hasattr(process, "io_counters") else None
    return dict(seconds=elapsed, rss_bytes=now["memory_info"].rss,
                one_core_cpu_percent=100 * (sum(now["cpu_times"][:2]) - sum(before["cpu_times"][:2])) / elapsed,
                context_switches_per_minute=(sum(now["num_ctx_switches"]) - sum(before["num_ctx_switches"])) * 60 / elapsed,
                io_write_calls_per_minute=None if writes is None else (writes.write_count-previous.write_count)*60/elapsed,
                io_write_bytes_per_minute=None if writes is None else (writes.write_bytes-previous.write_bytes)*60/elapsed,
                observed_loops_per_minute=marks() * 60 / elapsed)


def stage_file(src, dest):
    start = time.perf_counter()
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dest)
    return dict(ms=ms(start), bytes=dest.stat().st_size)


def stage_assets(base, assets):
    if assets is None:
        return {}
    specs = {
        "kokoro-v1.0.onnx": base / "models/kokoro-v1.0.onnx",
        "voices-v1.0.bin": base / "models/voices-v1.0.bin",
        "bella.safetensors": base / "voices/bella.safetensors",
        "3.wav": base / "3.wav",
        "10.wav": base / "10.wav",
        "voiceprint-model.onnx": Path.home() / ".hearwire/models" / _verification_model_name(),
    }
    for source, target in (("hf/hub", Path(os.environ["HF_HOME"]) / "hub"),
                           ("small.en", Path.home() / ".hearwire/packs/small.en")):
        for path in (assets / source).rglob("*"):
            if path.is_file():
                specs[str(path.relative_to(assets))] = target / path.relative_to(assets / source)
    result = {name: stage_file(assets / name, dest) for name, dest in specs.items()
              if (assets / name).is_file()}
    from install_user import MODELS
    for name, (checksum, size) in MODELS.items():
        if name in result:
            start = time.perf_counter()
            with specs[name].open("rb") as file:
                actual = hashlib.file_digest(file, "sha256").hexdigest()
            if actual != checksum or result[name]["bytes"] != size:
                raise ValueError(f"staged {name} does not match the installer's pin")
            result[name]["verify_ms"] = ms(start)
    return result


def _verification_model_name():
    from speaker_verification import MODEL
    return MODEL


def configure(module, base):
    for name, value in list(vars(module).items()):
        if isinstance(value, str) and value.startswith(str(ROOT) + os.sep):
            setattr(module, name, str(base / Path(value).relative_to(ROOT)))
    module.HERE = str(base)
    os.environ["HEARWIRE_DIR"] = str(base)


def write_config(base, engine):
    # Fresh installer writes engine=kokoro. The separately distributed Pocket
    # Bella is measured as a second, explicit configuration when staged.
    config = json.loads((ROOT / "config.json").read_text(encoding="utf8"))
    config["engine"] = engine
    (base / "config.json").write_text(json.dumps(config), encoding="utf8")
    (base / "voices").mkdir(exist_ok=True)
    shutil.copyfile(ROOT / "voices/catalog.json", base / "voices/catalog.json")


def speaker_case(base, output, engine_name, samples, idle_seconds, full):
    import psutil
    import speaker
    from hooks import event, trial, wait_for

    configure(speaker, base)
    write_config(base, engine_name)
    speaker.start_heartbeat()
    result = {}
    start = time.perf_counter()
    history = []
    stage = {}
    scans = 0
    pause_pickup = threading.Event()
    original_take = speaker._take
    original_pending = speaker._pending
    was_holding = speaker._holding

    def take(name):
        value = original_take(name)
        if value is not None:
            job_path = base / "spool" / name
            stage.update(picked=time.perf_counter(), spool_name=job_path.name)
        return value

    def pending(*args, **kwargs):
        nonlocal scans
        scans += 1
        return original_pending(*args, **kwargs)

    speaker._take = take
    speaker._pending = pending
    speaker._holding = lambda: pause_pickup.is_set() or was_holding()

    class NullDucker:
        def hold(self):
            pass

        def release(self, **options):
            pass

        def retry_repair(self):
            pass

    class Sink:
        def write(self, audio):
            if len(audio) and "first_sample" not in stage:
                stage.update(first_sample=time.perf_counter(), first_rss=memory())
            stage["frames"] = stage.get("frames", 0) + len(audio)

        def stop(self):
            pass

        def close(self):
            pass

        def abort(self):
            pass

    class Measured(speaker.Speaker):
        def _load_pocket(self):
            t0 = time.perf_counter()
            super()._load_pocket()
            result["model_and_voice_ms"] = ms(t0)

        def _load_kokoro(self):
            t0 = time.perf_counter()
            super()._load_kokoro()
            result["model_and_voice_ms"] = ms(t0)

        def _pieces(self, *args, **kwargs):
            t0 = time.perf_counter()
            pieces = super()._pieces(*args, **kwargs)
            stage["cleanup_ms"] = ms(t0)
            return pieces

        def _open(self, private=False):
            t0 = time.perf_counter()
            if self.stream is None:
                self.stream = Sink()
            stage["null_sink_open_ms"] = ms(t0)

        def _synth_piece(self, *args, **kwargs):
            t0 = time.perf_counter()
            with closing(super()._synth_piece(*args, **kwargs)) as chunks:
                for chunk in chunks:
                    stage.setdefault("first_chunk_ms", ms(t0))
                    yield chunk

        def speak(self, job, name=None):
            super().speak(job, name)
            history.append(dict(stage, completed=time.perf_counter(), job_time=job["ts"]))
            stage.clear()

    def submit(text=SHORT):
        payload = event("Stop")
        payload["last_assistant_message"] = text
        t0 = time.perf_counter()
        wall, _ = trial("hook/codex.py", payload, dict(os.environ))
        return t0, wall

    (Path.home() / ".hearwire/.sessions-sweep").touch()
    # Launch and handle the hook before the deliberately cold model comes up.
    first_start, hook_wall = submit()
    init = time.perf_counter()
    engine = Measured(headless=True)
    ready = time.perf_counter()
    if engine.engine != engine_name:
        raise RuntimeError(f"requested {engine_name}, loaded {engine.engine}; see speaker load log")
    engine.duck = NullDucker()
    result.update(worker_setup_to_ready_ms=(ready - start) * 1000,
                  process_spawn_to_ready_ms=(ready - float(os.environ["PERF_SPAWNED_AT"])) * 1000,
                  speaker_init_ms=(ready - init) * 1000, ready_rss_bytes=memory())

    def stages(row, when, wall):
        # Job names include the pre-publish timestamp; JSON ts is captured just
        # before the atomic write. Translate it using contemporaneous clocks.
        queued = time.perf_counter() + (row["job_time"] - time.time())
        return dict(hook_process_ms=wall, event_to_spool_timestamp_ms=(queued-when)*1000,
                    spool_timestamp_to_pickup_ms=(row["picked"]-queued)*1000,
                    event_to_first_sample_ms=(row["first_sample"]-when)*1000,
                    first_to_end_ms=(row["completed"]-row["first_sample"])*1000,
                    cleanup_ms=row["cleanup_ms"], first_chunk_ms=row["first_chunk_ms"],
                    null_sink_open_ms=row["null_sink_open_ms"], first_rss_bytes=row["first_rss"])

    def collect():
        try:
            wait_for(lambda: bool(history), 20)
            result["cold"] = stages(history[0], first_start, hook_wall)
            if full:
                warm = []
                for index in range(samples):
                    mark, wall = submit()
                    wait_for(lambda: len(history) > index + 1, 20)
                    warm.append(stages(history[index + 1], mark, wall))
                result["warm"] = {k: distribution([row[k] for row in warm]) for k in warm[0]}
                proc = psutil.Process()
                scan_start = scans
                before = proc.as_dict(attrs=["cpu_times", "memory_info", "num_ctx_switches"])
                io = proc.io_counters() if hasattr(proc, "io_counters") else None
                result["idle"] = idle(before, io, lambda: scans - scan_start, idle_seconds)

                # Hold the spool consumer while filling the 20-job burst.
                pause_pickup.set()
                first_index = len(history)
                stamp = time.time_ns()
                for index in range(20):
                    # Separate queue entries even when the host wall clock repeats.
                    speaker._put_back(f"1-{stamp + index}-{os.getpid()}.json", dict(
                        text=SHORT, kind="speak", ts=time.time(), session="perf-session"))
                backlog = time.perf_counter()
                pause_pickup.clear()
                wait_for(lambda: len(history) == first_index + 20, 90)
                batch = history[first_index:]
                result["backlog"] = dict(jobs=len(batch), first_ms=(batch[0]["first_sample"]-backlog)*1000,
                                         last_ms=(batch[-1]["first_sample"]-backlog)*1000,
                                         drain_ms=ms(backlog), frames=sum(job["frames"] for job in batch))
        except Exception as exc:
            result["error"] = repr(exc)
        finally:
            publish(output, result)
            Path(speaker.STOPFLAG).touch()

    threading.Thread(target=collect, daemon=True).start()
    engine.run()


def synthesis_case(base, output, engine_name, count):
    import speaker

    configure(speaker, base)
    write_config(base, engine_name)
    engine = speaker.Speaker(headless=True)
    if engine.engine != engine_name:
        raise RuntimeError(f"using unexpected {engine.engine} backend")
    result = {}
    for name, text in (("short", SHORT), ("long", LONG)):
        measurements = []
        for i in range(count):
            start = time.perf_counter()
            frames = 0
            for piece in engine._pieces(text, "speak"):
                with closing(engine._synth_piece(piece)) as chunks:
                    frames += sum(len(chunk) for chunk in chunks)
            duration = frames / speaker.SR
            measurements.append((ms(start), duration, memory()))
        result[name] = dict(wall_ms=distribution([item[0] for item in measurements]),
                            audio_s=distribution([item[1] for item in measurements]),
                            rtf=distribution([item[0]/1000/item[1] for item in measurements]),
                            rss_bytes=distribution([item[2] for item in measurements]))
    if engine_name == "kokoro":
        comparisons = {}
        for name, text in (("short", SHORT), ("long_lead", LONG)):
            piece = engine._pieces(text, "speak")[0]
            unsplit = engine.np.concatenate(list(engine._synth_piece(piece)))
            parts = list(engine._synth_piece(piece, first_piece=True))
            joined = engine.np.concatenate(parts)
            if len(parts) == 2:
                seam = len(parts[0])
                left = engine.np.flatnonzero(engine.np.abs(parts[0]) > .001)
                right = engine.np.flatnonzero(engine.np.abs(parts[1]) > .001)
                comparisons[name] = dict(
                    split=engine._kokoro_first_split(piece), unsplit_frames=len(unsplit), joined_frames=len(joined),
                    seam_peak_step=float(abs(joined[seam] - joined[seam - 1])),
                    unsplit_peak_step_at_same_offset=float(abs(unsplit[seam] - unsplit[seam - 1]))
                    if seam < len(unsplit) else None,
                    seam_quiet_ms=(seam - int(left[-1]) - 1 + int(right[0])) * 1000 / speaker.SR
                    if len(left) and len(right) else None)
        result["first_piece_waveform"] = comparisons
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg and importlib.util.find_spec("imageio_ffmpeg"):
        import imageio_ffmpeg
        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    if ffmpeg:
        import phone
        phone.ffmpeg_path = lambda: ffmpeg
        lines = []
        for _ in range(count):
            start = time.perf_counter()
            phone.render(engine, {"text": SHORT}, base / "render.m4a", None)
            lines.append(ms(start))
        result["phone_render_ms"] = distribution(lines)
    else:
        result["phone_render_ms"] = dict(unavailable="offline ffmpeg binary absent")
    publish(output, result)


def collision_case(base, output, count):
    import speaker

    speaker.SPOOL = str(base / "rapid-enqueue-spool")
    unique = []
    for index in range(count):
        names = [speaker.enqueue("Synthetic line") for _ in range(20)]
        unique.append(len(set(names)))
    publish(output, dict(attempts_per_burst=20, distinct_names=distribution(unique), counts=unique))


def stt_case(base, output, count):
    import numpy as np
    import listener
    import stt

    configure(listener, base)
    started = time.perf_counter()
    vad = listener.Vad(.5)
    vad_load = ms(started)
    silence = np.zeros(listener.FRAME, dtype=np.float32)
    times = []
    for _ in range(count * 20):
        started = time.perf_counter()
        vad.prob(silence)
        times.append(ms(started))
    partial = dict(vad_load_ms=vad_load, vad_rss_bytes=memory(), vad_silence_frame_ms=distribution(times))
    if not all((base / f"{duration}.wav").is_file() for duration in (3, 10)):
        publish(output, dict(partial, unavailable="stage small.en and offline 3s and 10s speech fixtures"))
        return
    sys.modules["sounddevice"] = object()  # Listener.__init__ only stores it.
    t0 = time.perf_counter()
    recorder = listener.Listener()
    dictation = dict(model_vad_warmup_ms=ms(t0), ready_rss_bytes=memory())
    asr = stt.SpeechToText()
    t0 = time.perf_counter()
    asr.prewarm()
    talkback = dict(model_load_ms=ms(t0), resident_rss_with_listener_bytes=memory())
    for duration in (3, 10):
        path = base / f"{duration}.wav"
        sample = stt._decode(path)
        if abs(len(sample) / 16000 - duration) > .05:
            raise ValueError(f"expected {duration}s mono speech fixture")
        results = []
        for _ in range(count):
            recorder.reset_segment()
            # Feed fixture frames rapidly, then pace silence at the normal hardware cadence.
            clipped = len(sample) - len(sample) % listener.FRAME
            for i in range(0, clipped, listener.FRAME):
                recorder.feed(sample[i:i+listener.FRAME])
            silence = np.zeros(listener.FRAME, dtype=np.float32)
            start = time.perf_counter()
            for _ in range(recorder.silence_frames + 1):
                time.sleep(listener.FRAME / listener.SR)
                segment = recorder.feed(silence)
                if segment is not None:
                    recorder._transcribe(segment)
                    results.append(ms(start))
                    break
            else:
                raise RuntimeError(f"listener did not produce a {duration}s utterance")
        dictation[str(duration)] = distribution(results)
        measurements = []
        for _ in range(count):
            start = time.perf_counter()
            text, _ = asr.transcribe(path)
            if not text.strip():
                raise RuntimeError("empty talk-back transcript")
            measurements.append(ms(start))
        talkback[str(duration)] = distribution(measurements)
    publish(output, dict(partial, dictation=dictation, talkback=talkback))


def verification_case(base, output, count):
    import speaker_verification as verification
    from stt import _decode

    verifier = verification.SpeakerVerification()
    if not verifier.model.is_file() or not importlib.util.find_spec("sherpa_onnx"):
        publish(output, dict(unavailable="pinned speaker verification model or sherpa-onnx absent"))
        return
    if not (base / "3.wav").is_file():
        publish(output, dict(unavailable="stage 3.wav and 10.wav with offline speech fixtures"))
        return
    samples = _decode(base / "3.wav")
    start = time.perf_counter()
    expected = verifier._embed(samples)
    result = dict(load_plus_first_embedding_ms=ms(start), rss_bytes=memory())
    for duration in (3, 10):
        samples = _decode(base / f"{duration}.wav")
        rows = []
        for _ in range(count):
            copy = samples.copy()
            start = time.perf_counter()
            verifier._score(copy, (expected, -expected), mute_quiet=True)
            rows.append(ms(start))
        result[str(duration)] = distribution(rows)
    publish(output, result)


def install_stages(base, count):
    from install_user import wire

    dry_run = []
    wiring = []
    for i in range(count):
        start = time.perf_counter()
        subprocess.run([sys.executable, str(ROOT / "install_user.py"), "--dry-run", "--no-speaker"],
                       cwd=ROOT, capture_output=True, check=True, timeout=30)
        dry_run.append(ms(start))
        home = base / f"wire-{i}"
        home.mkdir()
        for folder in (".claude", ".codex"):
            (home / folder).mkdir()
        start = time.perf_counter()
        if wire(home):
            raise RuntimeError("temporary hook wiring failed")
        wiring.append((ms(start), sum(p.stat().st_size for p in home.rglob("*") if p.is_file())))
    return dict(dry_run_ms=distribution(dry_run), wire_ms=distribution([row[0] for row in wiring]),
                wire_output_bytes=distribution([row[1] for row in wiring]))


def offline_install(base, staged_cache):
    from compare_hooks import snapshot

    uv = shutil.which("uv")
    if not uv or not staged_cache or not staged_cache.is_dir():
        return dict(unavailable="stage uv-cache with locked wheels and build artifacts, and provide uv on PATH")
    checkout = base / "offline-install"
    cache = base / "uv-cache"
    env = dict(os.environ, UV_CACHE_DIR=str(cache), UV_OFFLINE="1", UV_NO_MANAGED_PYTHON="1",
               UV_PYTHON_DOWNLOADS="never", UV_PROJECT_ENVIRONMENT=str(checkout / ".venv"))
    result = {}

    def size(directory):
        return sum(path.stat().st_size for path in directory.rglob("*") if path.is_file())

    start = time.perf_counter()
    snapshot(checkout, "HEAD")
    result["local_git_export"] = dict(ms=ms(start), bytes=size(checkout))
    start = time.perf_counter()
    shutil.copytree(staged_cache, cache)
    result["offline_cache_staging"] = dict(ms=ms(start), bytes=size(cache))
    last = 0
    for label, argv in (
        ("venv", ["venv", "--python", sys._base_executable, ".venv"]),
        ("build_tools", ["sync", "--locked", "--inexact", "--only-group", "install", "--no-build"]),
        ("runtime_wheels", ["sync", "--locked", "--inexact", "--no-default-groups", "--group", "install",
                            "--no-build-isolation"]),
    ):
        start = time.perf_counter()
        proc = subprocess.run([uv, *argv, "--link-mode", "copy"] if label != "venv" else [uv, *argv],
                              cwd=checkout, env=env, capture_output=True, text=True,
                              errors="replace", timeout=180)
        elapsed = ms(start)
        current = size(checkout / ".venv")
        result[label] = dict(ms=elapsed, bytes=current, added_bytes=current - last, returncode=proc.returncode)
        if proc.returncode:
            result[label]["stderr"] = proc.stderr[-2000:]
            break
        last = current
    return result


def measure(base, args):
    staged = stage_assets(base, args.assets)
    count = min(args.samples, 5)
    result = dict(staged_asset_copies=staged)

    def worker(action, *extra):
        output = base / "worker.json"
        output.unlink(missing_ok=True)
        env = dict(os.environ, PYTHONPATH=str(ROOT), PERF_SPAWNED_AT=str(time.perf_counter()))
        run = subprocess.run([sys.executable, "-B", __file__, action, str(base), str(output),
                              *map(str, extra)], env=env, cwd=ROOT, timeout=max(240, args.idle_seconds + 120),
                             capture_output=True, text=True, errors="replace")
        if run.returncode or not output.exists():
            return dict(unavailable="offline worker failed", stderr=run.stderr[-1800:])
        return json.loads(output.read_text(encoding="utf8"))

    for engine, given in (("kokoro", {"kokoro-v1.0.onnx", "voices-v1.0.bin"} <= staged.keys()),
                          ("pocket", "bella.safetensors" in staged)):
        if args.engine and args.engine != engine:
            continue
        if not given:
            result[engine] = dict(unavailable="stage pinned engine assets (see README)")
            continue
        cold = []
        for i in range(min(3, count)):
            for path in (base / "spool", base / "hold", base / "stop"):
                if path.is_dir():
                    shutil.rmtree(path)  # generated exclusively in TemporaryDirectory
                else:
                    path.unlink(missing_ok=True)
            cold.append(worker("speaker", engine, args.samples, args.idle_seconds, int(i == 0)))
        result[engine] = dict(speaker_process_runs=cold,
                              synthesis=worker("synthesis", engine, count))
    result["stt"] = worker("stt", count)
    result["verification"] = worker("verification", count)
    result["rapid_enqueue"] = worker("collision", args.samples)
    return result


def measure_install(base, args):
    result = install_stages(base, min(args.samples, 5))
    source = args.uv_cache or (args.assets / "uv-cache" if args.assets else None)
    result["offline_cache_install"] = offline_install(base, source)
    return result


if __name__ == "__main__":
    action, base, output, *extra = sys.argv[1:]
    functions = {"speaker": speaker_case, "synthesis": synthesis_case,
                 "collision": collision_case, "stt": stt_case, "verification": verification_case}
    args = [x if i == 0 and action in {"speaker", "synthesis"} else int(x) for i, x in enumerate(extra)]
    functions[action](Path(base), Path(output), *args)
