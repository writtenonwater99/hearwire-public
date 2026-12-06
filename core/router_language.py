"""Unicode address matching and localized talk-back grammar. Never normalize message bodies."""
import json
from pathlib import Path
import re
import unicodedata

CJK = r"\u3040-\u30ff\u3400-\u9fff\U00020000-\U000323af"
ALIASES = {"クロード": "claude", "克劳德": "claude", "克勞德": "claude", "claudio": "claude",
           "コーデックス": "codex", "科德克斯": "codex", "科戴克斯": "codex", "codecs": "codex",
           "本地": "local", "ローカル": "local", "ハーワイヤー": "hearwire"}
CJK_ALIASES = re.compile("|".join(a for a in ALIASES if re.search(f"[{CJK}]", a)))
TOKEN = re.compile(rf"[{CJK}]+|[^\W_{CJK}]+")
WAKE = re.compile(r"^\s*(?:(?:hey|oye|hola)\s+)?(?:hearwire|ハーワイヤー)\s*[,，、.!！:：]\s*", re.I)
SPLITS = [re.compile(p, re.I | re.S) for p in (
    r"^\s*(?:dile|díle|pídele|pregúntale|di)\s+a\s+(?P<a>.+?)(?:\s+que\s+|\s*[:,]\s*)(?P<m>.+)$",
    r"^\s*(?P<a>.+?)に[、，]?\s*(?P<m>.+?)(?:と伝えて|って言って|と伝えてください|と言って)[。.!！]?\s*$",
    r"^\s*(?P<a>[^：、\n]{1,60}?)[：、](?P<m>.+)$",
)]
STOP_WORDS = {"el", "la", "los", "las", "del", "de", "mi", "sesion", "agente", "hilo"}
SKIP = set("salta saltar para detente callate basta siguiente 跳过 跳過 停 停止 闭嘴 閉嘴 下一条 下一條 别说了 別說了 スキップ 止めて ストップ 黙って 次 もういい".split())
YES = set("sí vale adelante aprueba confirma confirme confirmar confirmado autorizo acepto".split())
YES.update(("yes yeah yep yup ok okay sure approve approves approved approving approval approvals "
            "allow allowed allowing proceed confirm confirmed confirming authorize authorized authorization "
            "accept accepted permission grant apruebo apruebe aprueben aprobar aprobado autoriza autorizado").split())
YES.update(("do it", "go ahead", "run it", "execute it", "hazlo", "por supuesto", "de acuerdo",
            "run the command", "go right ahead", "feel free to", "looks good", "sounds good",
            "you have my approval", "dale luz verde", "luz verde", "puedes proceder", "haz lo necesario",
            "go for it", "go on", "carry on", "keep going", "continue", "sounds right", "happy for you to",
            "continua", "continue", "prosigue", "sigue", "puedes hacerlo", "me parece bien"))
CONTROLS = re.compile(r"[\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u2028-\u202e\u2066-\u206f\ud800-\udfff]")
SHELL_OPERATOR = re.compile(r"[&;|`<>]|\$\(")


def risk_fold(text):
    text = "".join(c for c in text if unicodedata.category(c) not in ("Cf", "Cc"))
    text = unicodedata.normalize("NFKD", text).casefold()
    return "".join(c for c in text if unicodedata.category(c)[0] != "M")


RISK = re.compile(risk_fold(
    r"\b(?:delet|remov|wip|purg|merg|rebas|truncat|overwrit|execut|disabl|terminat)(?:e|es|ed|ing)\b"
    r"|\b(?:(?:re)?deploy|destroy|kill|publish|push|force ?push|uninstall|discard)(?:s|es|ed|ing)?\b"
    r"|\b(?:apply|applies|applied|applying|rollback|roll back|chmod|chown|shutdown|shut down)\b"
    r"|\b(?:revert|undo|restart|reboot|clean up|get rid of|empty|flush|stop|turn off|take offline|invalidate"
    r"|rotate|buy|purchase|send|transfer|upgrade|revoke|restore)\b"
    r"|\b(?:install\b.*\b(?:global(?:ly)?|all users|production|system)|close\b.*\b(?:all|pull requests)"
    r"|(?:change|set|make|open|raise|increase)\b.*\b(?:public|administrator|admin|permissions?|firewall|"
    r"billing|credentials?|password|token|monthly limit)|take\b.*\b(?:offline|out of service|off the))\b"
    r"|\b(?:git (?:clean|checkout|restore|reset)|eras(?:e|es|ed|ing)|nuk(?:e|es|ed|ing))\b"
    r"|\b(?:curl|wget|bash|sh|powershell|eval|exec|commit(?:s|ted|ting)?|obliterate)\b"
    r"|\b(?:drop(?:s|ped|ping)?|ship(?:s|ped|ping)?|reset(?:s|ting)?|format(?:s|ted|ting)?"
    r"|pay(?:s|ing)?|paid|overwrote|overwritten|sudo|rm)\b"
    r"|\b(?:borr|elimin|reinici|fusion|formate|despleg|public|pag|sobrescrib|destru|desplieg)"
    r"(?:a|an|ar|ando|ad[oa]s?|en?|es|as|ir|iendo|ye|yan|yendo|id[oa]s?)(?:lo|la|los|las)?\b"
    r"|\b(?:forzar|fuerza) push\b"
    r"|\b(?:deshaz|revierte|reinicia|rearranca|envia|manda|compra|invalida|restaura|"
    r"apaga|deten|deja fuera de servicio|haz publico|fuerza el envio)\b"
    r"|\b(?:instala|actualiza)\b.*\b(?:global|produccion|todos|sistema)\b"
    r"|\b(?:cambia|pon|aumenta)\b.*\b(?:permisos|publico|administrador|limite|credencial|"
    r"contrasena|claves?|tarjeta de pago|facturacion|valor anterior)\b"
    r"|\b(?:ejecut|autoriz|desinstal|desactiv|descart|vaci|aplic|revoc)"
    r"(?:a|an|ar|ando|ado|adas?|e|en|es|as)(?:lo|la|los|las)?\b"
))

NOMINAL_MENTION = re.compile(
    r"\b(?:the|a|an|this|that|these|those|my|our|your|its|their)\s+(?P<word>[a-z]+)"
    r"(?=\s+(?!(?:now|please|then|today|tomorrow|immediately|and|or)\b)[a-z]+\b)"
)
NOMINAL_INSPECTION = re.compile(
    r"\s*(?:(?:please|could you|can you|would you)\s+)*"
    r"(?:read|inspect|review|check|describe|explain|document|rename|refactor|show(?: me)?"
    r"|(?:fix|edit|change|update) (?:the )?(?:wording|text|description|label|comment) (?:of|for|on)"
    r"|(?:add|write|update) (?:(?:a|an|the) )?(?:test|tests|logging|comment|docs|documentation) (?:for|to|about))\s+"
)
NOMINAL_SUBJECT = re.compile(
    r"\s+(?:(?:notification|text|message|endpoint|button|label|handler|helper|command|script|"
    r"job|pipeline|test|tests|step|operation|status|description|documentation|function)\s+){1,4}"
    r"(?:is|are|was|were|looks?|says?|shows?|does(?:n't| not) work)\b"
)
NOMINAL_SCOPE = re.compile(
    r"\b(?:(?:to|in|on|into|against)\s+(?:the\s+)?(?:prod(?:uction)?|main)"
    r"|for\s+(?:all|every)(?:\s+(?:of\s+)?(?:the|our|your))?\s+(?:users?|customers?)"
    r"|everywhere|now|immediately|and|then)\b"
)
SHELL_WORDS = {"sudo", "rm", "sh", "bash", "powershell", "curl", "wget", "eval", "exec", "chmod", "chown"}

# Approval particles such as 好 and はい are meaningful as answers. Searching
# them as substrings would also match ordinary vocabulary such as 很好的 and はいります.
CJK_ANSWERS = frozenset(map(risk_fold, (
    "好", "好的", "是", "是的", "行", "可以", "没问题", "沒問題", "确认", "確認",
    "はい", "うん", "ええ", "了解", "オーケー", "オーケーです", "いいよ", "お願いします", "大丈夫です",
)))
CJK_RISK = re.compile(risk_fold(
    r"同意|批准|准许|准許|授权|授權|准予|许可执行|許可執行|确认执行|確認執行|照做|动手吧|動手吧"
    r"|继续吧|繼續吧|继续操作|繼續操作|执行|執行|[删刪](?:除|掉|了|一下)|清空|清除|擦除|重置|抹掉|销毁|銷毀"
    r"|[强強](?:制)?推(?:送)?|推送|提交到主分支|回[滚滾]|部署|发布|發布|上[线線]|支付|付款"
    r"|合[并併]|覆[盖蓋]|格式化|卸[载載]"
    r"|[终終]止.{0,12}[进進]程"
    r"|承認|許可(?:する|して|します|しますか)|認可|実行|進めて|やって(?:ください|いい)|そのまま進"
    r"|削除|消して|消す|消せ|消去|消し去|破棄|廃棄|初期化|リセット|プッシュ|コミット|デプロイ|公開|支払|課金"
    r"|マージ|上書き|フォーマット|アンインストール|強制終了|ロールバック"
    r"|继续|繼續|续写|續寫|接着做|接著做|可以开始|可以開始|开始下一步|開始下一步|按.+计划来"
    r"|撤[销銷回]|重[启啟]|停掉|停止.{0,12}(?:服务|服務|进程|進程)|[关關]掉"
    r"|[发發][给給]|[购購][买買]|[买買]下|失效|管理员|管理員|[设設](?:为|為|成)公开"
    r"|(?:权限|權限|限额|限額).{0,12}(?:改|提高|扩大|擴大)"
    r"|(?:[换換]成|[更换更換]).{0,12}(?:密[钥鑰]|密码|密碼|凭[证證]|憑證|令牌|[证證][书書])"
    r"|(?:安装|安裝).{0,12}(?:全局|生产|生產|系统|系統|所有用户|所有用戶|每台机器|每臺機器)"
    r"|続けて|続行|進んでください|取りかかって|始めても構いません"
    r"|元に戻して|再起動|停止して|空にして|送信して|購入して|無効にして"
    r"|(?:権限|認証情報|請求先|月額|パスワード|署名鍵|証明書).{0,16}(?:変更|更新)"
    r"|(?:本番|システム|全員|グローバル|全ワーカー).{0,22}インストール"
))
CJK_HEAD = re.compile(risk_fold(r"^(?:好的|是的|没问题|沒問題)(?=但是|不过|不過|请|請|那就)"
                                r"|^(?:はい|うん|ええ)(?=そのまま|お願い|ただし|でも)"))


def has_controls(text):
    return CONTROLS.search(text) is not None


def strip_controls(text):
    return CONTROLS.sub(lambda match: " " if match[0] in "\t\n\r\x85\u2028\u2029" else "", text)


APPROVAL = re.compile(r"\b(?:" + "|".join(sorted(re.escape(risk_fold(phrase)) for phrase in YES)) + r")\b")
QUALIFICATION = re.compile(risk_fold(r"\b(?:but|unless|except|pero|excepto)\b|但是|けど|ただし"))
CJK_LETTER = re.compile(f"[{CJK}]")
LETTER_WORD = re.compile(r"[^\W\d_]+")
SUPPORTED_SCRIPTS = {"LATIN", "cjk"}
QUOTED_IDENTIFIER = re.compile(
    r"""(?<!\w)'[\w.-]+'(?!\w)|"[\w.-]+"|‘[\w.-]+’|“[\w.-]+”|«[\w.-]+»|「[\w.-]+」|『[\w.-]+』|`[\w.-]+`"""
)
PATH_IDENTIFIER = re.compile(r"(?<![\w/\\])(?:[a-z]:)?(?:[\w.-]*[/\\])+[\w.-]+")
CJK_IN_LATIN = re.compile(rf"[a-z]([{CJK}])[a-z]")
CJK_CONNECTORS = {"と", "の", "や", "に", "を", "和", "与", "與", "跟", "或", "用"}
CJK_SAFE_SHORT = frozenset(map(risk_fold, ("看日志", "查日志", "读代码", "查状态", "跑测试", "看日誌", "讀代碼", "查狀態")))
SAFE_VERB = (
    r"show|read|check|inspect|review|list|explain|describe|summarize|fix|add|write|update|refactor|"
    r"find|locate|open|compare|trace|document|measure|rename|"
    r"muestra|lee|revisa|comprueba|inspecciona|enumera|explica|describe|resume|corrige|"
    r"agrega|anade|escribe|actualiza|refactoriza|busca|abre|compara|documenta|mide"
)
SAFE_SHORT = re.compile(
    rf"(?:{SAFE_VERB}) (?:me )?(?:(?:a|an|the|this|that|these|el|la|los|las|un|una|este|esta) )?"
    r"(?:unit |failing |current |new |siguiente )?"
    r"(?:tests?|code|files?|readme|logs?|function|status|error|output|example|result|report|fixtures?|totals?|"
    r"pruebas?|codigo|archivo|registros?|funcion|estado|salida|ejemplo|resultado|informe)"
    r"|run (?:the )?(?:unit )?tests?"
    r"|(?:show|tell) me|(?:what|which|where|when|why|who|how|que|cual|donde|por que) "
    r"(?:is this|is it|is that|does it work|did it fail|failed|happened|colou?r|es esto|esta esto|fallo|paso)"
)
NEUTRAL_REPLY = re.compile(
    r"(?:(?:option )?(?:[1-8]|one|two|three|four|five|six|seven|eight)|"
    r"red|blue|green|yellow|orange|purple|black|white|gray|grey|hi|hello|hola|status|"
    r"thanks|thank you|many thanks|nice work|good morning|much appreciated|one moment|interesting|"
    r"that s helpful|gracias|muchas gracias|buen trabajo|buenos dias|un momento|interesante|"
    r"谢谢|辛苦了|早上好|有意思|ありがとうございます|おはようございます|助かります)"
)
INFORMATION = re.compile(risk_fold(
    r"^(?:(?:why|how|what|where|when|which)\b|explain\b|describe\b|tell me (?:how|why|whether)\b"
    r"|(?:por que|como|que|donde|cuando|cual)\b|explica\b|describe\b|dime si\b"
    r"|能解释|可以解释|请解释|为什么|為什麼|请告诉我|請告訴我|.*(?:仕組み|理由)を(?:教えて|説明して))"
))
ROUTINE_EDIT = re.compile(risk_fold(
    r"^(?:remove (?:the )?(?:unused|duplicate) (?:import|variable|argument|fixture|comment)\b"
    r"|add (?:a|an|the) \w+ (?:button|label|tooltip)\b"
    r"|(?:fix|update|change) (?:the )?(?:(?:date|time|number) format|commit message|sample username)\b"
    r"|quita (?:la|el) (?:importacion|variable|argumento|ejemplo|comentario)\b"
    r"|请删掉.{0,16}(?:未使用|没有使用|闲置|重复)的?(?:导入|变量|注释|参数|断言)"
    r"|(?:使っていない|不要な|重複している|使わない|意味のない).{0,12}(?:インポート|変数|コメント|引数|アサーション)を取り除いて)"
))
GRATITUDE = re.compile(risk_fold(r"^(?:(?:thanks|thank you) for\b|gracias por\b|谢谢你|.*くれてありがとう$)"))
# Keep inspection requests narrow; a second instruction needs its own check.
SECOND_ACTION = re.compile(risk_fold(
    r"\b(?:then|luego|despues|a continuacion)\b"
    r"|\b(?:and|y) (?:please |por favor )?(?:delete|remove|revert|reset|send|approve|restart|drop|"
    r"borra|elimina|envia|reinicia|aprueba)\b|然后|然後|接着|接著|そのあと|その後|続いて"
))
EXPLICIT_APPROVAL = re.compile(risk_fold(
    r"\b(?:yes|approve|authorize|proceed|go ahead|do it|carry on|keep going|continue with|"
    r"ejecuta|aprueba|continua|sigue con|prosigue)\b|同意|批准|照做|继续做|承認|続けて|続行"
))
DECLINES = frozenset(map(risk_fold, (
    "cancel", "no", "abort", "cancelar", "cancela", "abortar", "aborta",
    "取消", "不", "否", "中止", "终止", "終止", "キャンセル", "いいえ", "やめる",
)))


def is_decline(text):
    return risk_fold(text).strip().rstrip(".!?。！？").strip() in DECLINES


def script_usage_is_risky(text):
    # Han and kana naturally share Japanese words. Latin identifiers also sit
    # next to CJK grammar without spaces, so treat those runs separately.
    foreign_word = None
    supported_words = []
    for match in LETTER_WORD.finditer(text):
        word = match[0]
        scripts = {"cjk" if CJK_LETTER.fullmatch(char) else unicodedata.name(char, "").partition(" ")[0]
                   for char in word}
        if scripts - SUPPORTED_SCRIPTS:
            if len(scripts) > 1:
                return True
            if foreign_word is not None:
                return True
            foreign_word = match.span()
        else:
            if any(part not in CJK_CONNECTORS for part in CJK_IN_LATIN.findall(word)):
                return True
            supported_words.append(match.span())
    if foreign_word is None:
        return False
    start, end = foreign_word
    # A literal identifier is a formatting exception within supported prose.
    # Its grammatical position never makes an unquoted foreign word safe.
    literals = list(QUOTED_IDENTIFIER.finditer(text))
    if start and text[start - 1] in "/\\":
        literals.extend(PATH_IDENTIFIER.finditer(text))
    return not any(
        literal.start() < start and end <= literal.end()
        and any(right <= literal.start() or left >= literal.end() for left, right in supported_words)
        for literal in literals
    )


def harmless_nominal_mention(text, mention):
    if mention["word"] in SHELL_WORDS or NOMINAL_SCOPE.search(text, mention.end()):
        return False
    prefix = text[:mention.start()]
    if not prefix.strip():
        return NOMINAL_SUBJECT.match(text, mention.end()) is not None
    return NOMINAL_INSPECTION.fullmatch(prefix) is not None


def explicit_lexical_risk(folded, tokens):
    matches = {match.span() for match in RISK.finditer(tokens)}
    if not matches or CJK_LETTER.search(tokens):
        return bool(matches)

    # Exempt individual occurrences only. Use the original punctuation to
    # distinguish a modifier from a new clause and preserve multiword matches.
    mentions = {match.span("word") for match in NOMINAL_MENTION.finditer(folded)
                if harmless_nominal_mention(folded, match)}
    offset = 0
    for word in TOKEN.finditer(folded):
        end = offset + len(word[0])
        if word.span() in mentions:
            matches.discard((offset, end))
        offset = end + 1
    return bool(matches)


def risky(message):
    """Advisory confirmation tripwire. Agent permissions remain the safety boundary."""
    folded = risk_fold(str(message or ""))
    tokens = " ".join(TOKEN.findall(folded))
    if SHELL_OPERATOR.search(folded) or script_usage_is_risky(folded):
        return True
    if NEUTRAL_REPLY.fullmatch(tokens) or is_decline(folded):
        return False
    if APPROVAL.search(tokens) or CJK_RISK.search(tokens) or explicit_lexical_risk(folded, tokens):
        return True
    clauses = re.split(r"[^\w\s]+", folded)
    if any(clause.strip() in CJK_ANSWERS or CJK_HEAD.match(clause.strip()) for clause in clauses):
        return True
    # Ordinary phrasing can clear short-message uncertainty only after the
    # explicit risk and approval checks have run.
    chips = re.split(r"[.!?。！？,，、]+", folded.rstrip(".!?。！？"))
    if (len(chips) == 1 and not SECOND_ACTION.search(tokens)
            and (INFORMATION.match(tokens) or ROUTINE_EDIT.match(tokens) or GRATITUDE.match(tokens))):
        if not EXPLICIT_APPROVAL.search(tokens):
            return False
    parts = tokens.split()
    if CJK_LETTER.search(tokens):
        length = sum(len(part) if CJK_LETTER.match(part) else 1 for part in parts)
        return length < 5 and tokens not in CJK_SAFE_SHORT
    # A qualifier cannot suppress a short command in another clause.
    for clause in [tokens, *QUALIFICATION.split(tokens)]:
        clause = clause.strip()
        if (0 < len(clause.split()) <= 4 and not SAFE_SHORT.fullmatch(clause)
                and not NEUTRAL_REPLY.fullmatch(clause)):
            return True
    return False


def fold(text):
    text = unicodedata.normalize("NFKC", str(text or "")).casefold()
    return re.sub(r"[a-zà-ž]+", lambda m: "".join(c for c in unicodedata.normalize("NFD", m[0])
                  if not unicodedata.combining(c)), text)


def words(text):
    text = CJK_ALIASES.sub(lambda m: " " + ALIASES[m[0]] + " ", fold(text))
    return [ALIASES.get(w, w) for w in TOKEN.findall(text)]


def read_heard_as(paths=None):
    if paths is None:
        paths = [Path(__file__).with_name("glossary.json"), Path(__file__).resolve().parents[1] / "glossary.local.json"]
    table = {}
    for path in paths:
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        section = data.get("heard_as") if isinstance(data, dict) else None
        if isinstance(section, dict):
            for correct, variants in section.items():
                if isinstance(variants, str):
                    variants = [variants]
                if correct and isinstance(variants, list):
                    table.update({v.lower(): correct for v in variants if isinstance(v, str) and v})
    return table


def heard_as(text, table):
    # Latin replacements require whole words. CJK names can adjoin a verb or particle.
    patterns = []
    for key in sorted(filter(None, table), key=len, reverse=True):
        left = "" if re.match(f"[{CJK}]", key[0]) else rf"(?<![^\W_{CJK}])"
        right = "" if re.match(f"[{CJK}]", key[-1]) else rf"(?![^\W_{CJK}])"
        patterns.append(left + re.escape(key) + right)
    return re.sub("|".join(patterns), lambda m: table.get(m[0].lower(), m[0]), text, flags=re.I) if patterns else text


def chinese_address(text, sessions):
    """For unspaced dictation, use a named session or agent to locate the message boundary."""
    prefix = re.match(r"^\s*请?(告诉|告訴|跟|让|讓)\s*", text)
    if not prefix:
        return None
    rest = text[prefix.end():]
    separator = re.search(r"[，、：:,]|[说說]", rest)
    if separator and separator.start():
        return rest[:separator.start()].strip(), rest[separator.end():].strip()
    names = {a for a, name in ALIASES.items() if name in ("claude", "codex")} | {"claude", "codex"}
    for session in sessions:
        names.update(filter(None, (session.get(k) for k in ("title", "nick", "project"))))
        names.update(session.get("aliases") or [])
    for name in sorted(names, key=len, reverse=True):
        if rest.casefold().startswith(name.casefold()):
            end = len(name)
            agent_suffix = re.match(r"(?:克劳德|克勞德|科德克斯|科戴克斯|claude|codex)", rest[end:], re.I)
            if agent_suffix:
                end += len(agent_suffix[0])
            return rest[:end], rest[end:].strip()
    agent = re.match(r"(.+?(?:克劳德|克勞德|科德克斯|科戴克斯|claude|codex))(.+)", rest, re.I)
    if agent:
        return agent[1].strip(), agent[2].strip()
    if prefix[1] in ("告诉", "告訴"):
        parts = rest.split(None, 1)
        return (parts[0], parts[1]) if len(parts) == 2 else (rest, "")
    return None
