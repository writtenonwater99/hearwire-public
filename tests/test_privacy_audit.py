"""Tests for privacy hardening fixes and the safe fresh-install verification script."""
import importlib
import hashlib
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from argparse import Namespace
from types import SimpleNamespace

import pytest

import hub
import hub_retention
import hub_store
import privacy
import stt

from suite_support import WAIT_TIMEOUT


def test_privacy_sets_telemetry_opt_out_defaults(monkeypatch):
    monkeypatch.delenv("HF_HUB_DISABLE_TELEMETRY", raising=False)
    monkeypatch.delenv("DO_NOT_TRACK", raising=False)
    privacy.disable_telemetry()
    assert os.environ["HF_HUB_DISABLE_TELEMETRY"] == "1"
    assert os.environ["DO_NOT_TRACK"] == "1"


def test_privacy_preserves_explicit_user_env(monkeypatch):
    monkeypatch.setenv("HF_HUB_DISABLE_TELEMETRY", "0")
    monkeypatch.setenv("DO_NOT_TRACK", "0")
    privacy.disable_telemetry()
    assert os.environ["HF_HUB_DISABLE_TELEMETRY"] == "0"
    assert os.environ["DO_NOT_TRACK"] == "0"


def test_disable_onnx_telemetry_invokes_hook():
    called = []

    class FakeOrt:
        def disable_telemetry_events(self):
            called.append(True)

    privacy.disable_onnx_telemetry(FakeOrt())
    assert called == [True]


def test_retained_audio_inventory_and_confirmed_purge(tmp_path, monkeypatch, capsys):
    import diagnostics
    import hearwire

    audio = tmp_path / "inbox" / "audio"
    audio.mkdir(parents=True)
    wav = audio / "old.wav"
    wav.write_bytes(b"audio")
    keep = audio / "not-a-wave.txt"
    keep.write_bytes(b"data")
    old = tmp_path / "hearwire-spoken.log"
    old.write_bytes(b"old text")
    stamp = time.time() - privacy.OLD_LOG_S - 1
    os.utime(old, (stamp, stamp))
    rotated = tmp_path / "hearwire-relay.log.old"
    rotated.write_bytes(b"old relay")
    os.utime(rotated, (stamp, stamp))
    active = tmp_path / "hearwire-hook.log"
    active.write_bytes(b"active")
    monkeypatch.setattr(hearwire, "_privacy_roots", lambda: (tmp_path, tmp_path))
    monkeypatch.setattr(diagnostics, "report", lambda *a: {"next": None})
    monkeypatch.setattr(sys, "argv", ["hearwire", "doctor", "--json"])
    assert hearwire.main() == 0
    report = json.loads(capsys.readouterr().out)["privacy"]
    assert report == {"audio": {"count": 1, "bytes": 5}, "old_logs": {"count": 2, "bytes": 17}}

    monkeypatch.setattr(sys, "argv", ["hearwire", "privacy", "purge"])
    monkeypatch.setattr("builtins.input", lambda _: "no")
    assert hearwire.main() == 0
    assert wav.exists() and old.exists() and rotated.exists()
    monkeypatch.setattr("builtins.input", lambda _: "PURGE")
    assert hearwire.main() == 0
    assert not wav.exists() and not old.exists() and not rotated.exists()
    assert active.exists() and keep.exists()


def test_pair_refuses_redirect_and_qr_only_omits_plaintext(tmp_path, monkeypatch, capsys):
    import hub

    settings = Namespace(error="", settings={}, directory=str(tmp_path / "hub"))
    args = Namespace(cmd="hub", action="pair", name="Test phone", qr_only=True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    with pytest.raises(ValueError, match="private terminal"):
        hub.cli(args, settings)
    assert not (tmp_path / "hub").exists()

    links = []
    qr = SimpleNamespace(add_data=links.append, print_ascii=lambda tty: print("QR"))
    monkeypatch.setitem(sys.modules, "qrcode", SimpleNamespace(QRCode=lambda: qr))
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    assert hub.cli(args, settings) == 0
    link, = links
    token, = hub.parse_qs(hub.urlsplit(link).query)["token"]
    captured = capsys.readouterr()
    assert captured.out == "QR\n"
    assert token not in captured.err
    assert hub.authorized(tmp_path / "hub", "Bearer " + token)["name"] == "Test phone"


def test_pair_cli_shows_plaintext_only_with_explicit_flag(tmp_path, monkeypatch, capsys):
    from argparse import ArgumentParser

    import hub

    parser = ArgumentParser()
    hub.arguments(parser.add_subparsers(dest="cmd", required=True))
    settings = Namespace(error="", settings={}, directory=str(tmp_path))
    links = []
    qr = SimpleNamespace(add_data=links.append, print_ascii=lambda tty: print("QR"))
    monkeypatch.setitem(sys.modules, "qrcode", SimpleNamespace(QRCode=lambda: qr))
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    assert hub.cli(parser.parse_args(["hub", "pair", "--name", "First"]), settings) == 0
    assert capsys.readouterr().out == "QR\n"
    assert hub.cli(parser.parse_args(["hub", "pair", "--name", "Second", "--show-token"]), settings) == 0
    assert capsys.readouterr().out.splitlines() == [links[-1], "QR"]


def test_relay_log_has_a_size_cap(tmp_path, monkeypatch):
    from hook import remote_relay
    from hook.auxiliary_log import LOG_CAP

    path = tmp_path / "hearwire-relay.log"
    previous = b"x" * LOG_CAP
    path.write_bytes(previous)
    monkeypatch.setattr(remote_relay, "LOG", str(path))
    remote_relay.log("new relay entry")
    assert path.stat().st_size <= LOG_CAP
    assert path.with_suffix(".log.old").read_bytes() == previous
    assert path.read_text().endswith("new relay entry\n")


def test_catalog_ollama_probe_can_be_disabled(tmp_path, monkeypatch):
    import catalog

    monkeypatch.setenv("T3CODE_HOME", str(tmp_path))
    monkeypatch.setattr(catalog, "ollama_models", lambda: pytest.fail("Ollama was probed"))
    report = catalog.build({"summary": "off", "catalog_probe_ollama": False})
    assert report["local"] == [] and report["summary"]["mode"] == "off"


def test_stt_english_falls_back_to_verified_pack(tmp_path, monkeypatch):
    pack = tmp_path / "small.en"
    pack.mkdir()
    (pack / "tokenizer.json").write_text("{}", encoding="utf-8")

    loaded = []

    class FakeWhisperModel:
        def __init__(self, path, **kwargs):
            loaded.append((path, kwargs))

    class FakeFW:
        WhisperModel = FakeWhisperModel

        @staticmethod
        def download_model(model, local_files_only=False):
            assert local_files_only is True
            raise FileNotFoundError("no HF cache")

    import language_packs

    monkeypatch.setitem(sys.modules, "faster_whisper", FakeFW)
    monkeypatch.setitem(sys.modules, "faster_whisper.utils", FakeFW)   # speech_input imports download_model here
    monkeypatch.setattr(language_packs, "english_stt_path", lambda: pack)

    engine = stt.SpeechToText(model="small.en", language="en")
    engine._load_locked(language="en")
    assert loaded == [(str(pack), {"device": "cpu", "compute_type": "int8", "local_files_only": True})]


def test_hub_store_remote_command_sets_umask():
    cmd = hub_store.remote_command(".hearwire", "devices")
    assert cmd.startswith("umask 077; ")


@pytest.mark.skipif(os.name != "posix", reason="POSIX modes")
def test_h7_initialize_repairs_existing_hub_directory_modes(tmp_path):
    root = tmp_path / "hub"
    nested = root / "thread-registry" / "nested"
    nested.mkdir(parents=True)
    for path in (root, nested.parent, nested):
        path.chmod(0o755)
    hub_store.initialize(root)
    assert all(path.stat().st_mode & 0o777 == 0o700
               for path in (root, nested.parent, nested, root / "audio"))
    assert (root / "events.jsonl").stat().st_mode & 0o777 == 0o600


def test_hub_store_forget_removes_device_catalog(tmp_path):
    hub_store.initialize(tmp_path)
    with hub_store.locked(tmp_path):
        hub_store.register(tmp_path, "desk", "Desktop", "linux", "desktop", "ssh")
    catalog = tmp_path / "catalogs" / "desk.json"
    catalog.parent.mkdir(parents=True, exist_ok=True)
    catalog.write_text(json.dumps({"origin": "desk"}), encoding="utf-8")

    with hub_store.locked(tmp_path):
        hub_store.edit(tmp_path, "forget", "desk")
    assert not catalog.exists()


def test_verify_fresh_install_script_passes():
    script = Path(__file__).resolve().parents[1] / "tools" / "scripts" / "verify_fresh_install.py"
    proc = subprocess.run([sys.executable, "-B", str(script)], capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stdout + "\n" + proc.stderr
    assert "[PASS] dry_run_isolation:" in proc.stdout
    assert "[PASS] telemetry_and_temp_hub_network:" in proc.stdout


def test_hub_keeps_reply_text_only_for_live_delivery(tmp_path, monkeypatch):
    root = tmp_path / "hub"
    hub_store.initialize(root)
    hub_store.append_event(root, {"last_assistant_message": "private reply"})
    (root / "sessions.jsonl").write_text(json.dumps(
        dict(origin="desk", thread="thread", at=time.time(), last="private reply")) + "\n")
    (root / "render" / "utterance-stale.wav").write_bytes(b"raw audio")
    (root / "replies").mkdir(exist_ok=True)
    (root / "replies" / ("a" * 32 + ".json")).write_text("private reply")
    past = time.time() - hub_retention.EVENT_GRACE_S - 1
    os.utime(root / "events.jsonl", (past, past))
    hub.Hub(root, render_phone=False)
    assert (root / "events.jsonl").stat().st_size == 0
    assert "private reply" not in (root / "sessions.jsonl").read_text()
    assert hub_store.sessions(root)[0]["finished"]
    assert not list((root / "replies").iterdir())
    assert not list((root / "render").iterdir())


def test_hub_access_logs_omit_request_paths_and_query_parameters(tmp_path, capsys):
    service = hub.Hub(tmp_path, render_phone=False)
    digest = hashlib.sha256(b"paired").hexdigest()
    hub_store.write(tmp_path / "tokens.json", json.dumps({digest: {"device": "phone"}}))
    with hub.HubServer(("127.0.0.1", 0), hub.Handler) as server:
        server.hub = service
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            conn = HTTPConnection(*server.server_address, timeout=WAIT_TIMEOUT)
            conn.request("GET", "/v1/thread?origin=test-origin&thread=query-canary",
                         headers={"Authorization": "Bearer paired"})
            assert conn.getresponse().status == 404
            conn.close()
        finally:
            server.shutdown()
            worker.join(WAIT_TIMEOUT)
    assert capsys.readouterr().err == ""
