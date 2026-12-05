"""Spoken markdown markers and numeric forms for supported reply languages."""
import re

MARKERS = {
    "en": ("code block", "link", "a table of %d rows", "hash"),
    "es": ("bloque de código", "enlace", "tabla de %d filas", "huella"),
    "zh": ("代码块", "链接", "%d行的表格", "哈希"),
    "ja": ("コードブロック", "リンク", "%d行の表", "ハッシュ"),
}


_LOCAL_DATE_RE = re.compile(r"(?<![0-9A-Za-z])(20\d{2})-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])(?![0-9A-Za-z])")
_CURRENCY = {
    "es": {"$": "dólares", "€": "euros", "¥": "yenes"},
    "zh": {"$": "美元", "€": "欧元", "¥": "元"},
    "ja": {"$": "ドル", "€": "ユーロ", "¥": "円"},
}
_ES_MONTHS = "enero febrero marzo abril mayo junio julio agosto septiembre octubre noviembre diciembre".split()
_FULLWIDTH = str.maketrans({n: n - 0xfee0 for start, end in ((0xff10, 0xff19), (0xff21, 0xff3a),
                                                              (0xff41, 0xff5a)) for n in range(start, end + 1)})


def localized_numbers(text, lang):
    def date(match):
        year, month, day = map(int, match.groups())
        if lang == "es":
            return f"{day} de {_ES_MONTHS[month - 1]} de {year}"
        return f"{year}年{month}月{day}日"
    text = _LOCAL_DATE_RE.sub(date, text.translate(_FULLWIDTH))
    text = re.sub(r"([$€¥])(\d+(?:[,.]\d+)*)",
                  lambda m: m[2] + " " + _CURRENCY[lang][m[1]], text)
    return text
