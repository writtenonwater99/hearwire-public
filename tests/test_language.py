import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

import language_cli
from language import detect_language, language_budget, normalize_language
from locales import catalog, translator, ui_language


@pytest.mark.parametrize(("text", "preferred", "expected"), [
    ("The tests passed and the reply is ready.", "es", "en"),
    ("Ya pasaron las pruebas y la función quedó lista.", "en", "es"),
    ("`公開` is the label we updated.", "ja", "en"),
    ("测试通过，已更新 `run_tests()`。", "en", "zh"),
    ("`run_tests()` を実行しました。", "zh", "ja"),
    ("ﾃｽﾄは成功しました。", "en", "ja"),
    ("動作確認", "ja", "ja"),
    ("测试通过，已更新 `run_tests()`。", "ja", "zh"),
    ("Hello!", "es", "en"),
])
def test_reply_language(text, preferred, expected):
    assert detect_language(text, preferred) == expected


def test_locale_codes_and_budgets():
    assert normalize_language("zh-Hans") == "zh"
    assert normalize_language("ja_JP") == "ja"
    assert normalize_language("fr-FR") == "en"
    assert [language_budget(480, code) for code in ("en", "es", "zh", "ja")] == [480, 528, 216, 216]
    assert language_budget(1, "zh") == 1


def test_catalogs_share_keys_and_fields():
    import string

    def fields(value):
        return {field for _, field, _, _ in string.Formatter().parse(value) if field}

    for code in ("es", "zh", "ja"):
        assert catalog(code).keys() == catalog("en").keys()
        assert all(fields(value) == fields(catalog("en")[key]) for key, value in catalog(code).items())
    assert ui_language({"ui_lang": "ja", "language": "en"}, {"HEARWIRE_LANG": "es"}) == "ja"
    assert ui_language({"ui_lang": "system"}, {"HEARWIRE_LANG": "es", "LANG": "zh_CN.UTF-8"}) == "es"
    assert ui_language({}, {"LANG": "zh_CN.UTF-8"}) == "zh"
    assert ui_language({}, {"LC_ALL": "C", "LANG": "zh_CN.UTF-8"}) == "en"


def test_lang_set_preserves_other_local_settings(tmp_path, monkeypatch):
    path = tmp_path / "config.local.json"
    path.write_text(json.dumps({"ui_lang": "es", "other": {"enabled": True}}), encoding="utf-8")
    monkeypatch.setenv("HEARWIRE_CONFIG", str(path))
    root = Path(__file__).resolve().parents[1]
    refused = subprocess.run([sys.executable, str(root / "hearwire.py"), "lang", "set", "ja"],
                             capture_output=True, encoding="utf-8", input="")
    assert refused.returncode == 1 and "GPU" in refused.stdout          # heavier: asks first
    assert "language" not in json.loads(path.read_text(encoding="utf-8"))
    run = subprocess.run([sys.executable, str(root / "hearwire.py"), "lang", "set", "ja", "--yes"],
                         capture_output=True, encoding="utf-8", check=True)
    assert "Idioma de voz preferido: 日本語." in run.stdout
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "ui_lang": "es", "other": {"enabled": True}, "language": "ja",
    }


def test_lang_set_keeps_unreadable_config(tmp_path):
    path = tmp_path / "config.local.json"
    path.write_text("[", encoding="utf-8")
    with pytest.raises(ValueError):
        language_cli.save_language(path, "ja")
    assert path.read_text(encoding="utf-8") == "["


def test_lang_add_and_list_do_not_change_the_preferred_language(monkeypatch, capsys):
    installed = set()
    monkeypatch.setitem(sys.modules, "language_packs", SimpleNamespace(
        install_pack=installed.add, pack_installed=installed.__contains__))
    routing = SimpleNamespace(settings={"language": "zh", "ui_lang": "ja"})
    tr = translator(routing.settings)
    assert language_cli.cli(SimpleNamespace(action="add", code="es"), routing, tr) == 0
    assert language_cli.cli(SimpleNamespace(action="list"), routing, tr) == 0
    out = capsys.readouterr().out
    assert "es  Español  利用可能" in out
    assert "zh  简体中文 (優先)  パックが必要" in out
    assert installed == {"es"}


def test_latin_reply_override_is_carried_to_spool(monkeypatch):
    import hearwire

    jobs = []
    monkeypatch.setattr(hearwire.speak, "defer", lambda *args: False)
    monkeypatch.setattr(hearwire.speak, "forward_if_owned_elsewhere", lambda *args: False)
    monkeypatch.setattr(hearwire.speak, "enqueue", lambda *args, **job: jobs.append(job))
    hearwire.deliver({"version": 1, "text": "API", "language": "es"})
    assert jobs[0]["language"] == "es"
    with pytest.raises(ValueError, match="language must"):
        hearwire.deliver({"version": 1, "text": "API", "language": "fr"})


def test_json_doctor_passes_english_report_through(monkeypatch, capsys):
    import diagnostics
    import hearwire

    report = {"next": "tool.uv", "detail": "Install uv", "fix": {"commands": ["uv --version"]}}
    monkeypatch.setattr(diagnostics, "report", lambda *args: report)
    monkeypatch.setattr(hearwire.routing, "settings", {"ui_lang": "zh"})
    monkeypatch.setattr(sys, "argv", ["hearwire", "doctor", "--json"])
    assert hearwire.main() == 1
    assert json.loads(capsys.readouterr().out) == report


def test_only_english_is_light():
    assert language_cli.requirements("en") == dict(heavy=False, gpu_recommended=False, download_mb=0)
    zh = language_cli.requirements("zh")
    assert zh["heavy"] and zh["gpu_recommended"] and zh["local_only"] and zh["download_mb"] > 1600
