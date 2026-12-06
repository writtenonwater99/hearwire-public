"""Synthetic, microphone-free keyword benchmark."""
if __name__ == "__main__":  # run by path from core/: hook/ and desktop/ live at the checkout root
    import sys as _sys
    from os.path import abspath as _abspath, dirname as _dirname
    if _dirname(_dirname(_abspath(__file__))) not in _sys.path:
        _sys.path.insert(1, _dirname(_dirname(_abspath(__file__))))
import argparse
from fractions import Fraction
from pathlib import Path
import time

import numpy as np
from scipy.signal import resample_poly

from wake_model import FRAME, RATE, Spotter

VOICES = ("af_bella", "af_heart", "af_sarah", "af_nicole", "am_michael", "am_adam", "bf_emma", "bm_george")
COMMANDS = (
    "check the last build", "tell the next thread what happened",
    "what is the weather in Boston", "read the new message", "stop listening",
    "where did that report go", "add a test for the parser", "explain the first result",
)
SPEECH = (
    "Hey fella, could you tell her to bring an umbrella? The weather's getting better.",
    "They brought Bella and Ella along. We said hello at the store and then we walked home.",
    "Hey, Bill! The bell over there has been ringing since the beginning of the show.",
    "Yesterday we asked the developer to build the library and check the latest result.",
    "I heard a melody outside the window while the rain fell on the roof.",
    "The bags were already packed, but we still needed to tell a friend about the trip.",
    "Well, I thought you meant the other fellow. Let's settle this before dinner.",
    "I think the headline said the local team had an incredible game last night.",
    "Play the song from the third album again, then turn off the radio before bed.",
    "There are yellow flowers near the elevator, and I can't remember who left them there.",
    "We have a little more time before the train leaves, so let's pick up some coffee.",
    "The new test runner found a problem with the client at the end of the session.",
)
TOPICS = ("local theater", "weekend markets", "a software release", "summer travel",
          "a broken elevator", "town history", "the morning train", "radio shows")
NEAR_MISSES = (
    "Hey Stella, tell her to take an umbrella. The fella at the door said it might rain.",
    "Hey, tell her the fellow with the red umbrella is running late. Ella can wait here.",
    "Is Bella's sister here? Can you tell her? A fella left an umbrella beside the theater.",
    "Hey, Valerie, tell a friend the yellow umbrella is ready. See you later, Stella.",
)
FOREIGN = (
    ("es", "Hola Estela. Dile a tu amiga que olvidó el paraguas. La radio anuncia lluvia."),
    ("fr-fr", "Salut Stella, dis-lui de prendre son parapluie. Cette chanson passe à la radio."),
    ("de", "Hallo Stella. Sag ihr, dass der Schirm an der Tür steht. Jetzt kommt die Musik."),
)


def pcm(audio):
    return (np.clip(audio, -1, 0.9999) * 32768).astype("<i2")


def distance(i, j, k):
    return (i + j + k) % 3


def noise_level(i, j, k):
    return (i + 2 * j + k) % 3


def vary(source, i, j, k, rng):
    gain = (0.95, 0.48, 0.23)[distance(i, j, k)]
    delay = (0, 280, 660)[distance(i, j, k)]
    body = np.pad(source * gain, (RATE // 8, RATE))
    if delay:
        body[delay:] += 0.25 * body[:-delay]
    noise = (0, 0.0025, 0.006)[noise_level(i, j, k)]
    body += rng.normal(0, noise, len(body)) * (0.62 + 0.38 * np.sin(np.arange(len(body)) / 3400))
    return pcm(body)


def frames(audio):
    audio = np.pad(audio, (0, -len(audio) % FRAME))
    return (frame.tobytes() for frame in audio.reshape(-1, FRAME))


def synthesize(directory):
    from kokoro_onnx import Kokoro

    tts = Kokoro(str(directory / "kokoro-v1.0.onnx"), str(directory / "voices-v1.0.bin"))
    rng = np.random.default_rng(612)
    def create(text, voice, speed):
        audio, rate = tts.create(text, voice=voice, speed=speed,
                                 lang="en-gb" if voice.startswith("b") else "en-us")
        return resample_poly(audio, RATE, rate)

    for i, voice in enumerate(VOICES):
        for j, (lang, text) in enumerate(FOREIGN):
            audio, rate = tts.create(text, voice=voice, speed=1, lang=lang)
            np.save(directory / f"foreign-{i}-{j}.npy", resample_poly(audio, RATE, rate))
        for j, text in enumerate(NEAR_MISSES):
            np.save(directory / f"near-{i}-{j}.npy", create(text, voice, (0.9, 1, 1.12, .96)[j]))
        for j, topic in enumerate(TOPICS):
            first = SPEECH[(i + j) % len(SPEECH)]
            second = SPEECH[(i + 2 * j + 4) % len(SPEECH)]
            text = f"Today on the program we're talking about {topic}. {first} {second}"
            np.save(directory / f"speech-{i}-{j}.npy", create(text, voice, (0.87, 1.0, 1.13)[j % 3]))
    print("Generated negative sources.", flush=True)
    for i, voice in enumerate(VOICES):
        for j in range(12):
            for k, speed in enumerate((0.82, 1, 1.18)):
                command = COMMANDS[(i + j) % len(COMMANDS)]
                text = f"Hey Bella. {command}." if j % 2 else f"Hey Bella, {command}."
                source = create(text, voice, speed)
                np.save(directory / f"positive-{i}-{j}-{k}.npy", vary(source, i, j, k, rng))
        print("Generated", voice, flush=True)


def separated(directory):
    from kokoro_onnx import Kokoro

    tts = Kokoro(str(directory / "kokoro-v1.0.onnx"), str(directory / "voices-v1.0.bin"))
    rng = np.random.default_rng(62)
    for i, voice in enumerate(VOICES):
        for k, speed in enumerate((0.82, 1, 1.18)):
            lang = "en-gb" if voice.startswith("b") else "en-us"
            phrase, rate = tts.create("Hey Bella.", voice=voice, speed=speed, lang=lang)
            rendered = [resample_poly(tts.create(command + ".", voice=voice, speed=speed, lang=lang)[0],
                                      RATE, rate) for command in COMMANDS]
            phrase = resample_poly(phrase, RATE, rate)
            for j in range(12):
                np.save(directory / f"keyword-{i}-{j}-{k}.npy", vary(phrase, i, j, k, rng))
                np.save(directory / f"command-{i}-{j}-{k}.npy", vary(rendered[(i+j) % len(COMMANDS)], i, j, k, rng))
        print("Generated separate phrase and command", voice, flush=True)


def negative(directory, category, seconds, split=None):
    rng = np.random.default_rng(100 + category + 1000 * (split or 0))
    pattern = ("near-0-*.npy",) if category == 3 else ("speech-*.npy", "foreign-*.npy", "near-*.npy")
    sources = [p for glob in pattern for p in sorted(directory.glob(glob))]
    speech = [np.load(p) for p in sources if split is None or int(p.stem.rsplit("-", 1)[1]) % 2 == split]
    if not speech:
        raise ValueError("Generate the synthetic clips first")
    total = 0
    target = seconds * RATE
    while total < target:
        voice = speech[rng.integers(len(speech))] * rng.uniform(0.55, 1)
        voice = np.pad(voice, (0, rng.integers(2200, 8000)))
        if category in (1, 2):
            t = np.arange(len(voice)) / RATE
            notes = (130.81, 164.81, 196, 261.63) * 2
            music = sum(np.sin(t * 2 * np.pi * note) * np.exp(-np.mod(t + j / 4, .8) * 7)
                        for j, note in enumerate(notes))
            if category == 1:
                voice = music * 0.065 + voice * (0.38 + 0.12 * np.sin(t * 5))
            else:
                other = np.resize(speech[rng.integers(len(speech))], len(voice))
                voice = voice * 0.65 + other * 0.23 + music * 0.04
                voice += rng.normal(0, 0.005, len(voice))
        segment = pcm(voice[:target - total])
        yield segment
        total += len(segment)


def negative_frames(directory, category, seconds, split=None):
    leftover = np.empty(0, dtype="<i2")
    for segment in negative(directory, category, seconds, split):
        data = np.concatenate((leftover, segment))
        n = len(data) // FRAME * FRAME
        yield from frames(data[:n])
        leftover = data[n:]


def score(directory, model, thresholds):
    positive = sorted(directory.glob("positive-*.npy"))
    if len(positive) != len(VOICES) * 12 * 3:
        raise ValueError("Finish generating the 288 positive samples first")
    for threshold in thresholds:
        detector = Spotter(model, ("Hey Bella",), threshold)
        detections = []
        misses = [0] * len(VOICES)
        for path in positive:
            detector.reset()
            sample = np.load(path)
            for i, frame in enumerate(frames(sample)):
                hit = detector.feed(frame)
                if hit:
                    detections.append((i + 1) * FRAME / RATE - hit[1][-1])
                    break
            else:
                misses[int(path.stem.split("-")[1])] += 1
        false_accepts = []
        for category in range(4):
            detector.reset()
            count = 0
            for frame in negative_frames(directory, category, 960):
                if detector.feed(frame):
                    count += 1
                    detector.reset()
            false_accepts.append(count)
        print(f"{threshold=}, misses={sum(misses)}/{len(positive)} {misses}, "
              f"false accepts={false_accepts}/64 min, latency after last token "
              f"median {np.median(detections):.3f}s", flush=True)


def long_negative(directory, model, seconds, split, threshold):
    detector = Spotter(model, ("Hey Bella",), threshold)
    counts = []
    for category in range(4):
        detector.reset()
        count = 0
        for frame in negative_frames(directory, category, seconds, split):
            if detector.feed(frame):
                count += 1
                detector.reset()
        counts.append(count)
        print(f"{split=}, {threshold=}, {category=}, {count=}, {seconds=}", flush=True)
    print(f"{split=}, {threshold=}, {counts=}, rate={sum(counts) * 3600 / (4 * seconds):.3f}/h", flush=True)


def positive_scores(directory, detector):
    from collections import Counter

    counts = {key: Counter() for key in ("voice", "speed", "distance", "noise")}
    totals = {key: Counter() for key in counts}
    paths = sorted(directory.glob("positive-*.npy"))
    if len(paths) != 288:
        raise ValueError("Expected 288 positive fixtures")
    for path in paths:
        i, j, k = map(int, path.stem.split("-")[1:])
        values = dict(voice=VOICES[i], speed=(0.82, 1, 1.18)[k],
                      distance=distance(i, j, k), noise=noise_level(i, j, k))
        detector.reset()
        missed = not any(detector.feed(frame) for frame in frames(np.load(path)))
        for key, value in values.items():
            counts[key][value] += missed
            totals[key][value] += 1
    for key in counts:
        print(key, {value: f"{count}/{totals[key][value]}" for value, count in counts[key].items()}, flush=True)


def edit_distance(reference, words):
    row = list(range(len(words) + 1))
    for i, expected in enumerate(reference, 1):
        new = [i]
        for j, actual in enumerate(words, 1):
            new.append(min(row[j] + 1, new[-1] + 1, row[j - 1] + (actual != expected)))
        row = new
    return row[-1]


def command_wer(directory, model, threshold, whisper):
    from concurrent.futures import Future
    from tempfile import TemporaryDirectory
    import wake
    from stt import SpeechToText
    from talkback import words

    class Inline:
        def submit(self, fn, *args):
            future = Future()
            future.set_result(fn(*args))
            return future

    class Mic:
        queue = ()
        silent = False

        def drain(self):
            result, self.queue = self.queue, ()
            return list(result)

        def discard(self, active):
            self.queue = ()
            self.silent = active

        def close(self):
            self.queue = ()

    if len(list(directory.glob("command-*.npy"))) != 288:
        raise ValueError("Generate the separate command fixtures first")
    detector = Spotter(model, ("Hey Bella",), threshold)
    positive_scores(directory, detector)
    decoder = SpeechToText(model=str(whisper.resolve()))
    quiet = bytes(2 * FRAME)
    with TemporaryDirectory(dir=directory) as stage:
        root = Path(stage)
        wake.save_grant(root, True)
        for mode in ("one-breath", "two-beat"):
            errors = total = missing = captured_continuous = 0
            for path in sorted(directory.glob("positive-*.npy")):
                i, j, k = map(int, path.stem.split("-")[1:])
                suffix = f"{i}-{j}-{k}.npy"
                initial = path if mode == "one-breath" else directory / f"keyword-{suffix}"
                source = iter(frames(np.load(initial)))
                command = iter(frames(np.load(directory / f"command-{suffix}")))
                now = cue_at = 0.0
                mic, cue_played = Mic(), False

                def cue():
                    nonlocal cue_played, cue_at
                    cue_played, cue_at = True, now

                def capture(spotter, configured):
                    return wake.Capture(spotter, configured, cue=cue, clock=lambda: now)

                def notice(message):
                    raise RuntimeError(message)

                monitor = wake.Monitor(root, wake.Options(threshold=threshold), Inline(), notice,
                                       microphone=lambda _: mic, capture=capture)
                monitor.detector, monitor.token = detector, wake.grant(root)
                monitor.tick(lambda: True)
                now = 0.5
                got = None
                for _ in range(400):
                    now += FRAME / RATE
                    if mode == "two-beat" and cue_played and now - cue_at >= .20:
                        frame = next(command, quiet)
                    else:
                        frame = next(source, quiet)
                    if not mic.silent:
                        mic.queue = (frame,)
                    got = monitor.tick(lambda: True)
                    if got:
                        break
                monitor.close()
                reference = words(COMMANDS[(i + j) % len(COMMANDS)])
                actual = []
                if got:
                    clip = got[1]
                    captured_continuous += clip.continuous
                    audio = np.frombuffer(b"".join(clip.frames), "<i2").astype(np.float32) / 32768
                    actual = words(decoder.transcribe_for_review(audio)[0])
                else:
                    missing += 1
                errors += edit_distance(reference, actual)
                total += len(reference)
            print(f"{mode}: {errors}/{total} word errors ({100 * errors/total:.2f}%), "
                  f"{missing} no capture, {captured_continuous} continuous captures", flush=True)


def realtime(directory, model, threshold):
    import psutil
    import shutil
    from concurrent.futures import ThreadPoolExecutor
    from tempfile import TemporaryDirectory, TemporaryFile
    import wake

    # Generate and stage the synthetic replay before starting the measured
    # process. During the run, read one native-rate block at a time.
    with TemporaryDirectory(dir=directory) as stage, TemporaryFile(dir=directory) as source:
        root = Path(stage)
        folder = wake.directory(root)
        folder.mkdir(parents=True)
        for name in ("tokens.txt", *(p.name for p in model.glob("*.int8.onnx"))):
            shutil.copyfile(model / name, folder / name)
        for frame in negative_frames(directory, 2, 600):
            source.write(np.repeat(np.frombuffer(frame, "<i2"), 3).tobytes())
        source.seek(0)

        class Replay:
            def __init__(self, device):
                self.adapter = wake.FrameAdapter(48000)
                self.frames = []

            def drain(self):
                data, self.frames = self.frames, []
                return [frame for block in data for frame in self.adapter.feed(block)]

            def close(self):
                self.frames.clear()

        process = psutil.Process()
        baseline = process.memory_info().rss
        wake.save_grant(root, True)
        unsupported = []
        with ThreadPoolExecutor(max_workers=1) as executor:
            configured = wake.Options(threshold=threshold)
            monitor = wake.Monitor(root, configured, executor, unsupported.append, microphone=Replay)
            allowed = lambda: not wake.blocked(root, root)
            try:
                while monitor.mic is None and not unsupported:
                    monitor.tick(allowed)
                    time.sleep(.025)
                if unsupported:
                    raise RuntimeError(unsupported[0])
                start = time.perf_counter()
                cpu = time.process_time()
                peak = rss = process.memory_info().rss
                count = ticks = 0
                print("Timed replay started.", flush=True)
                while count * FRAME < 600 * RATE:
                    ticks += 1
                    elapsed = ticks * 0.025
                    time.sleep(max(0, start + elapsed - time.perf_counter()))
                    while count * FRAME / RATE + FRAME / RATE <= elapsed + 1e-9:
                        data = source.read(FRAME * 6)
                        if data:
                            monitor.mic.frames.append(data)
                        count += 1
                    monitor.tick(allowed)
                    if not monitor.capture or monitor.capture.detected:
                        raise RuntimeError("Unexpected detection or capture failure during the idle-path replay")
                    if ticks % 40 == 0:
                        peak = max(peak, process.memory_info().rss)
                print(f"{time.perf_counter()-start:.2f}s, {time.process_time()-cpu:.2f} CPU seconds, "
                      f"RSS baseline/loaded/peak {baseline/2**20:.2f}/{rss/2**20:.2f}/{peak/2**20:.2f} MiB, "
                      "0 detections", flush=True)
            finally:
                monitor.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("generate", "separate", "score", "realtime", "negative", "wer"))
    parser.add_argument("directory", type=Path)
    parser.add_argument("--model", type=Path, default=Path("models/wake"))
    parser.add_argument("--thresholds", type=float, nargs="+", default=[0.25])
    parser.add_argument("--split", type=int, choices=(0, 1), default=0)
    parser.add_argument("--seconds", type=int, default=2700)
    parser.add_argument("--whisper", type=Path)
    args = parser.parse_args()
    if args.mode == "generate":
        synthesize(args.directory)
    elif args.mode == "separate":
        separated(args.directory)
    elif args.mode == "score":
        score(args.directory, args.model, args.thresholds)
    elif args.mode == "negative":
        long_negative(args.directory, args.model, args.seconds, args.split, args.thresholds[0])
    elif args.mode == "wer":
        if not args.whisper:
            parser.error("--whisper is required for WER")
        command_wer(args.directory, args.model, args.thresholds[0], args.whisper)
    else:
        realtime(args.directory, args.model, args.thresholds[0])


if __name__ == "__main__":
    main()
