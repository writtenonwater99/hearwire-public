"""Check the mobile host's local imports against the distribution manifest."""
import ast
from pathlib import Path
import tomllib


def test_mobile_runtime_dependencies_are_packaged():
    root = Path(__file__).resolve().parents[1] / "core"
    config = tomllib.loads((root.parent / "pyproject.toml").read_text(encoding="utf8"))["tool"]["setuptools"]
    published = set(config["py-modules"])
    pending = ["hub", "hearwire", "managed_host", "conversation_grants", "speaker", "policy_job", "inbox_relay"]
    visited = set()
    while pending:
        name = pending.pop()
        if name in visited:
            continue
        visited.add(name)
        assert name in published, f"{name}.py is missing from the wheel"
        source = (root / (name + ".py")).read_text(encoding="utf-8-sig")
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                imported = [entry.name for entry in node.names]
            elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
                imported = [node.module]
            else:
                continue
            for module in imported:
                first = module.split(".")[0]
                if first not in visited and (root / (first + ".py")).is_file():
                    pending.append(first)


def test_windows_tray_top_level_imports_are_packaged():
    """The tray (desktop/windows) imports speaker-side modules such as sound_mix and audio_route."""
    root = Path(__file__).resolve().parents[1]
    config = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf8"))["tool"]["setuptools"]
    published = set(config["py-modules"])
    missing = set()
    for path in (root / "desktop" / "windows").glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8-sig"))):
            names = ([entry.name for entry in node.names] if isinstance(node, ast.Import) else
                     [node.module] if isinstance(node, ast.ImportFrom) and not node.level and node.module else [])
            for module in names:
                first = module.split(".")[0]
                if (root / (first + ".py")).is_file() and first not in published:
                    missing.add(f"{path.name} -> {first}")
    assert not missing
    assert "mix_preview_voice.wav" in config["package-data"]["desktop.windows"]
