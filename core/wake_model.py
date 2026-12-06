"""Pinned, offline sherpa-onnx keyword spotter for the desktop wake names."""
import hashlib
import os
from pathlib import Path
import tarfile

from hub_store import make_directory, temporary_directory
import verified_download

RATE = 16_000
FRAME = 512
MODEL = "sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01"
ARCHIVE = MODEL + ".tar.bz2"
URL = "https://github.com/k2-fsa/sherpa-onnx/releases/download/kws-models/" + ARCHIVE
SIZE = 17_626_723
SHA256 = "f170013b4716e41b62b9bfd809687c207cef798ef9bc6534d524e17af9b6561a"
SUFFIX = "-epoch-12-avg-2-chunk-16-left-64.int8.onnx"
FILES = {
    "encoder" + SUFFIX: (4_807_159, "1e721676515bcd42a186979733981213c66c80db680e1cc582dfedf3be76e678"),
    "decoder" + SUFFIX: (277_985, "e40ff43297abe815e8898494c17e71bba2152d9d40fa3eb803f75d0f7533329a"),
    "joiner" + SUFFIX: (163_380, "eae9da0c7e1e6c6a3f4cc42d167899c388f6c6701b94cb96320e4f55df79624c"),
    "tokens.txt": (5_006, "fd2ded4050a55d2b1578870ba8697d02371980217806b7558bd0a5cc60f3ba53"),
}
# Tokenized with the BPE model in the pinned archive. Both spellings of Hearwire
# have the same spoken form. Bare Bella is intentionally opt-in.
KEYWORDS = {
    "Hey Bella": ("\u2581HE Y \u2581BE LL A @hey_bella",),
    "Bella": ("\u2581BE LL A @bella",),
    "Hearwire": ("\u2581HE AR W I RE @hearwire", "\u2581HE AR \u2581W I RE @hearwire"),
}


def matches(path, size, digest):
    try:
        with path.open("rb") as data:
            return (os.fstat(data.fileno()).st_size == size
                    and hashlib.file_digest(data, "sha256").hexdigest() == digest)
    except FileNotFoundError:
        return False


def ready(directory):
    return all(matches(directory / name, size, digest) for name, (size, digest) in FILES.items())


def install(directory, announce):
    """Called only from an explicit local enable action."""
    if ready(directory):
        return
    make_directory(directory, parents=True)
    announce(f"Wake model download: {SIZE:,} bytes ({SIZE / 1e6:.2f} MB).")
    with temporary_directory(directory) as stage:
        archive = Path(stage) / ARCHIVE
        verified_download.download(URL, archive, size=SIZE, max_bytes=SIZE, sha256=SHA256)
        with tarfile.open(archive, "r:bz2") as package:
            for name, (size, digest) in FILES.items():
                member = package.getmember(f"{MODEL}/{name}")
                if not member.isfile() or member.size != size:
                    raise ValueError("Unexpected wake model archive member")
                with package.extractfile(member) as source:
                    verified_download.publish(source, directory / name, size=size, max_bytes=size, sha256=digest)


def load_sherpa():
    if os.name == "nt":
        # Resolve the pinned ORT DLL before sherpa looks along the Windows DLL
        # search path. An older onnxruntime.dll can already be present on PATH.
        import ctypes
        from importlib.util import find_spec

        ort = find_spec("onnxruntime")
        if ort is None or ort.origin is None:
            raise ImportError("Wake needs the installed ONNX Runtime")
        ctypes.WinDLL(str(Path(ort.origin).parent / "capi" / "onnxruntime.dll"))
    import sherpa_onnx

    return sherpa_onnx


class Spotter:
    def __init__(self, directory, phrases, threshold):
        import numpy as np

        if not ready(directory):
            raise ValueError("Wake model is missing or changed. Run hearwire wake on to repair it.")
        sherpa = load_sherpa()
        self.np = np
        keywords = "\n".join(line for phrase in phrases for line in KEYWORDS[phrase]) + "\n"
        # The high-level API reads a file at construction. It contains static
        # keyword tokens only and never receives audio.
        with temporary_directory(directory) as stage:
            path = Path(stage) / "keywords.txt"
            path.write_text(keywords, encoding="utf-8")
            self.engine = sherpa.KeywordSpotter(
                tokens=str(directory / "tokens.txt"),
                encoder=str(directory / ("encoder" + SUFFIX)),
                decoder=str(directory / ("decoder" + SUFFIX)),
                joiner=str(directory / ("joiner" + SUFFIX)),
                keywords_file=str(path),
                num_threads=1,
                keywords_threshold=threshold,
                keywords_score=1,
                provider="cpu",
            )
        self.reset()

    def reset(self):
        self.stream = self.engine.create_stream()

    def feed(self, frame):
        return self._feed(self.stream, frame)

    def _feed(self, stream, frame):
        samples = self.np.frombuffer(frame, "<i2").astype(self.np.float32) / 32768
        stream.accept_waveform(RATE, samples)
        while self.engine.is_ready(stream):
            self.engine.decode_stream(stream)
            # Reading a keyword result consumes it, including its timestamps.
            result = self.engine.keyword_spotter.get_result(stream)
            if result.keyword:
                return result.keyword.strip(), result.timestamps
        return None

    def after_keyword(self, history, keyword):
        """Recover the trailing span only when the short replay aligns the keyword."""
        # The Python binding reports segment-relative timestamps and omits the
        # segment offset. Replay less than the model's 1.5 s silence reset.
        history = list(history)[-45:]
        stream = self.engine.create_stream()
        for i, frame in enumerate(history):
            result = self._feed(stream, frame)
            if result:
                if result[0] != keyword or not result[1] or i < len(history) - 7:
                    return []
                end = int((result[1][-1] + 0.12) * RATE)
                first = (end + FRAME - 1) // FRAME
                return history[first:] if 0 < first <= len(history) else []
        return []
