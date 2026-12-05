"""Local speech engines for explicitly installed language packs (24 kHz mono)."""
from pathlib import Path
from functools import lru_cache
from importlib.resources import files
import json
import re
import tempfile

import privacy
from language import detect_language, normalize_language
from language_packs import tts_pack_path


def job_language(job, config):
    return normalize_language(job.get("language"), None) or detect_language(
        job.get("text", ""), config.get("language", "en"))


def _spanish(path):
    from pocket_tts import TTSModel
    import yaml

    config = yaml.safe_load(files("pocket_tts").joinpath("config/spanish.yaml").read_text(encoding="utf8"))
    config["weights_path"] = str(path / "model.safetensors")
    config.pop("weights_path_without_voice_cloning")
    config["flow_lm"]["lookup_table"]["tokenizer_path"] = str(path / "tokenizer.json")
    with tempfile.TemporaryDirectory(dir=path) as tmp:
        local = Path(tmp) / "spanish.yaml"
        local.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf8")
        model = TTSModel.load_model(config=local)
    state = model.get_state_for_audio_prompt(path / "lola.safetensors")

    def generate(text, speed):
        for chunk in model.generate_audio_stream(state, text):
            yield chunk.detach().cpu().numpy().reshape(-1)
    return generate


@lru_cache(maxsize=1)
def _lexicon():
    data = files("misaki.data")
    entries = json.loads(data.joinpath("us_silver.json").read_text(encoding="utf8"))
    entries.update(json.loads(data.joinpath("us_gold.json").read_text(encoding="utf8")))
    entries.setdefault("config", "kˈɑnfɪɡ")
    return entries


def _identifier(text):
    """Read camelCase, snake_case, acronyms and unknown symbols with Misaki phones."""
    lexicon = _lexicon()
    digits = "zero one two three four five six seven eight nine".split()
    sounds = []
    for word in re.findall(r"[A-Z]+(?=[A-Z][a-z]|[^A-Za-z]|$)|[A-Z]?[a-z]+|[A-Z]|[0-9]", text):
        if word.isdigit():
            word = digits[int(word)]
        phones = lexicon.get(word)
        if phones is None and not word.isupper():
            phones = lexicon.get(word.lower())
        if isinstance(phones, dict):
            phones = phones.get("DEFAULT")
        sounds.append(phones or " ".join(lexicon[ch.upper()] for ch in word))
    return " ".join(sounds)


def _chinese_frontend():
    import jieba
    # Build from the installed text dictionary in memory. Both jieba and
    # jieba.posseg use dt, including during lazy calls inside Misaki.
    with jieba.dt.lock:
        with jieba.dt.get_dict_file() as dictionary:
            jieba.dt.FREQ, jieba.dt.total = jieba.dt.gen_pfdict(dictionary)
        jieba.dt.initialized = True
    from misaki.zh import ZHG2P
    return ZHG2P(version="1.1", en_callable=_identifier)


def _kokoro(path, code):
    import numpy as np
    import onnxruntime as ort
    privacy.disable_onnx_telemetry(ort)

    if code == "ja":
        from kokoro_onnx.config import DEFAULT_VOCAB
        from misaki.cutlet import Cutlet
        frontend = Cutlet()
        vocab = DEFAULT_VOCAB
        model = path / "kokoro-v1.0.onnx"
        with np.load(path / "voices-v1.0.bin") as bank:
            styles = bank["jf_alpha"]
    else:
        frontend = _chinese_frontend()
        vocab = json.loads((path / "tokenizer.json").read_text(encoding="utf8"))["model"]["vocab"]
        model = path / "model.onnx"
        styles = np.fromfile(path / "zf_001.bin", dtype="<f4").reshape(-1, 1, 256)

    options = ort.SessionOptions()
    options.intra_op_num_threads = 4
    session = ort.InferenceSession(str(model), options, providers=["CPUExecutionProvider"])
    token_input = "tokens" if code == "ja" else "input_ids"

    def generate(text, speed):
        spans = re.split(r"([A-Za-z][A-Za-z0-9_]*)", text)
        phones = " ".join(_identifier(span) if i % 2 else frontend(span)[0]
                         for i, span in enumerate(spans) if span.strip())
        tokens = [vocab[p] for p in phones if p in vocab]
        for start in range(0, len(tokens), 510):
            part = tokens[start:start + 510]
            audio, *_ = session.run(None, {token_input: np.array([[0, *part, 0]], np.int64),
                                           "style": styles[len(part) - 1],
                                           "speed": np.array([speed], np.float32)})
            yield audio.reshape(-1)
    return generate


@lru_cache(maxsize=1)
def _engine(code):
    path = tts_pack_path(code)
    try:
        return _spanish(path) if code == "es" else _kokoro(path, code)
    except ImportError as exc:
        raise RuntimeError(f"Language dependencies unavailable. Run hearwire lang add {code}") from exc


def synthesize(text, code, speed=1.0):
    yield from _engine(code)(text, speed)
