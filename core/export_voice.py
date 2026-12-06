"""Export a Pocket TTS conditioning state from a local audio prompt.

Authoring only: needs an explicit local copy of the pinned cloning-enabled weights
(--cloning-weights). Prints the state's SHA-256 and size for a private voice import.
"""
if __name__ == "__main__":  # run by path from core/: hook/ and desktop/ live at the checkout root
    import sys as _sys
    from os.path import abspath as _abspath, dirname as _dirname
    if _dirname(_dirname(_abspath(__file__))) not in _sys.path:
        _sys.path.insert(1, _dirname(_dirname(_abspath(__file__))))
import argparse
import hashlib
import os
from pathlib import Path
import tempfile
import time


ROOT = Path(__file__).resolve().parents[1]


def render_kokoro_prompt(kokoro, text, styles, language, entry):
    """Render a reference prompt at the catalog's per-voice Kokoro speed."""
    style = sum(weight * kokoro.get_voice_style(name) for name, weight in styles.items())
    return kokoro.create(text, voice=style, speed=entry.get("prompt_speed", 1.0), lang=language)


def export_voice(model, sample, destination):
    """Verify the state can be reloaded before installing it without clobbering."""
    from pocket_tts import export_model_state

    sample, destination = Path(sample), Path(destination)
    if destination.suffix != ".safetensors":
        raise ValueError("expected a .safetensors destination")
    if destination.exists():
        raise FileExistsError(destination)
    if not model.has_voice_cloning:
        raise RuntimeError("Pocket TTS voice export requires the cloning-enabled weights")
    state = model.get_state_for_audio_prompt(sample)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".voice-export-") as work:
        staged = Path(work) / destination.name
        export_model_state(state, staged)
        model.get_state_for_audio_prompt(staged)
        os.link(staged, destination)
    return destination


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sample", nargs="?", type=Path, default=ROOT / "audition/kokoro_af_bella.wav")
    parser.add_argument("name", nargs="?", help="state name in the checkout's voices directory")
    parser.add_argument("--output", type=Path, help="explicit destination for the exported state")
    parser.add_argument("--cloning-weights", type=Path, required=True, metavar="PATH",
                        help="local kyutai/pocket-tts languages/english/model.safetensors (pinned digest)")
    args = parser.parse_args()
    if args.output is not None and args.name is not None:
        parser.error("use a name or --output")
    name = args.name or "bella"
    if Path(name).name != name or name in (".", ".."):
        parser.error("name must be a filename stem")
    destination = args.output or ROOT / "voices" / (name + ".safetensors")
    if destination.exists():
        parser.error(f"state already exists: {destination}")
    from pocket_english import load_english_model

    started = time.perf_counter()
    try:
        model = load_english_model(require_cloning=True, cloning_weights=args.cloning_weights)
    except (OSError, RuntimeError, ValueError) as exc:
        parser.error(str(exc))
    path = export_voice(model, args.sample, destination)
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    print(f"exported {path} ({path.stat().st_size // 1024} KB) in {time.perf_counter() - started:.1f}s")
    print(f"sha256 {digest}")
    print(f"size {path.stat().st_size}")


if __name__ == "__main__":
    main()
