"""Pinned speech assets. Downloads occur only during explicit installation."""

from functools import lru_cache
from importlib.metadata import PackageNotFoundError, version
from importlib.util import find_spec
import os
import subprocess
import sys
from time import monotonic
from pathlib import Path
import hashlib
import shutil
import verified_download

ROOT = Path.home() / ".hearwire" / "packs"
PICKER_REFRESH_S = 30

SMALL_BASE = "https://huggingface.co/Systran/faster-whisper-small.en/resolve/e0e3c0a16c844a994ca4d6d1318ce35f68236052/"
SMALL_EN = (
    (SMALL_BASE + "config.json", "config.json", 2657,
     "666a9605530ac1f61fa8177f3702b4dacec9966749e42610839fcc32661d5fae"),
    (SMALL_BASE + "model.bin", "model.bin", 483545366,
     "62b2a45b05ee59acb4a5341b33ee35e041395d378d418a18acfe4c9e768ee37a"),
    (SMALL_BASE + "tokenizer.json", "tokenizer.json", 2128466,
     "929c5252409436dce1b38a75d1abbcb5e132d170d8e324e4e04ed915fa2d22df"),
    (SMALL_BASE + "vocabulary.txt", "vocabulary.txt", 422309,
     "ff77588746d3a2595d32ab5b69ffd7b95ce2441ac57533cb66fc3eb575a115cf"),
)

STT_BASE = "https://huggingface.co/mobiuslabsgmbh/faster-whisper-large-v3-turbo/resolve/0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf/"
STT = (
    (STT_BASE + "config.json", "config.json", 2263,
     "b0253ea6c0d3bea6b1e19e91a02acfd3b53f4467362efcb5a3e6b16c9b3a9b7e"),
    (STT_BASE + "model.bin", "model.bin", 1617884929,
     "e76620f83d5f5b69efd3d87e3dc180c1bd21df9fbebacfd4335e5e1efcc018da"),
    (STT_BASE + "preprocessor_config.json", "preprocessor_config.json", 340,
     "7ccc62c6f2765af1f3b46c00c9b5894426835a05021c8b9c01eecb6dfb542711"),
    (STT_BASE + "tokenizer.json", "tokenizer.json", 2710337,
     "297b13372ac43916285644fb9687add3cc62ee2a1adb60da3dc25cc94c1871fd"),
    (STT_BASE + "vocabulary.json", "vocabulary.json", 1068114,
     "c69260f2ab26d659b7c398f9a2b2b48ed0df16c3b47d7326782fd9cba71690c1"),
)

ZH_BASE = "https://huggingface.co/onnx-community/Kokoro-82M-v1.1-zh-ONNX/resolve/6cc0f0d2ebe369a68b0df87c2b65c1af8c0ac3e3/"
ZH = (
    (ZH_BASE + "onnx/model.onnx", "model.onnx", 339369442,
     "94b973941b1852754f979be5d5e20be666d5c81d9bb886b88ae1dc85c9b895ca"),
    (ZH_BASE + "tokenizer.json", "tokenizer.json", 4944,
     "5715a60b09d5e4b9074435d68c6ccd5675b9d48b220e109fdea3cda681e23d15"),
    (ZH_BASE + "voices/zf_001.bin", "zf_001.bin", 522240,
     "0a89ec12bb93fb9c74077924daf02568baad64e1f869389f5aaee01a386035f8"),
)

ES_BASE = "https://huggingface.co/kyutai/pocket-tts-without-voice-cloning/resolve/1e08e6a23401048648a9fdcfde2f89348215c2a7/"
ES = (
    (ES_BASE + "languages/spanish/embeddings/lola.safetensors", "lola.safetensors", 5457720,
     "967b8f08639345ff5ad1a912a5542fe421518c3f80b87d52078c6726348ab1e7"),
    (ES_BASE + "languages/spanish/model.safetensors", "model.safetensors", 219029196,
     "c4988ff376692f2ab1e85b17350755b08f16e49c0b5f0de8b271efa9abd71de7"),
)

ESTOK_BASE = "https://huggingface.co/kyutai/pocket-tts-without-voice-cloning/resolve/4e1e0a3e611c51c0b4ed8174fc10f32a54644303/"
ESTOK = (
    (ESTOK_BASE + "languages/spanish/tokenizer.json", "tokenizer.json", 246610,
     "9ade09bbdc64ab2b59952b90773fa0890b780ece4fd5aef0d36a00c6ad5f0531"),
)

JA_BASE = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/"
JA = (
    (JA_BASE + "kokoro-v1.0.onnx", "kokoro-v1.0.onnx", 325532387,
     "7d5df8ecf7d4b1878015a32686053fd0eebe2bc377234608764cc0ef3636a6c5"),
    (JA_BASE + "voices-v1.0.bin", "voices-v1.0.bin", 28214398,
     "bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d"),
)
FILES = {"en": (), "es": ES + ESTOK, "ja": JA, "zh": ZH}
MODULES = {"ja": ("misaki", "fugashi", "unidic_lite", "mojimoji", "jaconv"),
           "zh": ("misaki", "jieba", "cn2an", "pypinyin", "pypinyin_dict")}


def _valid(path, asset):
    try:
        with path.open("rb") as stream:
            if os.fstat(stream.fileno()).st_size != asset[2]:
                return False
            return hashlib.file_digest(stream, "sha256").hexdigest() == asset[3]
    except FileNotFoundError:
        return False


def _ensure(directory, asset, reuse=None):
    url, name, size, digest = asset
    path = directory / name
    if _valid(path, asset):
        return
    # pathlib applies mode only to the final component of mkdir(parents=True).
    missing = [directory]
    while not missing[-1].parent.exists():
        missing.append(missing[-1].parent)
    for folder in reversed(missing):
        folder.mkdir(mode=0o700, exist_ok=True)
    source = reuse / name if reuse else None
    if source and _valid(source, asset):
        with source.open("rb") as f:
            verified_download.publish(f, path, sha256=digest, size=size, max_bytes=size)
    else:
        verified_download.download(url, path, sha256=digest, size=size, max_bytes=size)


def stt_model_path() -> Path:
    path = ROOT / "large-v3-turbo"
    if not all(_valid(path / asset[1], asset) for asset in STT):
        raise FileNotFoundError("Shared multilingual Whisper model missing or damaged. Run hearwire lang add es, ja or zh.")
    return path


def english_stt_path() -> Path:
    path = ROOT / "small.en"
    if not all(_valid(path / asset[1], asset) for asset in SMALL_EN):
        raise FileNotFoundError("English Whisper model is missing or damaged. Run hearwire lang add en.")
    return path


class SpeechPackUnavailable(FileNotFoundError):
    """The selected language's pinned speech assets are absent or damaged."""


def tts_pack_path(code):
    path = ROOT / code
    if not all(_valid(path / asset[1], asset) for asset in FILES[code]):
        raise SpeechPackUnavailable(f"Speech pack missing or damaged. Run hearwire lang add {code}")
    return path


@lru_cache(maxsize=2)
def _locked_versions(code):
    # These exports have identical version pins on all three installer platforms.
    lock = Path(__file__).resolve().parent / "locales" / f"{code}.lock"
    return tuple(line.split()[0].split("==") for line in lock.read_text().splitlines()
                 if line and line[0].isalnum())


def pack_dependencies_ready(code):
    if code not in MODULES:
        return True
    for name, expected in _locked_versions(code):
        try:
            if version(name) != expected:
                return False
        except PackageNotFoundError:
            return False
    return all(find_spec(name) for name in MODULES.get(code, ()))


def pack_installed(code):
    if code == "en":
        return True
    if code not in FILES:
        return False
    try:
        tts_pack_path(code)
        stt_model_path()
    except FileNotFoundError:
        return False
    return pack_dependencies_ready(code)


def pack_stamp(code):
    """Return the pack and STT stamp with whether it can safely be reused."""
    assets = FILES.get(code)
    if assets is None:
        return None
    root = ROOT
    voice, stt = root / code, root / "large-v3-turbo"
    paths = (root, voice, stt, *(voice / asset[1] for asset in assets), *(stt / asset[1] for asset in STT))
    try:
        stats = [path.stat() for path in paths]
    except FileNotFoundError:
        return None
    identity = tuple((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns) for info in stats)
    if os.name != "nt":
        return identity, True
    # Python's st_ctime on Windows can be creation time. Use NTFS metadata
    # change time, which also notices an in-place edit that restores mtime.
    read_change_time = _windows_change_time_reader()
    changes = tuple(read_change_time(path) for path in paths)
    return (identity, changes), all(changes)


@lru_cache(maxsize=1)
def _windows_change_time_reader():
    import ctypes as c
    from ctypes import wintypes as w

    class FileBasicInfo(c.Structure):
        _fields_ = [("created", c.c_longlong), ("accessed", c.c_longlong),
                    ("written", c.c_longlong), ("changed", c.c_longlong), ("attributes", w.DWORD)]

    kernel = c.WinDLL("kernel32", use_last_error=True)
    open_path = kernel.CreateFileW
    open_path.argtypes = (w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE)
    open_path.restype = w.HANDLE
    volume = kernel.GetVolumeInformationByHandleW
    volume.argtypes = (w.HANDLE, w.LPWSTR, w.DWORD, w.LPDWORD, w.LPDWORD, w.LPDWORD, w.LPWSTR, w.DWORD)
    volume.restype = w.BOOL
    basic = kernel.GetFileInformationByHandleEx
    basic.argtypes = (w.HANDLE, c.c_int, c.POINTER(FileBasicInfo), w.DWORD)
    basic.restype = w.BOOL
    close = kernel.CloseHandle
    close.argtypes = (w.HANDLE,)
    close.restype = w.BOOL

    def change_time(path):
        # Read attributes, share read/write/delete, open existing, allow directories.
        handle = open_path(str(path), 0x80, 7, None, 3, 0x02000000, None)
        if handle == w.HANDLE(-1).value:
            return None
        try:
            filesystem = c.create_unicode_buffer(16)
            if not volume(handle, None, 0, None, None, None, filesystem, len(filesystem)) or filesystem.value != "NTFS":
                return None
            info = FileBasicInfo()
            return (info.changed or None) if basic(handle, 0, c.byref(info), c.sizeof(info)) else None
        finally:
            close(handle)

    return change_time


def installed_choices():
    """Cached picker hints. The setter verifies the selected pack before use."""
    root = ROOT
    if (root_stamp := _directory_stamp(root)) is None:
        return ["en"]
    folders = ("large-v3-turbo", *(code for code in FILES if code != "en"))
    stamps = (root_stamp, *(_directory_stamp(root / code) for code in folders))
    # Periodically recheck in-place edits and dependency changes, which can leave
    # directory timestamps unchanged.
    return list(_installed_choices(root, stamps, int(monotonic() // PICKER_REFRESH_S)))


def _directory_stamp(path):
    try:
        info = path.stat()
        return info.st_ino, info.st_mtime_ns
    except OSError:
        return None


@lru_cache(maxsize=1)
def _installed_choices(root, _stamps, _window):
    result = ["en"]
    for code, assets in FILES.items():
        if code == "en":
            continue
        try:
            files = [(root / code / asset[1], asset[2]) for asset in assets]
            files += [(root / "large-v3-turbo" / asset[1], asset[2]) for asset in STT]
            if all(path.stat().st_size == size for path, size in files) and pack_dependencies_ready(code):
                result.append(code)
        except (OSError, ImportError):
            continue
    return tuple(result)


def install_pack(code):
    if code not in FILES:
        raise ValueError(f"Unknown language pack {code!r}")
    if code == "en":
        for asset in SMALL_EN:
            _ensure(ROOT / "small.en", asset)
        return
    if not pack_dependencies_ready(code):
        uv = shutil.which("uv")
        installer = [uv, "pip", "install", "--python", sys.executable] if uv else [sys.executable, "-m", "pip", "install"]
        lock_dir = Path(__file__).resolve().parent / "locales"
        options = ["--require-hashes", "--no-build-isolation", "--no-deps"]
        for lock in ("install.lock", f"{code}.lock"):
            subprocess.run(installer + options + ["-r", str(lock_dir / lock)], check=True)
    for asset in STT:
        _ensure(ROOT / "large-v3-turbo", asset)
    for asset in FILES[code]:
        _ensure(ROOT / code, asset, Path(__file__).resolve().parents[1] / "models" if code == "ja" else None)
    _installed_choices.cache_clear()
    try:
        os.utime(ROOT, None)  # Notify a running hub even if only dependencies were repaired.
    except OSError:
        pass  # The periodic refresh also picks up changes on read-only pack volumes.
