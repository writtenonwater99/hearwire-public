# Hearwire performance review

Run from the checkout with Python 3.12, Hearwire's installed dependencies, pytest, and psutil.

    python -B tools/perf/run.py --assets /path/to/offline-assets

On Windows, use the checkout's `.venv\Scripts\python.exe` as the interpreter. The command writes tools/perf/results.json. It takes at least ten minutes. Run individual sections with --only hooks, --only audio, --only hub, --only idle, --only install, or --only validation. Set --output to select a different JSON file. Set --samples 2 --soak-seconds 2 --idle-seconds 2 for a smoke run.

Provide an offline asset directory with any of the following. The harness copies the requested assets into a temporary home or checkout.

| Path in asset directory | Used for |
| --- | --- |
| kokoro-v1.0.onnx, voices-v1.0.bin | Fresh-install engine, speaker, and phone renderer |
| bella.safetensors, hf/hub/ | Tuned Pocket state and the pinned English Hugging Face snapshot layout from pocket_english.py |
| small.en/, 3.wav, 10.wav | Pinned Whisper files from language_packs.SMALL_EN and 3 s/10 s speech clips you can use as fixtures |
| voiceprint-model.onnx | Pinned verifier weights from speaker_verification.py. The interpreter also needs sherpa-onnx. |
| uv-cache/ or --uv-cache PATH | Existing package cache for an offline uv install into a fresh venv |

The harness uses temporary homes, a null sink, scripted microphone input, and loopback HTTP. It runs the restricted broker directly and uses a local Bash process for the legacy dispatch comparison when Bash is available. The dependency stage uses uv in offline mode. The harness creates no scheduled tasks, starts no OS services, and uses no SSH or audio hardware. Phone rendering requires FFmpeg on PATH or an installed imageio-ffmpeg wheel. OpenCode plugin measurements require Node.js.

- Hook wall time includes interpreter creation and exit. Cold means fresh interpreter with an empty bytecode cache. Warm uses a private populated bytecode cache. File cache and workstation load vary. Windows wrapper timings execute the configured hook command in a fresh shell with scripted JSON on stdin.
- Audio timestamps distinguish the hook's pre-publish spool timestamp, pickup, text cleanup, the first synthesis chunk, and the first write to the null sink. The first write may be the switch cue. Device open measures null-sink setup. The 20-job test measures synthesis and queue drain with an unpaced sink.
- CPU is expressed as a percentage of one logical core. Context switches are an OS counter and a proxy for wake-ups. Windows process I/O counters also count pipes. The broker event tail writes heartbeats to its stderr pipe as well as updating file metadata.
- Hub percentiles use loopback HTTP with a fresh connection per request. The benchmark acknowledges tell from a synthetic receiver through the real audit and inbox. The ten-minute soak has eight streams, about one round of traffic per second, and a process RSS sample every ten seconds.
- The install stage measures offline package replay and agent settings in a disposable checkout and home. Network downloads, OS provisioning and login are separate acceptance tests.

To reproduce a specific hook change, alternate baseline and candidate subprocesses on the same machine.

    python -B tools/perf/compare_hooks.py 4662957 summary_backend.py --samples 10

To audit delivery from the seven adapter entry points through atomic spool publication and speaker pickup, run both commands. The loaded run starts one background worker per logical core. Node.js is required for OpenCode. Audio is disabled in both runs.

    python -B tools/perf/spool_delivery.py --output /path/to/spool-idle.json
    python -B tools/perf/spool_delivery.py --load --output /path/to/spool-loaded.json

Each run sends 500 events per adapter through fresh temporary homes. The OpenCode fixture exits normally after its last event. The audit records both the publisher's filenames and the speaker's pickups. Aider's hook always emits the same notice, so its filename identifies each invocation. The other paths carry a unique tag in the reply text as well.

On Windows, measure idle CPU, context switches and removal attempts while a separate process holds a spool file exclusively.

    python -B tools/perf/stuck_spool.py

The harness runs the actual speaker loop and heartbeat without loading an audio model. It measures on, local OFF and routing mute in temporary homes. Routing mute suppresses new enqueues. With a stuck entry already in the local spool, that state exercises the same reader as on.
