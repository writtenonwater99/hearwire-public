"""Voice picker entry points shared by the local CLI and the hub."""
import json
from pathlib import Path
import tempfile

from hub_store import make_directory, temporary_directory
from voices import VOICE_ALIASES, VoiceLibrary


def arguments(commands):
    voice = commands.add_parser("voice", help="list, preview or select speaking voices")
    actions = voice.add_subparsers(dest="voice_action", required=True)
    actions.add_parser("list", help="show available voices and selections")
    preview = actions.add_parser("preview", help="render a short sample to an audio file")
    preview.add_argument("name")
    preview.add_argument("--output", type=Path, help="save the preview at this WAV or M4A path")
    use = actions.add_parser("use", help="select a voice, or clear an agent override with default")
    use.add_argument("name")
    use.add_argument("--agent", help="agent source or instance ID")
    private = actions.add_parser(
        "import-private", help="install an owner-provided voice state on this machine only",
        description="Copy a verified Pocket state into this machine's private voice overlay "
                    "(~/.hearwire/voices/private). It is never added to the public catalog. SOURCE is a "
                    "private bundle directory holding voice.json and the state, or a .safetensors file.")
    private.add_argument("source", type=Path)
    private.add_argument("--sha256", required=True, help="SHA-256 printed by the export")
    private.add_argument("--size", required=True, type=int, help="byte size printed by the export")
    for field in ("id", "name", "gender", "accent"):
        private.add_argument("--" + field, help=f"voice {field} (default: from the bundle's voice.json)")
    private.add_argument("--gain-db", type=float)
    private.add_argument("--replace", action="store_true", help="update an installed private voice")
    forget = actions.add_parser("remove-private", help="remove a private voice from this machine")
    forget.add_argument("id")


def cli(args, routing):
    root = Path.home() / (routing.directory if routing.settings.get("hub_serve") else ".hearwire")
    library = VoiceLibrary(root)
    if args.voice_action == "list":
        state = library.snapshot()
        print(f"Default: {state['default']}")
        for agent, voice in sorted(state["agents"].items()):
            print(f"{agent}: {voice}")
        for entry in state["voices"]:
            status = {"downloadable": "available to download", "coming": "not available yet",
                      "install required": "run the installer"}.get(entry["status"], "installed")
            if entry["engine"] == "kokoro":
                status += " (built-in Kokoro)"
            if entry.get("private"):
                status = "installed (private)" if entry["installed"] else "private, state missing"
            print(f"{entry['id']}  {entry['name']}  {entry['accent']}  {entry['gender']}  {status}")
        print("For other languages, run hearwire lang list to check installed voice packs.")
        if library.private_error:
            print(f"Private voices are unavailable: {library.private_error}")
    elif args.voice_action == "import-private":
        fields = private_bundle(args)
        status = library.import_private(fields.pop("state"), replace=args.replace, **fields)
        print(f"{fields['voice_id']}: private voice {status}. Running hubs pick it up on their next voice lookup.")
    elif args.voice_action == "remove-private":
        removed = library.remove_private(args.id)
        if not removed and args.id.strip().lower() in VOICE_ALIASES:
            # A private row saved under a retired ID is not a voice here and is kept for older builds.
            print(f"{args.id}: replaced by the public voice {library.entry(args.id)['name']}; no private voice removed")
        else:
            print(f"{args.id}: {'removed' if removed else 'not installed'}")
    elif args.voice_action == "use":
        state = library.select(args.name, args.agent)
        agent = args.agent
        voice = state["agents"].get(agent, state["default"])
        print(f"{agent or 'Default'}: {voice}")
    else:
        from phone import ffmpeg_path

        destination = args.output
        if destination is not None and destination.suffix.lower() not in (".m4a", ".wav"):
            raise ValueError("voice preview output must end in .m4a or .wav")
        name = library.entry(library.compatible_selection(args.name))["id"]
        engine = library.prepare(name)
        if destination is not None and destination.suffix.lower() == ".m4a" and not ffmpeg_path():
            raise ValueError("M4A previews require FFmpeg. Use a .wav output path.")
        if destination is None:
            suffix = ".m4a" if ffmpeg_path() else ".wav"
            cache = Path.home() / ".hearwire" / "cache"
            make_directory(cache, parents=True)
            destination = cache / ("preview" + suffix)
            with temporary_directory(cache) as work:
                staged = Path(work) / destination.name
                render_preview(library, name, staged, engine)
                staged.replace(destination)
        else:
            render_preview(library, name, destination, engine)
        print(destination.resolve())
    return 0


BUNDLE_MANIFEST = "voice.json"
BUNDLE_FIELDS = {"id", "name", "gender", "accent", "state", "gain_db", "sha256", "size"}


def private_bundle(args):
    """Merge a private bundle's voice.json with the command line. The CLI digest and size are required."""
    source = args.source
    meta = {}
    if source.is_dir():
        raw = (source / BUNDLE_MANIFEST).read_bytes()
        if len(raw) > 16 * 1024:
            raise ValueError("private bundle voice.json is too large")
        meta = json.loads(raw.decode("utf-8"))
        if not isinstance(meta, dict) or meta.keys() - BUNDLE_FIELDS:
            raise ValueError("unexpected fields in private bundle voice.json")
        state = meta.get("state", f"{meta.get('id')}.safetensors")
        if not isinstance(state, str) or Path(state).name != state or not state.endswith(".safetensors"):
            raise ValueError("bundle state must be a .safetensors file name inside the bundle")
        source = source / state
        # A digest recorded in the bundle must agree with the one passed now.
        for field, value in (("sha256", args.sha256.strip().lower()), ("size", args.size)):
            if field in meta and meta[field] != value:
                raise ValueError(f"bundle {field} does not match --{field}")
    fields = {"voice_id": args.id or meta.get("id"), "name": args.name or meta.get("name"),
              "gender": args.gender or meta.get("gender"), "accent": args.accent or meta.get("accent"),
              "gain_db": args.gain_db if args.gain_db is not None else meta.get("gain_db"),
              "sha256": args.sha256, "size": args.size, "state": source}
    missing = [key for key in ("voice_id", "name", "gender", "accent") if not fields[key]]
    if missing:
        raise ValueError("missing " + ", ".join(m.replace("voice_", "") for m in missing))
    return fields


def picker_state(state, *, allow_download=True):
    entries = []
    for entry in state["voices"]:
        public = {key: value for key, value in entry.items() if key != "url"}
        if entry["status"] == "installed" or (allow_download and entry["status"] == "downloadable"):
            public["preview"] = f"/v1/voices/{entry['id']}/preview.m4a"
        entries.append(public)
    return dict(default=state["default"], by_agent=state["agents"], voices=entries)


def render_preview(library, name, path, engine):
    from phone import render_builtin_voice_preview, render_voice_preview

    if engine == "kokoro":
        render_builtin_voice_preview(library, path)
    else:
        try:
            render_voice_preview(library, name, path)
        except Exception:
            if not library.builtin_ready(name):
                raise
            render_builtin_voice_preview(library, path)


def preview_clip(library, name, *, allow_download=True):
    engine = library.prepare(name, allow_download=allow_download)
    with tempfile.TemporaryDirectory(prefix="hearwire-preview-") as directory:
        path = Path(directory) / "preview.m4a"
        render_preview(library, name, path, engine)
        return path.read_bytes()
