"""Manage the local speech language and verified optional packs."""
import json
import os
import tempfile

from language import LANGUAGES, normalize_language

# English is Hearwire's light default. Other languages are optional and heavier: the multilingual
# Whisper model wants a GPU, and each needs a voice pack. The app shows the same notice (hub status).
PACK_MB = {"es": 225, "ja": 354, "zh": 340}
STT_MB = 1622


def requirements(code):
    """What switching to this language costs, for the CLI notice and the app's confirmation."""
    if code == "en":
        return dict(heavy=False, gpu_recommended=False, download_mb=0)
    return dict(heavy=True, gpu_recommended=True, download_mb=PACK_MB[code] + STT_MB,
                cpu_seconds_per_message=[10, 17], local_only=True)


def arguments(commands, tr):
    lang = commands.add_parser("lang", help=tr("language_help"))
    actions = lang.add_subparsers(dest="action", required=True)
    actions.add_parser("list", help=tr("language_list_help"))
    chosen = actions.add_parser("set", help=tr("language_set_help"))
    chosen.add_argument("code", choices=LANGUAGES)
    chosen.add_argument("--yes", action="store_true", help=tr("language_yes_help"))
    actions.add_parser("add", help=tr("language_add_help")).add_argument("code", choices=LANGUAGES)


def save_language(path, code, *, backup_interval_s=0):
    from install_user import Problem, backup_settings

    try:
        settings = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        settings = {}
    else:
        if not isinstance(settings, dict):
            raise ValueError("expected a JSON object in config.local.json")
        try:
            backup_settings(path, minimum_interval_s=backup_interval_s)
        except Problem as exc:
            raise ValueError(str(exc)) from exc
    settings["language"] = code
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=path.name + ".", delete=False) as output:
            temporary = output.name
            json.dump(settings, output, ensure_ascii=False, indent=2)
            output.write("\n")
        os.replace(temporary, path)
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)


def cli(args, routing, tr):
    if args.action == "list":
        from language_packs import pack_installed
        current = normalize_language(routing.settings.get("language"))
        for code, name in LANGUAGES.items():
            status = tr("pack_available" if code == "en" or pack_installed(code) else "pack_missing")
            chosen = f" ({tr('language_current')})" if current == code else ""
            print(f"{code}  {name}{chosen}  {status}")
    elif args.action == "set":
        current = normalize_language(routing.settings.get("language"))
        if args.code != "en" and args.code != current and not args.yes:
            print(tr("language_heavy_notice", name=LANGUAGES[args.code], size=PACK_MB[args.code]))
            try:
                answer = input(tr("language_heavy_confirm", name=LANGUAGES[args.code])).strip().lower()
            except EOFError:
                answer = ""
            if answer not in ("y", "yes", "s", "si", "sí", "はい", "是"):
                print(tr("language_kept", name=LANGUAGES[current]))
                return 1
        from settings_lock import settings_lock

        with settings_lock(routing.local):
            save_language(routing.local, args.code)
        print(tr("language_set", name=LANGUAGES[args.code]))
    else:
        from language_packs import install_pack
        install_pack(args.code)
        print(tr("language_added", name=LANGUAGES[args.code]))
    return 0
