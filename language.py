"""Lightweight language selection shared by hooks, CLI, speaker and hub."""
import re
import unicodedata

LANGUAGES = {"en": "English", "es": "Español", "zh": "简体中文", "ja": "日本語"}
_KANA = re.compile(r"[\u3041-\u3096\u30a1-\u30fa]")
_HAN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\U00020000-\U000323af]")
_SIMPLIFIED = re.compile("[这们过吗测试请为与时现还让已将关对发权说删]")
_CODE = re.compile(r"```[\s\S]*?```|`[^`\n]+`|https?://\S+")
_LATIN = re.compile(r"[a-záéíóúñü]+")
_ENGLISH = frozenset(
    "a an are as at been but by can changed check complete done error file fixed for from have hello "
    "i in is it new now of on passed ready removed reply run running so test tests thank thanks that "
    "the then there they this to updated use was we were will with work working you your".split()
)
_SPANISH = frozenset(
    "archivo ahora antes arreglé bien cambios cambiado con como creé cuando de del desde donde el "
    "ella en esta estamos están este esto fue ha hay hecho hoy la las listo lista los luego más "
    "no nuevas nuevo para pasar pasaron pero por pruebas que quedó se sin sobre son su también "
    "todo todas todos trabajo un una uno y ya".split()
)
_SPANISH_MARKS = re.compile("[¿¡ñáéíóúü]")


def normalize_language(value, default="en"):
    if isinstance(value, str):
        code = re.split("[-_]", value.strip().lower(), maxsplit=1)[0]
        if code in LANGUAGES:
            return code
    return default


def detect_language(text, preferred="en"):
    preferred = normalize_language(preferred)
    content = _CODE.sub(" ", unicodedata.normalize("NFKC", text if isinstance(text, str) else "")).casefold()
    if _KANA.search(content):
        return "ja"
    han = _HAN.findall(content)
    if han:
        # A short label such as 更新 could be either language. Prefer Japanese
        # only for such labels without a strong Mandarin script clue.
        return "ja" if preferred == "ja" and len(han) <= 4 and not _SIMPLIFIED.search(content) else "zh"
    words = _LATIN.findall(content)
    english = sum(word in _ENGLISH for word in words)
    spanish = sum(word in _SPANISH for word in words) + bool(_SPANISH_MARKS.search(content))
    if english != spanish:
        return "en" if english > spanish else "es"
    return "es" if preferred == "es" else "en"


def language_budget(limit, lang):
    """Convert an English character limit to one with a similar speaking time."""
    scale = {"zh": 0.45, "ja": 0.45, "es": 1.1}.get(normalize_language(lang), 1)
    return max(1, round(limit * scale)) if limit > 0 else limit
