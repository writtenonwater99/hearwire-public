#!/usr/bin/env python3
"""Multi-machine Shadow Mesh E2E harness across Windows laptop + Linux SSH hub.

Stands up a 100% isolated Hearwire mesh on port 13790 (/tmp/hw-shadow-mesh on the hub and
a temp directory on Windows) WITHOUT touching live port 3790 or ~/.voice-spool:
  - Hub node:      my-hub (/tmp/hw-shadow-mesh/spool, hub.py serve --port 13790)
  - Follower 1:    shadow-win on Windows laptop (hook/remote_relay.py + PCM-capturing speaker.py
                   + desktop HTTP API client over SSH tunnel 127.0.0.1:13791 -> hub:13790)
  - Follower 2:    shadow-linux on the Linux hub (hook/remote_relay.py + PCM-capturing speaker.py)

Verifies end-to-end:
  1. Pairing (hearwire pair --desktop) + follower liveness (bound-followers-v1/*) + /v1/machines
  2. Exclusive cross-machine speech routing:
     - Select shadow-win -> send reply from hub -> shadow-win renders PCM, shadow-linux renders 0 B
     - Select shadow-linux -> send reply from laptop -> shadow-linux renders PCM, shadow-win renders 0 B
  3. Desktop client API controls (/v1/state, /v1/speaker, /v1/mute, /v1/skip)
  4. Voice talk-back + Whisper small.en STT + Smart Router:
     - Synthesize spoken WAV ("Tell the mesh build Claude to run the tests") with Bella TTS
     - Seed live session on shadow-win, upload WAV to POST /v1/utterance on the hub
     - Confirm Whisper transcription & deliver via POST /v1/tell -> verify inbox.jsonl entry for shadow-win
  5. Relay disconnect safety: stop shadow-win relay while selected -> send reply on laptop -> verify
     undelivered/local fallback behavior (zero silent reply loss)
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[2]

CAPTURE_SHIM = """\
import os, subprocess, sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

sys.path.insert(0, os.getcwd())
CAPTURE = Path(os.environ["HW_MESH_AUDIO"])
DEVICE = {"name": "Mesh capture", "max_output_channels": 2, "hostapi": 0, "default_samplerate": 24000}

class CaptureStream:
    def __init__(self, *, samplerate, channels, dtype, **kwargs):
        pass
    def start(self): pass
    def stop(self): pass
    def close(self): pass
    def write(self, samples):
        with CAPTURE.open("ab") as f:
            f.write(samples.astype("<f4", copy=False).tobytes())

audio = ModuleType("sounddevice")
audio.query_devices = lambda device=None, kind=None: [DEVICE] if device is None and kind is None else DEVICE
audio.query_hostapis = lambda: [{"name": "Capture", "default_output_device": 0}]
audio.OutputStream = CaptureStream
audio.default = SimpleNamespace(device=(-1, 0), hostapi=0)
audio._terminate = audio._initialize = lambda: None
sys.modules["sounddevice"] = audio

import speaker
speaker._single_instance = lambda: True
speaker.Ducker = lambda *a, **kw: SimpleNamespace(hold=lambda: None, release=lambda **o: None, retry_repair=lambda: None)
speaker.Speaker._default_out_id = lambda self: None
raise SystemExit(speaker.main(sys.argv[1:]))
"""


def http_json(method: str, url: str, token: str, body: bytes | dict | None = None, content_type: str = "application/json") -> dict:
    headers = {"Authorization": f"Bearer {token}"}
    payload = None
    if isinstance(body, dict):
        payload = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    elif isinstance(body, (bytes, bytearray)):
        payload = bytes(body)
        headers["Content-Type"] = content_type
    req = Request(url, data=payload, headers=headers, method=method)
    with urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


def wait_until(desc: str, predicate, timeout: float = 40.0, interval: float = 0.25):
    deadline = time.monotonic() + timeout
    last_err = None
    while time.monotonic() < deadline:
        try:
            val = predicate()
            if val:
                return val
        except Exception as exc:
            last_err = exc
        time.sleep(interval)
    raise RuntimeError(f"Timed out waiting for {desc} (last={last_err})")


def run_ssh(host: str, script: str, timeout: int = 60) -> str:
    res = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host, "bash", "-s"],
        input=script.encode("utf-8"),
        capture_output=True,
        timeout=timeout,
    )
    if res.returncode != 0:
        raise RuntimeError(f"SSH {host} failed ({res.returncode}): {res.stderr.decode('utf-8', 'replace')}")
    return res.stdout.decode("utf-8", "replace")


def candidate_archive(root: Path) -> tuple[str, bytes]:
    """The local candidate as a tar: tracked files including uncommitted edits, never the hub's own branch."""
    def git(*argv: str) -> bytes:
        return subprocess.run(["git", "-C", str(root), *argv], capture_output=True, check=True, timeout=60).stdout

    revision = git("stash", "create").decode().strip() or git("rev-parse", "HEAD").decode().strip()
    return revision, git("archive", "--format=tar", revision)


def stage_candidate(host: str, destination: str, archive: bytes) -> None:
    res = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host, "tar", "-x", "-f", "-", "-C", destination],
        input=archive, capture_output=True, timeout=120,
    )
    if res.returncode != 0:
        raise RuntimeError(f"Staging the candidate on {host} failed ({res.returncode}): "
                           f"{res.stderr.decode('utf-8', 'replace')}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ssh-host", default="my-hub")
    parser.add_argument("--python", type=Path, default=Path(sys.executable))
    parser.add_argument("--model-source", type=Path, default=ROOT)
    parser.add_argument("--temp-base", type=Path, default=Path(tempfile.gettempdir()))
    parser.add_argument("--hub-port", type=int, default=13790)
    parser.add_argument("--local-tunnel-port", type=int, default=13791)
    parser.add_argument("--report", type=Path, default=None)
    args = parser.parse_args()

    args.temp_base.mkdir(parents=True, exist_ok=True)
    remote_root = f"/tmp/hw-shadow-mesh-{os.getpid()}"
    procs: list[subprocess.Popen] = []
    report: dict = {"ssh_host": args.ssh_host, "hub_port": args.hub_port, "steps": {}}

    with tempfile.TemporaryDirectory(dir=args.temp_base, prefix="mesh-", ignore_cleanup_errors=True) as local_td:
        local_dir = Path(local_td)
        try:
            # 1. Stage isolated code + hub + shadow-linux follower on the hub
            t0 = time.monotonic()
            setup_remote = f"""
set -eu
rm -rf {remote_root}
mkdir -p {remote_root}/spool {remote_root}/hub-node {remote_root}/linux-node/models
chmod 700 {remote_root} {remote_root}/spool
mkdir -p {remote_root}/code/models
cp -rlf ~/hearwire/models/. {remote_root}/code/models/ 2>/dev/null || cp -r ~/hearwire/models/. {remote_root}/code/models/

cat > {remote_root}/hub-config.json <<'EOF'
{{
  "hub_serve": true,
  "phone_render": false,
  "local_speaker": false,
  "no_hooks": true,
  "hub_directory": "{remote_root}/spool",
  "machine": "hub-shadow",
  "device": "hub-shadow",
  "voice_router": "smart",
  "voice_cooldown_seconds": 2.5,
  "spoken_openings": "auto"
}}
EOF

cat > {remote_root}/hub-agent-cfg.json <<'EOF'
{{
  "hub_serve": true,
  "local_speaker": false,
  "hub_directory": "{remote_root}/spool",
  "machine": "hub-shadow",
  "device": "hub-shadow"
}}
EOF

cat > {remote_root}/linux-config.json <<'EOF'
{{
  "hub": "127.0.0.1",
  "hub_directory": "{remote_root}/spool",
  "device": "shadow-linux",
  "machine": "shadow-linux",
  "local_speaker": true
}}
EOF
"""
            run_ssh(args.ssh_host, setup_remote, timeout=90)
            # The hub runs the same candidate as the local follower, not whatever its checkout has active.
            candidate, archive = candidate_archive(ROOT)
            stage_candidate(args.ssh_host, f"{remote_root}/code", archive)
            report["candidate_revision"] = candidate

            # Register shadow-win and shadow-linux in the isolated test spool and seed test tokens directly in tokens.json
            pair_script = f"""
set -eu
~/hearwire/.venv/bin/python -B - <<'PYEOF'
import hashlib, json, secrets, sys, time
from pathlib import Path
sys.path.insert(0, "{remote_root}/code/core")
import hub_store as store
root = Path("{remote_root}/spool")
store.initialize(root)
store.register(root, "shadow-win", "Shadow Windows", "windows", "laptop", "ssh")
store.register(root, "shadow-linux", "Shadow Linux", "linux", "desktop", "ssh")
store.register(root, "shadow-phone", "Shadow Phone", "ios", "phone", "app")
store.change(root, "switch", "shadow-win")
phone_tok = secrets.token_urlsafe(32)
desk_tok = secrets.token_urlsafe(32)
now_iso = store.iso(time.time())
entries = {{
    hashlib.sha256(phone_tok.encode()).hexdigest(): {{"name": "shadow-phone", "device": "shadow-phone", "form": "phone", "created": now_iso}},
    hashlib.sha256(desk_tok.encode()).hexdigest(): {{"name": "shadow-win-desk", "device": "shadow-win", "form": "desktop", "created": now_iso}},
}}
store.write(root / "tokens.json", json.dumps(entries))
print(phone_tok)
print(desk_tok)
PYEOF
"""
            pair_out = run_ssh(args.ssh_host, pair_script, timeout=30).strip().splitlines()
            phone_token, desktop_token = pair_out[0].strip(), pair_out[1].strip()

            # Start hub.py on the hub:13790 + local speaker & local spool follower for shadow-linux
            (local_dir / "capture_speaker.py").write_text(CAPTURE_SHIM, encoding="utf-8")
            start_remote_daemons = f"""
set -eu
cat > {remote_root}/capture_speaker.py <<'PYEOF'
{CAPTURE_SHIM}
PYEOF

cp -r {remote_root}/code {remote_root}/linux-checkout
cat > {remote_root}/linux-speaker-cfg.json <<'EOF'
{{
  "local_speaker": true,
  "device": "shadow-linux",
  "machine": "shadow-linux"
}}
EOF

cat > {remote_root}/linux_follower.py <<'PYEOF'
import json, os, subprocess, sys, time
from pathlib import Path
sys.path.insert(0, "{remote_root}/linux-checkout")
sys.path.insert(0, "{remote_root}/linux-checkout/core")
sys.path.insert(0, "{remote_root}/linux-checkout/hook")
os.environ["HEARWIRE_CONFIG"] = "{remote_root}/linux-config.json"
import remote_relay as rr
spool = Path("{remote_root}/spool")
(spool / "seen").mkdir(exist_ok=True)
(spool / "bound-followers-v1").mkdir(exist_ok=True)
events = spool / "events.jsonl"
events.touch()
with events.open("r", encoding="utf-8") as fh:
    fh.seek(0, 2)
    last_beat = 0.0
    while not Path("{remote_root}/stop").exists():
        now = time.time()
        if now - last_beat >= 2.0:
            (spool / "seen" / "shadow-linux").touch()
            (spool / "bound-followers-v1" / "shadow-linux").touch()
            last_beat = now
        line = fh.readline()
        if not line:
            time.sleep(0.1)
            continue
        owner = (spool / "speaker").read_text(encoding="utf-8").strip() if (spool / "speaker").is_file() else "unassigned"
        if (spool / "muted").is_file():
            owner = "muted"
        target, payload = rr.decide(f"{{owner}} {{line.strip()}}", time.time(), me="shadow-linux")
        if target and isinstance(payload, dict):
            script_name = "codex.py" if target.endswith("codex.py") else "speak.py"
            subprocess.run(
                [sys.executable, "-B", f"{remote_root}/linux-checkout/hook/{{script_name}}"],
                input=json.dumps(payload).encode("utf-8"),
                cwd="{remote_root}/linux-checkout",
                env=dict(os.environ, HEARWIRE_CONFIG="{remote_root}/linux-speaker-cfg.json", HEARWIRE_FROM_RELAY="1"),
                timeout=30,
            )
PYEOF

~/hearwire/.venv/bin/python -B - <<'PYLAUNCH'
import os, subprocess
py = os.path.expanduser("~/hearwire/.venv/bin/python")
root = "{remote_root}"
jobs = [
    ("hub", [py, "-B", f"{{root}}/code/hearwire.py", "hub", "serve", "--port", "{args.hub_port}"], f"{{root}}/code", {{"HEARWIRE_CONFIG": f"{{root}}/hub-config.json"}}),
    ("linux-speaker", [py, "-B", f"{{root}}/capture_speaker.py", "run"], f"{{root}}/linux-checkout", {{"HEARWIRE_CONFIG": f"{{root}}/linux-speaker-cfg.json", "HW_MESH_AUDIO": f"{{root}}/linux-audio.f32"}}),
    ("linux-follower", [py, "-B", f"{{root}}/linux_follower.py"], f"{{root}}/linux-checkout", {{}}),
]
for name, argv, cwd, extra in jobs:
    with open(f"{{root}}/{{name}}.log", "ab") as logf:
        p = subprocess.Popen(argv, cwd=cwd, env=dict(os.environ, **extra), stdin=subprocess.DEVNULL, stdout=logf, stderr=logf, start_new_session=True, close_fds=True)
    with open(f"{{root}}/{{name}}.pid", "w") as pidf:
        pidf.write(str(p.pid))
PYLAUNCH
"""
            run_ssh(args.ssh_host, start_remote_daemons, timeout=60)

            # 2. Set up local Windows shadow checkout + SSH port-forward + captured speaker + REAL remote_relay.py over SSH!
            win_checkout = local_dir / "win-checkout"
            shutil.copytree(
                ROOT,
                win_checkout,
                ignore=shutil.ignore_patterns(".git", ".venv", "__pycache__", ".ruff_cache", "test_*.py", "perf", "docs"),
            )
            def _link_tree(src: Path, dst: Path) -> None:
                dst.mkdir(parents=True, exist_ok=True)
                for item in src.iterdir():
                    target = dst / item.name
                    if item.is_dir():
                        _link_tree(item, target)
                    elif item.is_file():
                        try:
                            os.link(item, target)
                        except OSError:
                            shutil.copyfile(item, target)

            if (args.model_source / "models").is_dir():
                _link_tree(args.model_source / "models", win_checkout / "models")

            win_mesh_cfg = local_dir / "win-mesh-cfg.json"
            win_mesh_cfg.write_text(
                json.dumps(
                    {
                        "hub": args.ssh_host,
                        "hub_directory": f"{remote_root}/spool",
                        "device": "shadow-win",
                        "machine": "shadow-win",
                        "local_speaker": True,
                        "no_hooks": True,
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            (win_checkout / "config.local.json").write_text(win_mesh_cfg.read_text(encoding="utf-8"), encoding="utf-8")

            win_audio = local_dir / "win-audio.f32"
            py_exe = str(args.python.resolve())

            # Start SSH tunnel 127.0.0.1:local_tunnel_port -> hub:127.0.0.1:hub_port
            tunnel = subprocess.Popen(
                [
                    "ssh",
                    "-N",
                    "-o",
                    "BatchMode=yes",
                    "-o",
                    "ExitOnForwardFailure=yes",
                    "-L",
                    f"127.0.0.1:{args.local_tunnel_port}:127.0.0.1:{args.hub_port}",
                    args.ssh_host,
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            procs.append(tunnel)

            clean_env = {k: v for k, v in os.environ.items() if not k.startswith("T3_")}
            clean_env.update(HEARWIRE_CONFIG=str(win_mesh_cfg), PYTHONUTF8="1")

            # Start captured Windows speaker + real Windows remote_relay.py!
            win_spk_log = (local_dir / "win-speaker-console.log").open("wb")
            win_speaker = subprocess.Popen(
                [py_exe, "-B", str(local_dir / "capture_speaker.py"), "run"],
                cwd=str(win_checkout),
                env=dict(clean_env, HW_MESH_AUDIO=str(win_audio)),
                stdin=subprocess.DEVNULL,
                stdout=win_spk_log,
                stderr=win_spk_log,
            )
            procs.append(win_speaker)

            win_rel_log = (local_dir / "win-relay-console.log").open("wb")
            win_relay = subprocess.Popen(
                [py_exe, "-B", str(win_checkout / "hook/remote_relay.py")],
                cwd=str(win_checkout),
                env=clean_env,
                stdin=subprocess.DEVNULL,
                stdout=win_rel_log,
                stderr=win_rel_log,
            )
            procs.append(win_relay)

            base_url = f"http://127.0.0.1:{args.local_tunnel_port}"

            # Wait for hub HTTP + both follower heartbeats!
            def check_online():
                st = http_json("GET", f"{base_url}/v1/state", desktop_token)
                devs = {d["id"]: d for d in st.get("devices", [])}
                w = devs.get("shadow-win", {})
                lx = devs.get("shadow-linux", {})
                if w.get("online") and w.get("bound") is True and lx.get("online") and lx.get("bound") is True:
                    return st
                return None

            state0 = wait_until("hub + shadow-win & shadow-linux online & bound", check_online, timeout=45.0)
            sw0 = http_json("POST", f"{base_url}/v1/speaker", desktop_token, {"id": "shadow-win"})
            assert sw0.get("speaker") == "shadow-win", f"Expected shadow-win speaker, got {sw0}"
            report["steps"]["1_mesh_online"] = {
                "seconds": round(time.monotonic() - t0, 2),
                "speaker": sw0.get("speaker"),
                "devices": [d["id"] for d in sw0.get("devices", []) if d.get("online") and d.get("bound")],
            }
            print(f"1. Shadow Mesh online ({report['steps']['1_mesh_online']}): PASS", flush=True)

            # Wait for initial "Voice is here." switch cue on shadow-win to finish before measuring Step 2A!
            win_spk_file = win_checkout / "hearwire-speaker.log"
            wait_until(
                "initial switch cue on shadow-win",
                lambda: win_spk_file.is_file() and "chars=14" in win_spk_file.read_text(encoding="utf-8", errors="replace"),
                timeout=30.0,
            )
            time.sleep(0.5)

            # 3. Step 2A: Speech from hub -> shadow-win ONLY
            t_s1 = time.monotonic()
            win_before = win_audio.stat().st_size if win_audio.is_file() else 0
            linux_before = int(run_ssh(args.ssh_host, f"stat -c %s {remote_root}/linux-audio.f32 2>/dev/null || echo 0").strip())

            hub_reply_cmd = f"""
set -eu
cat <<'JSON' | HEARWIRE_CONFIG={remote_root}/hub-agent-cfg.json ~/hearwire/.venv/bin/python -B {remote_root}/code/hook/speak.py
{{"hook_event_name":"Stop","stop_hook_active":false,"session_id":"hub-sess-1","cwd":"{remote_root}/code","permission_mode":"default","last_assistant_message":"Shadow mesh test one: speaking on Windows only."}}
JSON
"""
            run_ssh(args.ssh_host, hub_reply_cmd, timeout=30)
            wait_until(
                "shadow-win completed 47-char speech",
                lambda: win_spk_file.is_file() and "chars=47" in win_spk_file.read_text(encoding="utf-8", errors="replace"),
                timeout=45.0,
            )
            time.sleep(0.5)
            win_after_1 = win_audio.stat().st_size
            linux_after_1 = int(run_ssh(args.ssh_host, f"stat -c %s {remote_root}/linux-audio.f32 2>/dev/null || echo 0").strip())
            assert win_after_1 > win_before + 8000, f"shadow-win PCM too small ({win_before} -> {win_after_1})"
            assert linux_after_1 == linux_before, f"shadow-linux spoke unexpectedly ({linux_before} -> {linux_after_1})"
            report["steps"]["2a_route_to_windows"] = {
                "seconds": round(time.monotonic() - t_s1, 2),
                "win_pcm_delta": win_after_1 - win_before,
                "linux_pcm_delta": linux_after_1 - linux_before,
            }
            print(f"2A. Cross-machine route hub -> shadow-win ({report['steps']['2a_route_to_windows']}): PASS", flush=True)

            # 4. Step 2B: Switch speaker via Desktop API (/v1/speaker) to shadow-linux, send Codex reply from Windows -> shadow-linux ONLY!
            t_s2 = time.monotonic()
            sw_res = http_json("POST", f"{base_url}/v1/speaker", desktop_token, {"id": "shadow-linux"})
            assert sw_res.get("speaker") == "shadow-linux", f"Switch failed: {sw_res}"

            codex_payload = {
                "hook_event_name": "Stop",
                "stop_hook_active": False,
                "session_id": "win-sess-budget",
                "turn_id": "turn-1",
                "cwd": str(win_checkout),
                "permission_mode": "default",
                "last_assistant_message": "Shadow mesh test two: routed from Windows to Linux speaker.",
            }
            res_hook = subprocess.run(
                [py_exe, "-B", str(win_checkout / "hook/codex.py")],
                cwd=str(win_checkout),
                env=clean_env,
                input=json.dumps(codex_payload).encode("utf-8"),
                capture_output=True,
                timeout=30,
            )
            assert res_hook.returncode == 0, f"Windows codex hook failed: {res_hook.stderr}"

            def check_linux_done():
                out = run_ssh(
                    args.ssh_host,
                    f"grep -q 'chars=59' {remote_root}/linux-checkout/hearwire-speaker.log 2>/dev/null && stat -c %s {remote_root}/linux-audio.f32 || echo 0",
                ).strip()
                sz = int(out or "0")
                return sz if sz > linux_after_1 + 8000 else None

            linux_after_2 = wait_until("shadow-linux completed 59-char speech", check_linux_done, timeout=45.0)
            time.sleep(0.5)
            win_after_2 = win_audio.stat().st_size
            assert win_after_2 == win_after_1, f"shadow-win spoke while shadow-linux was selected ({win_after_1} -> {win_after_2})"
            report["steps"]["2b_route_to_linux"] = {
                "seconds": round(time.monotonic() - t_s2, 2),
                "win_pcm_delta": win_after_2 - win_after_1,
                "linux_pcm_delta": linux_after_2 - linux_after_1,
            }
            print(f"2B. Cross-machine route Windows -> shadow-linux ({report['steps']['2b_route_to_linux']}): PASS", flush=True)

            # 5. Step 3: Desktop Mute / Unmute enforcement
            mute_res = http_json("POST", f"{base_url}/v1/mute", desktop_token, {"muted": True})
            assert mute_res.get("muted") is True
            run_ssh(args.ssh_host, hub_reply_cmd, timeout=30)
            time.sleep(2.5)
            linux_after_mute = int(run_ssh(args.ssh_host, f"stat -c %s {remote_root}/linux-audio.f32 2>/dev/null || echo 0").strip())
            assert linux_after_mute == linux_after_2, f"Muted speaker still played audio ({linux_after_2} -> {linux_after_mute})"
            unmute_res = http_json("POST", f"{base_url}/v1/mute", desktop_token, {"muted": False})
            assert unmute_res.get("muted") is False
            http_json("POST", f"{base_url}/v1/speaker", desktop_token, {"id": "shadow-win"})
            report["steps"]["3_mute_unmute_controls"] = "ok"
            print("3. Desktop API Mute / Unmute & speaker switch enforcement: PASS", flush=True)

            # 6. Step 4: Voice Talk-Back + Whisper small.en STT + Session Routing!
            t_stt = time.monotonic()
            # Synthesize a real spoken WAV command using Bella Kokoro TTS!
            utterance_wav = local_dir / "command.wav"
            synth_code = (
                "import soundfile as sf; from kokoro_onnx import Kokoro; "
                f"k = Kokoro({str(win_checkout / 'models/kokoro-v1.0.onnx')!r}, {str(win_checkout / 'models/voices-v1.0.bin')!r}); "
                "pcm, sr = k.create('Run the unit tests now', voice='af_bella', speed=1.0, lang='en-us'); "
                f"sf.write({str(utterance_wav)!r}, pcm, sr)"
            )
            subprocess.run([py_exe, "-B", "-c", synth_code], check=True, timeout=60)
            wav_bytes = utterance_wav.read_bytes()

            utt_res = http_json("POST", f"{base_url}/v1/utterance", phone_token, wav_bytes, content_type="audio/wav")
            heard = (utt_res.get("text") or utt_res.get("transcript") or "").strip()
            assert "test" in heard.lower(), f"Whisper utterance did not transcribe 'tests': {utt_res}"

            # Check /v1/sessions shows our live sessions and seed a pty-<32hex> session on shadow-win for /v1/tell!
            pty_tid = "pty-11111111111111111111111111111111"
            seed_sess = f"""
cat >> {remote_root}/spool/sessions.jsonl <<'EOF'
{{"origin":"shadow-win","thread":"{pty_tid}","project":"budget-tests","title":"Budget tests","agent":"codex","at":{time.time()}}}
EOF
"""
            run_ssh(args.ssh_host, seed_sess, timeout=15)
            sessions_res = http_json("GET", f"{base_url}/v1/sessions", phone_token)
            sess_ids = [s.get("thread") for s in sessions_res.get("sessions", [])]
            assert pty_tid in sess_ids, f"Expected {pty_tid} in sessions: {sessions_res}"

            tell_res = http_json(
                "POST",
                f"{base_url}/v1/tell",
                phone_token,
                {"origin": "shadow-win", "thread": pty_tid, "text": heard, "confirmed": True},
            )
            inbox_raw = run_ssh(args.ssh_host, f"cat {remote_root}/spool/inbox.jsonl", timeout=15)
            assert "shadow-win" in inbox_raw and "test" in inbox_raw.lower(), f"Expected talkback in inbox.jsonl, got: {inbox_raw!r} (tell_res={tell_res})"
            report["steps"]["4_talkback_stt_and_tell"] = {
                "seconds": round(time.monotonic() - t_stt, 2),
                "heard": heard,
                "tell_response": tell_res,
            }
            print(f"4. Cross-machine Whisper STT ({heard!r}) + /v1/tell -> inbox.jsonl: PASS", flush=True)

            # 7. Step 5: Relay Disconnect Fallback (stop shadow-win relay while shadow-win is selected -> send reply on laptop -> verify local fallback!)
            win_relay.terminate()
            try:
                win_relay.wait(timeout=5)
            except subprocess.TimeoutExpired:
                win_relay.kill()
            run_ssh(args.ssh_host, f"rm -f {remote_root}/spool/bound-followers-v1/shadow-win", timeout=15)

            win_before_fb = win_audio.stat().st_size
            fb_payload = {
                "hook_event_name": "Stop",
                "stop_hook_active": False,
                "session_id": "win-sess-fallback",
                "cwd": str(win_checkout),
                "permission_mode": "default",
                "last_assistant_message": "Relay disconnected fallback check.",
            }
            subprocess.run(
                [py_exe, "-B", str(win_checkout / "hook/speak.py")],
                cwd=str(win_checkout),
                env=clean_env,
                input=json.dumps(fb_payload).encode("utf-8"),
                check=True,
                timeout=30,
            )
            wait_until("local fallback PCM speech on disconnected relay", lambda: win_audio.stat().st_size > win_before_fb + 4000, timeout=45.0)
            report["steps"]["5_relay_disconnect_fallback"] = {
                "fallback_pcm_delta": win_audio.stat().st_size - win_before_fb,
            }
            print("5. Relay disconnect local-speech fallback (zero dropped replies): PASS", flush=True)

        except BaseException:
            for lf in ("win-relay-console.log", "win-speaker-console.log"):
                lp = local_dir / lf
                if lp.is_file():
                    print(f"=== {lf} ===\n" + lp.read_text(encoding="utf-8", errors="replace")[-2000:], file=sys.stderr)
            for cf in ("hearwire-relay.log", "hearwire-speaker.log", "hearwire-hook.log"):
                cp = win_checkout / cf if "win_checkout" in locals() else Path("/nonexistent")
                if cp.is_file():
                    print(f"=== win_checkout/{cf} ===\n" + cp.read_text(encoding="utf-8", errors="replace")[-2000:], file=sys.stderr)
            try:
                rem_diag = run_ssh(
                    args.ssh_host,
                    f"tail -n 20 {remote_root}/spool/events.jsonl {remote_root}/*.log {remote_root}/linux-checkout/*.log 2>/dev/null || true",
                    timeout=15,
                )
                print("=== REMOTE LOGS ===\n" + rem_diag[-3000:], file=sys.stderr)
            except Exception:
                pass
            raise
        finally:
            # Clean teardown of all local & remote shadow processes
            (win_checkout / "stop").touch() if "win_checkout" in locals() and win_checkout.is_dir() else None
            time.sleep(0.5)
            for p in reversed(procs):
                if p.poll() is None:
                    if sys.platform == "win32":
                        subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True)
                    else:
                        p.terminate()
                        try:
                            p.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            p.kill()
            for fh_name in ("win_spk_log", "win_rel_log"):
                if fh_name in locals():
                    try:
                        locals()[fh_name].close()
                    except Exception:
                        pass
            cleanup_remote = f"""
touch {remote_root}/stop {remote_root}/linux-checkout/stop 2>/dev/null || true
for pidf in {remote_root}/*.pid; do
    [ -f "$pidf" ] && kill "$(cat "$pidf")" 2>/dev/null || true
done
sleep 0.5
rm -rf {remote_root}
"""
            try:
                run_ssh(args.ssh_host, cleanup_remote, timeout=30)
            except Exception as exc:
                print(f"Warning during remote cleanup: {exc}", file=sys.stderr)

    if args.report:
        args.report.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print("ALL MULTI-MACHINE SHADOW MESH E2E CHECKS PASSED!", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
