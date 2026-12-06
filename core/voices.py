"""Built-in Bella, curated Pocket voice states, owner-private voices and spool-local preferences.

Owner-private voices live only in an overlay under ``<cache>/private`` (``manifest.json`` plus the
verified states). The shipped ``voices/catalog.json`` is never changed by them: a private entry has no
URL, carries no public license, cannot reuse a public ID and is capped in number and manifest size.
"""
import hashlib
import http.client
import json
import logging
import math
import os
from pathlib import Path
import re
import stat
import tempfile
import threading
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener, url2pathname

import hub_store


POCKET_MODEL = "english_2026-10"
MAX_AGENTS = 64
MAX_PREFERENCE_BYTES = 1024 * 1024
LICENSES = {"Apache-2.0", "CC0-1.0", "CC-BY-4.0", "Hearwire"}
VOICE_DOWNLOAD_BASE = "https://hearwire.com/downloads/voices/"
VOICE_DOWNLOAD_AGENT = "Hearwire-voice-download"
RETIRED_VOICES = {"george", "michael", "clive", "hugh"}
# Retired spellings of shipped voice IDs. Every reader of a voice name (saved choices, hub and relay
# lines, command-line arguments, API paths and state file names) maps them to the current ID.
VOICE_ALIASES = {"biana": "diana"}
_reported_retired = set()
_retired_lock = threading.Lock()
VOICE_FILE = re.compile(r"[a-z][a-z0-9_-]{0,63}\.safetensors")
BUILTIN_VOICE = "af_bella"
BUILTIN_FILES = ("kokoro-v1.0.onnx", "voices-v1.0.bin")
VOICE_ID = re.compile(r"[a-z][a-z0-9_-]{0,63}")
PRIVATE_DIRECTORY = "private"
PRIVATE_MANIFEST = "manifest.json"
MAX_PRIVATE_VOICES = 16
MAX_PRIVATE_MANIFEST_BYTES = 64 * 1024
MAX_PRIVATE_STATE_BYTES = 64 * 1024 * 1024
PRIVATE_LICENSE = "private"
PRIVATE_SOURCE = "Private voice (owner-provided)"
PRIVATE_FIELDS = {"id", "name", "gender", "accent", "sha256", "size", "pocket_model", "filename", "gain_db"}
LABEL = re.compile(r"[A-Za-z][A-Za-z0-9 .'()-]{0,39}")


def _https_with_host(url):
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise OSError("voice download requires an HTTPS URL with a host")


class _HTTPSRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _https_with_host(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _origin(url):
    parts = urlsplit(url)
    if parts.username is not None or parts.password is not None:
        raise ValueError("voice download URLs must not contain credentials")
    port = parts.port
    return parts.scheme, parts.hostname, port if port is not None else (443 if parts.scheme == "https" else 80)


class _ReleaseRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if _origin(newurl) != _origin(req.full_url):
            raise OSError("voice download redirect leaves the release origin")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open_release_state(entry):
    scheme, host, _ = _origin(VOICE_DOWNLOAD_BASE)
    if scheme != "https" and (scheme, host) != ("http", "127.0.0.1"):
        raise ValueError("voice downloads require HTTPS")
    url = VOICE_DOWNLOAD_BASE + entry["sha256"] + ".safetensors"
    # The request names its client because some web hosts refuse the Python default.
    request = Request(url, headers={"User-Agent": VOICE_DOWNLOAD_AGENT, "Accept": "application/octet-stream"})
    return build_opener(ProxyHandler({}), _ReleaseRedirect()).open(request, timeout=10)


def _open_local_state(source, entry, read):
    """A release state in a local folder, under its current file name or else under a retired one."""
    names = (entry.get("filename", entry["id"] + ".safetensors"), *retired_filenames(entry))
    for name in names[:-1]:
        if (Path(source) / name).is_file():
            return read(Path(source) / name)
    return read(Path(source) / names[-1])


def _open_asset(url, directory):
    parts = urlsplit(url)
    if parts.scheme == "https":
        _https_with_host(url)
        return build_opener(_HTTPSRedirect()).open(url, timeout=30)
    if parts.scheme == "file" and parts.netloc in ("", "localhost"):
        path = Path(url2pathname(parts.path))
    elif not parts.scheme or (os.name == "nt" and Path(url).drive):
        path = Path(url)
    else:
        raise ValueError("voice asset must use HTTPS or a local path")
    if str(path).startswith(("//", "\\\\")):
        raise ValueError("expected a local voice asset")
    # A catalogue may name a local copy only inside its own folder.
    target = (directory / path).resolve()
    if not target.is_relative_to(Path(directory).resolve()):
        raise ValueError("a local voice asset must be inside the catalogue folder")
    return target.open("rb")


def _verify(entry, stream, output=None):
    digest = hashlib.sha256()
    size = 0
    while chunk := stream.read(128 * 1024):
        size += len(chunk)
        if size > entry["size"]:
            break
        digest.update(chunk)
        if output is not None:
            output.write(chunk)
    if size != entry["size"] or digest.hexdigest() != entry["sha256"]:
        raise OSError(f"size or checksum mismatch for {entry['id']}")


def _safe_file(info):
    """A regular, non-link file this account owns and nobody else can write (POSIX)."""
    return (stat.S_ISREG(info.st_mode)
            and not getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
            and (os.name != "posix" or (info.st_uid == os.getuid() and not info.st_mode & 0o022)))


_normcase = os.path.normcase


def _same_name(first, second):
    """File names compared as this platform compares them: without case on Windows."""
    return _normcase(first) == _normcase(second)


def _open_regular(path):
    """Open a voice state in an ordinary voice folder for reading, once.

    Only a regular file is read, and the open never blocks on a FIFO or device. Raises OSError otherwise."""
    initial = path.stat()
    if not stat.S_ISREG(initial.st_mode):
        raise OSError(f"{path.name} is not a regular file")
    stream = os.fdopen(os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)), "rb")
    try:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or not os.path.samestat(initial, info):
            raise OSError(f"{path.name} changed while it was opened")
    except BaseException:
        stream.close()
        raise
    return stream


def _private_entry(raw, public):
    """Validate one owner-private overlay row and return the catalog row it stands for."""
    if not isinstance(raw, dict) or raw.keys() - PRIVATE_FIELDS:
        raise ValueError("unexpected private voice fields")
    key = raw.get("id")
    gain = raw.get("gain_db", 0)
    filename = raw.get("filename", f"{key}.safetensors")
    if (not isinstance(key, str) or not VOICE_ID.fullmatch(key) or key == "default" or key in public
            or not all(isinstance(raw.get(field), str) and LABEL.fullmatch(raw[field])
                       for field in ("name", "gender", "accent"))
            or raw.get("pocket_model") != POCKET_MODEL
            or not isinstance(raw.get("sha256"), str) or not re.fullmatch(r"[0-9a-f]{64}", raw["sha256"])
            or type(raw.get("size")) is not int or not 0 < raw["size"] <= MAX_PRIVATE_STATE_BYTES
            or type(gain) not in (int, float) or not math.isfinite(gain) or not -24 <= gain <= 24
            or filename not in (f"{key}.safetensors", f"{key}.{raw['sha256']}.safetensors")):
        raise ValueError(f"invalid private voice entry {key!r}")
    entry = dict(id=key, name=raw["name"], gender=raw["gender"], accent=raw["accent"],
                 source=PRIVATE_SOURCE, license=PRIVATE_LICENSE, private=True,
                 sha256=raw["sha256"], size=raw["size"], pocket_model=POCKET_MODEL, filename=filename)
    if "gain_db" in raw:  # otherwise playback keeps its usual Pocket gain, as for public voices
        entry["gain_db"] = gain
    return entry


def _manifest_text(rows):
    stored = [{key: row[key] for key in sorted(PRIVATE_FIELDS) if key in row} for row in rows]
    return json.dumps({"version": 1, "voices": stored}, indent=2) + "\n"


def _valid_agent(agent):
    return isinstance(agent, str) and 0 < len(agent) <= 200 and agent.strip() == agent and agent.isprintable()


# The hub's picker choice travels with relayed speech. It names catalog voices only:
# never a path or URL, and a receiving speaker never downloads because of it.
HUB_VOICES_ENV = "HEARWIRE_HUB_VOICES"
HUB_VOICES_FIELD = "hub_voices"
HUB_VOICES_LINE = "hearwire-voices"
MAX_SHARED_BYTES = 32 * 1024


def canonical_voice(name):
    """The current ID for a voice name. A retired spelling maps to its replacement; anything else is returned as given."""
    if isinstance(name, str):
        return VOICE_ALIASES.get(name.strip().lower(), name)
    return name


def retired_filenames(entry):
    """State file names an entry carried under retired IDs, such as biana.safetensors for diana."""
    if entry.get("filename") != entry["id"] + ".safetensors":
        return []
    return [old + ".safetensors" for old, new in VOICE_ALIASES.items() if new == entry["id"]]


def wire_preferences(shared):
    """A canonical {"default", "agents"} choice in its compatibility spelling: a current ID goes out under its
    retired spelling where one exists. Relayed voice lines, direct-owner forward replies and the stored
    preferences file use it, so speakers and builds that only know the retired spelling still match it."""
    spelling = {new: old for old, new in VOICE_ALIASES.items()}
    return {"default": spelling.get(shared["default"], shared["default"]),
            "agents": {agent: spelling.get(name, name) for agent, name in shared["agents"].items()}}


def shared_preferences(value):
    """The hub's {"default", "agents"} choice in a canonical shape, or None.

    Checks only the shape. The receiving speaker checks names against its own catalog."""
    if isinstance(value, (str, bytes)):
        if len(value) > MAX_SHARED_BYTES:
            return None
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            return None
    if not isinstance(value, dict) or not isinstance(value.get("agents"), dict):
        return None
    default = value.get("default")
    agents = value["agents"]
    if (not isinstance(default, str) or not VOICE_ID.fullmatch(default) or len(agents) > MAX_AGENTS
            or not all(_valid_agent(agent) and isinstance(name, str) and VOICE_ID.fullmatch(name)
                       for agent, name in agents.items())):
        return None
    return {"default": canonical_voice(default),
            "agents": {agent: canonical_voice(name) for agent, name in agents.items()}}


class VoiceLibrary:
    def __init__(self, root, *, checkout=None, cache=None, warn=None):
        self.root = Path(root)
        self.checkout = Path(checkout) if checkout is not None else Path(__file__).resolve().parents[1]
        self.cache = Path(cache) if cache is not None else Path.home() / ".hearwire" / "voices"
        self.directory = self.checkout / "voices"
        self.settings = self.root / "voice-preferences" / "settings.json"
        self.warn = warn if warn is not None else logging.getLogger(__name__).warning
        catalog = json.loads((self.directory / "catalog.json").read_text(encoding="utf-8"))
        if not isinstance(catalog, dict) or not isinstance(catalog.get("voices"), list):
            raise ValueError("expected a voices catalog")
        self._entries = {}
        for entry in catalog["voices"]:
            if not isinstance(entry, dict) or not all(
                isinstance(entry.get(key), str) and entry[key].strip()
                for key in ("id", "name", "gender", "accent", "source", "license", "sha256")
            ):
                raise ValueError("incomplete voice catalog entry")
            key = entry["id"]
            gain = entry.get("gain_db", 0)
            prompt_speed = entry.get("prompt_speed", 1.0)
            filename = entry.get("filename", key + ".safetensors")
            if (not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", key)
                    or key in self._entries or key == "default"
                    or entry.get("pocket_model") != POCKET_MODEL
                    or not re.fullmatch(r"[0-9a-f]{64}", entry["sha256"])
                    or type(entry.get("size")) is not int or entry["size"] <= 0
                    or entry["license"] not in LICENSES
                    or (entry["license"] == "Hearwire" and entry["source"] != "Hearwire")
                    or (entry["license"] == "CC-BY-4.0" and not entry.get("attribution"))
                    or type(gain) not in (int, float) or not math.isfinite(gain)
                    or type(prompt_speed) not in (int, float) or not 0.5 <= prompt_speed <= 2.0
                    or not isinstance(filename, str) or not VOICE_FILE.fullmatch(filename)
                    or ("url" in entry and not isinstance(entry["url"], str))):
                raise ValueError(f"invalid voice catalog entry {key}")
            self._entries[key] = entry
        if "bella" not in self._entries:
            raise ValueError("catalog must include Bella")
        self._public = dict(self._entries)
        self.private_directory = self.cache / PRIVATE_DIRECTORY
        self.private_manifest = self.private_directory / PRIVATE_MANIFEST
        self.private_error = None
        self._private_signature = None
        self.reload()

    # Owner-private overlay. Registration is atomic and locked; readers pick up a changed
    # manifest on their next lookup (hot reload), or call reload() explicitly.

    def _manifest_signature(self):
        try:
            info = self.private_manifest.lstat()
        except FileNotFoundError:
            return None
        return info.st_mtime_ns, info.st_size, info.st_ino, info.st_mode

    def _load_private_manifest(self):
        """Securely read the overlay and return (private voices, retired copies).

        Missing means empty; anything unsafe or malformed raises. A retired copy is a row an older import
        saved under a retired ID with the exact state of the public voice that replaced it. It is not a
        voice, nothing reads its state file, and it does not invalidate the overlay; a rewrite of the
        manifest keeps it."""
        try:
            initial = self.private_manifest.lstat()
        except FileNotFoundError:
            return [], []
        if not _safe_file(initial):
            raise ValueError("unsafe private voice manifest")
        flags = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                 | getattr(os, "O_BINARY", 0))
        with os.fdopen(os.open(self.private_manifest, flags), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not _safe_file(info) or not os.path.samestat(initial, info):
                raise ValueError("unsafe private voice manifest")
            if os.name == "nt":
                from windows_acl import check_open_file
                if not check_open_file(self.private_manifest, stream):
                    raise ValueError("unsafe private voice manifest ACL")
            raw = stream.read(MAX_PRIVATE_MANIFEST_BYTES + 1)
        if len(raw) > MAX_PRIVATE_MANIFEST_BYTES:
            raise ValueError("private voice manifest exceeds the size limit")
        data = json.loads(raw.decode("utf-8"))
        if (not isinstance(data, dict) or data.keys() != {"version", "voices"} or data["version"] != 1
                or not isinstance(data["voices"], list) or len(data["voices"]) > MAX_PRIVATE_VOICES):
            raise ValueError("invalid private voice manifest")
        rows, retired, filenames = {}, {}, set()
        reserved = {key for key, row in self._public.items() if row["license"] != "Hearwire"} | set(VOICE_ALIASES)
        for raw_entry in data["voices"]:
            entry = self._retired_copy(raw_entry)
            found = retired if entry is not None else rows
            if entry is None:
                entry = _private_entry(raw_entry, reserved)
            if entry["id"] in rows or entry["id"] in retired or entry["filename"] in filenames:
                raise ValueError("duplicate private voice")
            filenames.add(entry["filename"])
            found[entry["id"]] = entry
        return [row for key, row in rows.items() if key not in self._public], list(retired.values())

    def _retired_copy(self, raw):
        """The validated row when raw is a retired copy (see _load_private_manifest), else None.

        The row must pass the private row schema an older import wrote, with the public state's digest
        and exact integer size; anything else is judged as an ordinary private row."""
        if not isinstance(raw, dict) or not isinstance(raw.get("id"), str):
            return None
        public = self._public.get(VOICE_ALIASES.get(raw["id"]))
        if public is None or retired_filenames(public) == []:
            return None
        try:
            entry = _private_entry(raw, ())
        except ValueError:
            return None
        if entry["sha256"] != public["sha256"] or entry["size"] != public["size"]:
            return None
        return entry

    def reload(self):
        """Re-read the owner-private overlay. A bad overlay is dropped whole; public voices stay usable."""
        signature = self._manifest_signature()
        try:
            rows, _retired = self._load_private_manifest()
            self.private_error = None
        except (OSError, ValueError) as exc:  # UnicodeDecodeError and JSON errors are ValueErrors
            rows = []
            self.private_error = str(exc)
        entries = dict(self._public)
        entries.update((row["id"], row) for row in rows)
        self._entries = entries
        self._private_signature = signature
        return [row["id"] for row in rows]

    def _refresh(self):
        if self._manifest_signature() != self._private_signature:
            self.reload()

    def private_entries(self):
        self._refresh()
        return [(key, dict(row)) for key, row in self._entries.items() if row.get("private")]

    def import_private(self, state, *, voice_id, name, gender, accent, sha256, size, gain_db=None, replace=False):
        """Install an owner-provided Pocket state as a private voice. Idempotent for identical inputs.

        ``sha256`` and ``size`` are the values measured when the state was exported; the bytes copied
        into the overlay must match them. Returns "installed", "replaced" or "unchanged".
        """
        if isinstance(sha256, str):
            sha256 = sha256.strip().lower()
        if not isinstance(voice_id, str) or not VOICE_ID.fullmatch(voice_id):
            raise ValueError("private voice ID must be lowercase letters, digits, - or _")
        if voice_id in self._public or voice_id in VOICE_ALIASES or voice_id == "default":
            raise ValueError(f"{voice_id} is a public or retired voice ID; choose another private ID")
        raw = dict(id=voice_id, name=name, gender=gender, accent=accent, sha256=sha256, size=size,
                   pocket_model=POCKET_MODEL, filename=f"{voice_id}.safetensors")
        if gain_db is not None:
            raw["gain_db"] = gain_db
        entry = _private_entry(raw, {*self._public, *VOICE_ALIASES})
        directory = self.private_directory
        hub_store.make_directory(directory, parents=True)
        with hub_store.locked(directory):
            current, retired = self._load_private_manifest()  # never overwrite an overlay we cannot read
            existing = next((row for row in current if row["id"] == voice_id), None)
            if existing:
                # Publish new audio under its own name. A failed manifest write must
                # leave the previously selected voice playable, including after a crash.
                entry["filename"] = (existing["filename"] if existing["sha256"] == sha256
                                     else f"{voice_id}.{sha256}.safetensors")
            target = directory / entry["filename"]
            if existing is not None and existing != entry and not replace:
                raise FileExistsError(f"private voice {voice_id} is already installed with different contents;"
                                      " pass --replace to update it")
            if existing is None and len(current) + len(retired) >= MAX_PRIVATE_VOICES:
                raise ValueError(f"at most {MAX_PRIVATE_VOICES} private voices are supported")
            unchanged = existing == entry
            if unchanged:
                try:
                    with target.open("rb") as stream:
                        _verify(entry, stream)
                except OSError:
                    unchanged = False
            if not unchanged:
                with Path(state).open("rb") as src:
                    if not stat.S_ISREG(os.fstat(src.fileno()).st_mode):
                        raise ValueError("private voice state must be a regular file")
                    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".import-")
                    try:
                        with os.fdopen(fd, "wb") as out:
                            _verify(entry, src, out)  # checks the bytes actually copied
                        os.replace(tmp, target)
                    finally:
                        Path(tmp).unlink(missing_ok=True)
                # Retired copies stay listed: an older build still reads them as its own voice.
                rows = retired + [row for row in current if row["id"] != voice_id] + [entry]
                try:
                    hub_store.write(self.private_manifest, _manifest_text(rows), private=True)
                except OSError:
                    if not existing or existing["filename"] != entry["filename"]:
                        target.unlink(missing_ok=True)
                    raise
                if existing and existing["filename"] != entry["filename"]:
                    (directory / existing["filename"]).unlink(missing_ok=True)
        self.reload()
        if self.private_error is not None:
            raise OSError(f"private voice manifest did not reload: {self.private_error}")
        return "unchanged" if unchanged else "replaced" if existing is not None else "installed"

    def remove_private(self, voice_id):
        """Unregister a private voice and delete its state. Selections of it fall back to Bella."""
        directory = self.private_directory
        if not self.private_manifest.exists():
            return False
        with hub_store.locked(directory):
            current, retired = self._load_private_manifest()
            entry = next((row for row in current if row["id"] == voice_id), None)
            if entry is None:
                return False
            hub_store.write(self.private_manifest,
                            _manifest_text(retired + [row for row in current if row["id"] != voice_id]),
                            private=True)
            (directory / entry["filename"]).unlink(missing_ok=True)
        self.reload()
        return True

    def entry(self, name):
        self._refresh()
        if isinstance(name, str):
            key = canonical_voice(name).strip().lower()
            if key in self._entries:
                return dict(self._entries[key])
        raise ValueError(f"unknown voice {name!r}")

    def _read_preferences(self, *, stored=False):
        try:
            with self.settings.open("rb") as stream:
                raw = stream.read(MAX_PREFERENCE_BYTES + 1)
            if len(raw) > MAX_PREFERENCE_BYTES:
                raise ValueError("voice preferences exceed the file size limit")
            prefs = json.loads(raw.decode("utf-8"))
        except FileNotFoundError:
            return {"default": "bella", "agents": {}}
        if not isinstance(prefs, dict) or not isinstance(prefs.get("agents"), dict):
            raise ValueError("invalid voice preferences")
        prefs["default"] = canonical_voice(prefs.get("default"))
        prefs["agents"] = {agent: canonical_voice(name) for agent, name in prefs["agents"].items()}
        self._known(prefs.get("default"))
        for agent, name in prefs["agents"].items():
            if not _valid_agent(agent):
                raise ValueError("invalid agent in voice preferences")
            self._known(name)
        if stored:
            return prefs
        prefs["default"] = self.compatible_selection(prefs["default"])
        prefs["agents"] = {agent: self.compatible_selection(name) for agent, name in prefs["agents"].items()}
        # A removed or currently unreadable private voice falls back to Bella without
        # rewriting the file, so it comes back once the overlay is valid again.
        if prefs["default"] not in self._entries:
            prefs["default"] = "bella"
        prefs["agents"] = {agent: name for agent, name in prefs["agents"].items() if name in self._entries}
        return prefs

    def compatible_selection(self, name):
        name = canonical_voice(name)
        key = name.strip().lower() if isinstance(name, str) else None
        if key in RETIRED_VOICES and key not in self._entries:
            with _retired_lock:
                first = key not in _reported_retired
                _reported_retired.add(key)
            if first:
                self.warn(f"Voice '{key}' is no longer in the catalog. Using Bella.")
            return "bella"
        return name

    def _known(self, name):
        self._refresh()
        if isinstance(name, str) and (name in self._entries
                                      or (VOICE_ID.fullmatch(name) and name not in self._public
                                          and name != "default")):
            return
        self.entry(name)

    def _preferences(self):
        if not self.settings.exists():
            return {"default": "bella", "agents": {}}
        with hub_store.locked(self.settings.parent):
            return self._read_preferences()

    def snapshot(self):
        self._refresh()
        rows = []
        for row in self._entries.values():
            try:
                self.state_path(row["id"])
                engine = "pocket"
            except OSError:
                engine = "kokoro" if self.builtin_ready(row["id"]) else None
            status = "installed" if engine else "downloadable" if row.get("url") else "install required"
            rows.append(dict(row, installed=engine is not None, status=status, engine=engine))
        return dict(self._preferences(), voices=rows)

    def builtin_ready(self, name):
        return name == "bella" and all((self.checkout / "models" / file).is_file() for file in BUILTIN_FILES)

    def prepare(self, name, *, allow_download=True):
        """Use a verified local Pocket state or the Kokoro voice from setup."""
        entry = self.entry(name)
        name = entry["id"]
        try:
            self.state_path(name)
        except OSError:
            if self.builtin_ready(name) and (not entry.get("url") or not allow_download):
                return "kokoro"
            if not allow_download:
                raise
            if name == "bella" and not entry.get("url"):
                raise FileNotFoundError("Install Hearwire's built-in Bella models before using this voice. Run hearwire doctor --json.") from None
            self.state_path(name, download=True)
        return "pocket"

    def available(self, name):
        """True when this machine can speak the voice without a download or a network call.

        A cheap presence and size check; loading the state verifies the checksum."""
        try:
            entry = self.entry(name)
        except ValueError:
            return False
        if self.builtin_ready(entry["id"]):
            return True
        filename = entry.get("filename", entry["id"] + ".safetensors")
        # Private states live only in the overlay, as in state_path(). A public voice is read only from the
        # ordinary voice folders, under its current name or a retired one.
        paths = ((self.private_directory / filename,) if entry.get("private") else
                 (self.cache / filename, self.directory / filename, self.cache / "verified" / entry["sha256"] / filename,
                  *self._retired_sources(entry)))
        for path in paths:
            try:
                if path.is_file() and path.stat().st_size == entry["size"]:
                    return True
            except OSError:
                continue
        return False

    def _retired_sources(self, entry):
        """Where a public entry's state may be saved under a retired ID, in lookup order: the cache, the
        checkout's voices folder and the verified store. The private folder is never a source."""
        return [folder / name for name in retired_filenames(entry)
                for folder in (self.cache, self.directory, self.cache / "verified" / entry["sha256"])]

    def _hub_choice(self, job):
        """The hub's picker choice relayed with this job, limited to voices installed here."""
        shared = shared_preferences(job.get(HUB_VOICES_FIELD))
        if shared is None:
            return None
        names = [shared["agents"][key] for key in (job.get("agent"), job.get("source"))
                 if isinstance(key, str) and key in shared["agents"]]
        for name in (*names[:1], shared["default"]):
            replacement = self.compatible_selection(name)
            if replacement != name:
                return replacement
            if name in self._entries and self.available(name):
                return name
        return None

    def resolve(self, job=None, *, announcement=False, announce_agent=True):
        if announcement and not announce_agent:
            return "bella"
        if job is not None and not isinstance(job, dict):
            raise ValueError("expected a voice job")
        if job is not None and HUB_VOICES_FIELD in job:
            choice = self._hub_choice(job)
            if choice is not None:
                return choice
        prefs = self._preferences()
        if job is not None:
            for field in ("agent", "source"):
                key = job.get(field)
                if isinstance(key, str) and key in prefs["agents"]:
                    return prefs["agents"][key]
        return prefs["default"]

    def select(self, name, agent=None, *, allow_download=True):
        if agent is not None and not _valid_agent(agent):
            raise ValueError("invalid agent name")
        clear = agent is not None and isinstance(name, str) and name.strip().lower() == "default"
        if not clear:
            replacement = self.compatible_selection(name)
            if replacement == canonical_voice(name):
                self.prepare(replacement, allow_download=allow_download)
            name = self.entry(replacement)["id"]
        if hub_store.native_windows_hub_path(self.settings.parent):
            hub_store.private_windows_directory(self.settings.parent, parents=True)
        with hub_store.locked(self.settings.parent):
            prefs = self._read_preferences(stored=True)
            if clear:
                prefs["agents"].pop(agent, None)
            elif agent is None:
                prefs["default"] = name
            else:
                if agent not in prefs["agents"] and len(prefs["agents"]) >= MAX_AGENTS:
                    raise ValueError(f"voice preferences support at most {MAX_AGENTS} agent overrides")
                prefs["agents"][agent] = name
            # The file stores a renamed voice under its retired ID (diana is written as biana). Older
            # speakers' legacy relay commands send this file to them verbatim, and an older build reads it
            # after a rollback; both only know the retired spelling. Every reader here canonicalises it.
            hub_store.write(self.settings, json.dumps(dict(prefs, **wire_preferences(prefs)), indent=2) + "\n")
        return self.snapshot()

    def known_agent(self, agent, advertised):
        if not _valid_agent(agent):
            return False
        from agent_adapters import ADAPTERS
        from t3_adapter import BUILT_IN, NAMES

        return (agent in ADAPTERS or agent in {"generic", "t3", "local"}
                or agent in NAMES or agent in BUILT_IN or agent in BUILT_IN.values()
                or agent in self._preferences()["agents"]
                or agent in advertised)

    def configured_state_path(self, path):
        """Verify configured catalog states and preserve explicit local owner states.

        A configured file under a public voice's current or retired name, in the checkout, the cache or its
        verified store, resolves through that voice's verified lookup. A path in the private folder resolves
        only through a private voice row that names it; otherwise it is returned untouched and not opened."""
        path = Path(path)
        parent = path.parent.resolve()
        if parent == self.private_directory.resolve():
            # Only a private voice row claims a file here; any other explicit private path is the owner's.
            for key, entry in self.private_entries():
                if _same_name(entry["filename"], path.name):
                    return self.state_path(key)
            return path
        verified = parent.parent == (self.cache / "verified").resolve()
        if parent in (self.directory.resolve(), self.cache.resolve()) or verified:
            if not verified and _same_name(path.name, "bella.safetensors"):
                return self.state_path("bella")
            for key, entry in self._public.items():
                names = (entry.get("filename", key + ".safetensors"), *retired_filenames(entry))
                if (not verified or parent.name == entry["sha256"]) and any(
                        _same_name(path.name, name) for name in names):
                    return self.state_path(key)
        return path

    def install_public_states(self, source=None):
        """Install release states individually and return any rows that failed verification or delivery."""
        from install_paths import make_directory, read
        from verified_download import publish

        failures = {}
        for name, entry in self._public.items():
            try:
                self.state_path(name)
                continue
            except OSError:
                pass
            filename = entry.get("filename", name + ".safetensors")
            target = self.cache / "verified" / entry["sha256"] / filename
            try:
                incoming = _open_release_state(entry) if source is None else _open_local_state(source, entry, read)
                with incoming as stream:
                    make_directory(target.parent)
                    publish(stream, target, sha256=entry["sha256"], size=entry["size"], max_bytes=entry["size"])
            except (OSError, ValueError, http.client.HTTPException) as exc:
                failures[name] = exc
        return failures

    @property
    def public_names(self):
        return tuple(self._public)

    def _adopt_retired_state(self, entry, target, *, replace):
        """Copy a verified state saved under a retired ID in an ordinary voice folder to target. The source
        stays where it is.

        Each source is opened once, and the bytes copied are the bytes verified. A source that is missing,
        changes, holds other bytes or cannot be published at target is skipped. Returns target, which then
        holds the verified copy, or None."""
        for source in self._retired_sources(entry):
            try:
                stream = _open_regular(source)
            except OSError:
                continue
            with stream:
                if self._publish_copy(entry, stream, target, replace=replace):
                    return target
        return None

    def _publish_copy(self, entry, stream, target, *, replace):
        """Copy stream to target through a verified sibling temporary file; True once target holds it."""
        try:
            hub_store.make_directory(target.parent, parents=True)
            fd, tmp = tempfile.mkstemp(dir=target.parent)
        except OSError:
            return False
        try:
            with os.fdopen(fd, "wb") as out:
                _verify(entry, stream, out)
            if replace:
                os.replace(tmp, target)
            else:
                try:
                    os.link(tmp, target)
                except FileExistsError:
                    pass  # a concurrent install published it; verified below
            with target.open("rb") as published:
                _verify(entry, published)
            return True
        except OSError:
            return False
        finally:
            try:
                Path(tmp).unlink(missing_ok=True)
            except OSError as exc:
                self.warn(f"Could not remove the temporary voice file {tmp}: {exc}")

    def state_path(self, name, *, download=False):
        entry = self.entry(name)
        filename = entry.get("filename", entry["id"] + ".safetensors")
        if entry.get("private"):
            # Private states only come from the overlay directory and are never downloaded.
            path = self.private_directory / filename
            try:
                with path.open("rb") as stream:
                    _verify(entry, stream)
            except FileNotFoundError:
                raise FileNotFoundError(f"{entry['name']} is a private voice that is not installed here") from None
            return path
        target = self.cache / filename
        # A damaged legacy cache may be an owner's own state. Keep it intact.
        recovered = self.cache / "verified" / entry["sha256"] / filename
        invalid = None
        for path in (target, self.directory / filename, recovered):
            try:
                with path.open("rb") as stream:
                    _verify(entry, stream)
                return path
            except FileNotFoundError:
                continue
            except OSError as exc:
                invalid = exc
        adopted = self._adopt_retired_state(entry, recovered if invalid is not None else target,
                                            replace=invalid is not None)
        if adopted is not None:
            return adopted
        if not download or not entry.get("url"):
            if invalid is not None:
                raise invalid
            if not entry.get("url"):
                raise FileNotFoundError(f"{entry['name']} is not installed. Rerun the installer to get its voice state.")
            raise FileNotFoundError(f"{entry['name']} is not downloaded ({filename})")

        if invalid is not None:
            target = recovered
        hub_store.make_directory(target.parent, parents=True)
        fd, tmp = tempfile.mkstemp(dir=target.parent)
        try:
            with os.fdopen(fd, "wb") as out, _open_asset(entry["url"], self.directory) as src:
                _verify(entry, src, out)
            # Publish complete bytes only, without replacing a concurrent install.
            if target == recovered:
                os.replace(tmp, target)
                return target
            try:
                os.link(tmp, target)
            except FileExistsError:
                with target.open("rb") as stream:
                    _verify(entry, stream)
            return target
        except http.client.HTTPException as exc:
            raise OSError(f"voice download failed for {name}") from exc
        finally:
            Path(tmp).unlink(missing_ok=True)
