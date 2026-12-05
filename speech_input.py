"""Offline model selection and optional two-language Whisper detection."""
from itertools import islice
from pathlib import Path

import privacy
from language import normalize_language


def _english_model_path(model):
    path = Path(model)
    if path.is_dir():
        return path
    try:
        from faster_whisper.utils import download_model

        path = Path(download_model(model, local_files_only=True))
        if (path / "tokenizer.json").is_file():
            return path
        raise FileNotFoundError(f"Missing tokenizer.json for local Whisper model {model}")
    except OSError as exc:
        if model != "small.en":
            raise FileNotFoundError(f"Whisper model {model} is unavailable in the local cache") from exc
        from language_packs import english_stt_path
        return english_stt_path()


def model_path(language, english_model):
    if language == "en":
        model = _english_model_path(english_model)
    else:
        from language_packs import stt_model_path
        model = stt_model_path()
    if not (model / "tokenizer.json").is_file():
        raise FileNotFoundError(f"Missing local Whisper tokenizer in {model}")
    return model


def load_model(language, english_model="small.en", *, device="auto"):
    """Load the offline model with the shared device policy."""
    from stt import SpeechToText

    service = SpeechToText(english_model, language, device=device)
    return service._load_model(model_path(language, english_model), language)


def clip_language(model, audio, configured, detect=False):
    if configured == "en" or not detect:
        return configured
    _, _, probabilities = model.detect_language(audio=audio)
    scores = dict(probabilities)
    return "en" if scores.get("en", 0) > scores.get(configured, 0) else configured


def request_language(value):
    if value is None:
        return None
    code = normalize_language(value, default=None)
    if code is None:
        raise ValueError("language must be en, es, zh or ja")
    return code


def event_language(event):
    return normalize_language(event.get("language") or event.get("_language") or event.get("lang"), default=None)


def session_names(sessions, target=None):
    """Prompt names in target and activity order, deduplicated before the cap."""
    def rank(row):
        identity = row.get("origin", ""), row.get("thread", "")
        return (identity != target, -(row.get("at") or 0), *identity,
                row.get("nick") or "", row.get("title") or "")

    ranked = sorted(sessions, key=rank)
    return list(dict.fromkeys(name for row in ranked
                              for name in (row.get("nick"), row.get("title")) if name))[:30]


def session_prompt(lang, names):
    prefix = {"en": "Agents: Claude, Codex. Sessions: ", "es": "Agentes: Claude, Codex. Sesiones: ",
              "ja": "エージェント：クロード、コーデックス。セッション：", "zh": "助手：克劳德、科德克斯。会话："}
    names = list(islice(names, 6))
    return (prefix[lang] + ", ".join(names) + ".")[:160] if names else None
