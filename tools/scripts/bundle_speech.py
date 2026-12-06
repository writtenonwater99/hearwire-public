"""Stage verified English playback assets in a private Hearwire release directory."""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(Path(ROOT, "core"))]
from install_user import MODELS
from pocket_english import ASSETS, verified_assets
from verified_download import publish
from voices import VoiceLibrary


def bundle(source, destination):
    source, destination = Path(source), Path(destination)
    if source.resolve() == destination.resolve():
        raise ValueError("Use a separate release staging directory")
    library = VoiceLibrary(source, checkout=source)
    assets = []
    for row in json.loads((source / "voices/catalog.json").read_text(encoding="utf8"))["voices"]:
        entry = library.entry(row["id"])
        try:
            path = library.state_path(entry["id"])
        except FileNotFoundError:
            if entry["id"] == "bella":
                raise
            continue
        name = entry.get("filename", entry["id"] + ".safetensors")
        assets.append((path, Path("voices") / name, entry["sha256"], entry["size"]))
    for name, path in verified_assets(source).items():
        _, size, digest = ASSETS[name]
        assets.append((Path(path), Path("models/pocket-english") / name, digest, size))
    for name, (digest, size) in MODELS.items():
        assets.append((source / "models" / name, Path("models") / name, digest, size))
    for path, relative, digest, size in assets:
        target = destination / relative
        with path.open("rb") as stream:
            publish(stream, target, sha256=digest, size=size, max_bytes=size)
    return [relative for _, relative, _, _ in assets]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=ROOT, help="Hearwire checkout with installed speech assets")
    parser.add_argument("--release-dir", type=Path, required=True, help="directory being packaged as the app")
    args = parser.parse_args()
    for path in bundle(args.source, args.release_dir):
        print(path.as_posix())
