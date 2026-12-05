"""Stdlib message catalogs for the interactive CLI."""
import json
import locale
import os
from functools import lru_cache
from pathlib import Path

from language import normalize_language


@lru_cache
def catalog(code):
    code = normalize_language(code)
    return json.loads(Path(__file__).with_name(code + ".json").read_text(encoding="utf-8"))


def ui_language(settings, env=None):
    env = os.environ if env is None else env
    for value in (settings.get("ui_lang"), env.get("HEARWIRE_LANG"),
                  env.get("LC_ALL") or env.get("LC_MESSAGES") or env.get("LANG")):
        if code := normalize_language(value, None):
            return code
        if isinstance(value, str) and value.split(".", 1)[0] in ("C", "POSIX"):
            return "en"
    try:
        return normalize_language(locale.getlocale()[0])
    except ValueError:
        return "en"


def translator(settings):
    messages = catalog(ui_language(settings))

    def translate(key, **fields):
        template = messages.get(key) or catalog("en").get(key, key)
        return template.format(**fields) if fields else template

    return translate
