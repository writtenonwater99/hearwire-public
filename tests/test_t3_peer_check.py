"""The native probe uses private fixtures and always reports each case."""

import ast
from pathlib import Path

from tools.scripts import t3_peer_check as probe


def test_copy_executable_copies_only_bytes_and_sets_mode(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.write_bytes(b"fixture executable")
    target = tmp_path / "runtime" / "t3"
    chmod_calls = []
    chmod = Path.chmod

    def no_metadata(*args, **kwargs):
        raise AssertionError("executable staging must not copy file metadata")

    def record_chmod(path, mode):
        chmod_calls.append((path, mode))
        return chmod(path, mode)

    monkeypatch.setattr(probe.shutil, "copystat", no_metadata)
    monkeypatch.setattr(Path, "chmod", record_chmod)
    probe.copy_executable(source, target)
    assert target.read_bytes() == source.read_bytes()
    assert chmod_calls == [(target, 0o755)]


def test_mac_case_uses_running_interpreter_without_staging_system_binary(monkeypatch):
    monkeypatch.setattr(probe.sys, "platform", "darwin")

    def no_copy(*_):
        raise AssertionError("the macOS probe should not copy an executable")

    monkeypatch.setattr(probe, "copy_executable", no_copy)
    observed = []
    monkeypatch.setattr(probe, "check", lambda peer, exe, marker, allowed, **kw:
                        observed.append((exe, marker.parent.is_dir(), allowed, kw)))
    for allowed, wrong_pid in ((True, False), (False, False), (True, True)):
        probe.run_case(object(), allowed, wrong_pid)
    interpreter = Path(probe.sys.executable)
    assert observed == [
        (interpreter, True, True, {"wrong_pid": False, "fixture": True}),
        (interpreter, True, False, {"wrong_pid": False, "fixture": False}),
        (interpreter, True, False, {"wrong_pid": True, "fixture": True}),
    ]


def test_failed_case_does_not_stop_the_table(monkeypatch, capsys):
    monkeypatch.setattr(probe.sys, "platform", "darwin")

    def run_case(peer, allowed, wrong_pid):
        if allowed and not wrong_pid:
            raise PermissionError("stage failed\nfixture error")

    monkeypatch.setattr(probe, "run_case", run_case)
    assert probe.main() == 1
    assert capsys.readouterr().out.splitlines() == [
        "Case | Result", "--- | ---",
        "Allowed executable owns the socket | FAIL (PermissionError: stage failed fixture error)",
        "Unlisted executable owns the socket | PASS",
        "Marker PID does not own the socket | PASS",
    ]


def test_probe_import_chain_parses_as_python_39():
    script = Path(probe.__file__).resolve()
    root = script.parents[2] / "core"
    paths = (script, *(root / (name + ".py") for name in
                      ("t3_peer", "t3_adapter", "hub_store", "t3_text", "router_language")))
    for path in paths:
        ast.parse(path.read_text(encoding="utf-8"), filename=str(path), feature_version=(3, 9))
