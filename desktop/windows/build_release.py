"""Build the reproducible Windows tray launcher package and its SHA-256 list."""
import argparse
import hashlib
from pathlib import Path
import sys
import tomllib
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from desktop.windows.icon import APP_ICON


def build(output):
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    source = Path(__file__).with_name("release")
    files = {name: (source / name).read_text(encoding="utf-8-sig").encode("utf-8-sig")
             for name in ("Install.ps1", "Uninstall.ps1")}
    files["README.txt"] = (source / "README.txt").read_text(encoding="utf-8-sig").encode()
    files["Hearwire.ico"] = APP_ICON.read_bytes()
    files["VERSION.txt"] = f"Hearwire Tray {version}\n".encode()
    output.mkdir(parents=True, exist_ok=True)
    package = output / f"hearwire-tray-{version}-windows.zip"
    with ZipFile(package, "w") as archive:
        for name, data in sorted(files.items()):
            entry = ZipInfo(name, (2020, 1, 1, 0, 0, 0))
            entry.create_system = 3
            entry.external_attr = 0o100644 << 16
            archive.writestr(entry, data, compress_type=ZIP_DEFLATED, compresslevel=9)
    digest = hashlib.sha256(package.read_bytes()).hexdigest()
    (output / "SHA256SUMS.txt").write_bytes(f"{digest}  {package.name}\n".encode("ascii"))
    return package


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    print(build(parser.parse_args().output))
