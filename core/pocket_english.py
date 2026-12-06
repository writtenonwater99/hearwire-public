"""Load Pocket 4.0.1 English using only pinned local files.

Digests were measured from the installed wheel and its revision-specific local
HF snapshots. Gated cloning weights are not present in that reference cache.
"""
import hashlib
from importlib.resources import files
import os
from pathlib import Path
import stat
import tempfile

REPO = "models--kyutai--pocket-tts-without-voice-cloning"
PLAYBACK_BASE = "https://huggingface.co/kyutai/pocket-tts-without-voice-cloning/resolve/"
ASSETS = {
    "model.safetensors": ("a7056f505a4a8ca72d8b5fb1440071d6f1a35739", 219029196,
                          "4c56cbd171c63e8a26ea61f5d48b8a0cd8f3c51f4652c0ab9a19bfcced8c931d"),
    "tokenizer.json": ("00eac05ed3d16bdc3f6b5d598874019c34a89214", 245020,
                       "f498428e1eafee50492f7be13dc9bfafcfc12e508cd0eb1b01c92ecd5d8c6687"),
}
CONFIG_SHA256 = "8d0995b68708db77558b1a385df1fca7fd2f3d240da7619f864a9d37a7154af6"


def cached_asset(name, revision):
    cache_home = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
    home = Path(os.environ.get("HF_HOME", cache_home / "huggingface"))
    cache = Path(os.environ.get("HF_HUB_CACHE", os.environ.get("HUGGINGFACE_HUB_CACHE", home / "hub")))
    return cache / REPO / "snapshots" / revision / "languages" / "english" / name


def installed_directory(root):
    return root / "models" / "pocket-english-installed"


def _verify_asset(path, size, digest):
    with path.open("rb") as stream:
        if os.fstat(stream.fileno()).st_size != size or hashlib.file_digest(stream, "sha256").hexdigest() != digest:
            raise OSError(f"Pocket English checksum mismatch for {path.name}")


def verified_assets(root=None):
    root = Path(__file__).resolve().parents[1] if root is None else Path(root)
    assets = {}
    packaged = root / "models" / "pocket-english"
    for name, (revision, size, digest) in ASSETS.items():
        # A shipped model is self-contained. Never mix a partial or damaged pack with cache files.
        path = packaged / name
        if not packaged.exists():
            path = installed_directory(root) / name
            if not path.exists():
                path = cached_asset(name, revision)
        try:
            _verify_asset(path, size, digest)
        except FileNotFoundError as exc:
            raise FileNotFoundError(f"Missing pinned Pocket English asset {name} at {path}") from exc
        assets[name] = str(path.absolute())
    return assets


def install_assets(root):
    """Provision the pinned ungated playback model using the same verification as startup."""
    from install_paths import make_directory
    from verified_download import download

    try:
        verified_assets(root)
        return
    except OSError:
        if (root / "models" / "pocket-english").exists():
            raise
    directory = installed_directory(root)
    make_directory(directory)
    for name, (revision, size, digest) in ASSETS.items():
        path = directory / name
        try:
            _verify_asset(path, size, digest)
        except OSError:
            url = f"{PLAYBACK_BASE}{revision}/languages/english/{name}"
            download(url, path, sha256=digest, size=size, max_bytes=size)


# Authoring only. The gated cloning-enabled English weights named by the upstream config's
# weights_path (kyutai/pocket-tts@db04f0e6, languages/english/model.safetensors). Playback never
# loads them; voice export reads them only from an explicit local path the owner passes in.
CLONING_WEIGHTS = ("db04f0e653473e5c7333c69686ac92b7460b0c1d", 219029196,
                   "bc96b82436c5ec00d3118ef3b01bc3358423e1766ecae3dca0aeea84789e7d74")


def verified_cloning_weights(path):
    """Check an explicitly provided local copy of the pinned cloning weights."""
    revision, size, digest = CLONING_WEIGHTS
    text = os.fspath(path)
    if text.startswith(("//", "\\\\")) or "://" in text:
        raise ValueError("cloning weights must be a local file path")
    path = Path(text)
    try:
        with path.open("rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f"cloning weights must be a regular file: {path}")
            if info.st_size != size or hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                raise OSError(f"Pocket cloning weights do not match the pinned {revision[:8]} file at {path}")
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"Missing Pocket cloning weights at {path}") from exc
    return str(path.absolute())


def load_english_model(*, temp=None, require_cloning=False, cloning_weights=None):
    """Load playback weights, or (authoring only) the pinned cloning weights from ``cloning_weights``."""
    if require_cloning and cloning_weights is None:
        raise RuntimeError("Voice export requires --cloning-weights pointing at the pinned cloning-enabled "
                           "Pocket model (kyutai/pocket-tts languages/english/model.safetensors)")
    if cloning_weights is not None and not require_cloning:
        raise ValueError("cloning weights are only used for voice export")
    cloning = verified_cloning_weights(cloning_weights) if require_cloning else None
    assets = verified_assets()
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
    import yaml
    from pocket_tts import TTSModel

    raw = files("pocket_tts").joinpath("config/english.yaml").read_bytes()
    if hashlib.sha256(raw).hexdigest() != CONFIG_SHA256:
        raise ValueError("Unsupported Pocket English model configuration")
    config = yaml.safe_load(raw)
    # Without the fallback entry a cloning load fails loudly instead of quietly using playback weights.
    config["weights_path"] = cloning or assets["model.safetensors"]
    config.pop("weights_path_without_voice_cloning")
    config["flow_lm"]["lookup_table"]["tokenizer_path"] = assets["tokenizer.json"]
    with tempfile.TemporaryDirectory(prefix="hearwire-pocket-") as directory:
        local = Path(directory) / "english.yaml"
        local.write_text(yaml.safe_dump(config), encoding="utf8")
        model = TTSModel.load_model(config=local, temp=temp)
    if cloning:
        if not getattr(model, "has_voice_cloning", False):
            raise RuntimeError("Pocket did not enable voice cloning with the verified weights")
    else:
        model.has_voice_cloning = False
    return model
