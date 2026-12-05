"""Render the Settings > Sound mix preview: the same short Bella line over a made-up music bed.

Nothing is captured and nothing is downloaded. The bed is synthesised here (deterministic, so
every preview sounds the same), the line is a bundled clip, and the background goes through the
same mapping (sound_mix) and the same low-pass coefficients bgfx uses, with bgfx's attack and
release. Without the background filter (no VB-Cable) the preview does what the ducker does: the
level only, stepped just before she speaks. Standard library only, so the tray needs no numpy.
"""
import array
import io
import math
from pathlib import Path
import wave

import sound_mix

SR = 24000
BLOCK = SR // 100                      # bgfx glides once per 10 ms block
LEAD_S, TAIL_S = 1.2, 1.4              # background alone before and after the line
VOICE_GAP_S = 0.15                     # the filter starts closing just before she speaks
DUCK_RAMP_S = 0.03
CLIP = Path(__file__).resolve().with_name("mix_preview_voice.wav")
BED_RMS = 0.11                         # about -19 dBFS: a song at a comfortable level


def read_clip(path=CLIP):
    """The bundled line as floats at SR (16-bit mono WAV, linear resampling)."""
    with wave.open(str(path), "rb") as clip:
        if clip.getnchannels() != 1 or clip.getsampwidth() != 2:
            raise ValueError("The preview clip must be 16-bit mono.")
        rate = clip.getframerate()
        raw = array.array("h", clip.readframes(clip.getnframes()))
    src = [v / 32768 for v in raw]
    if rate == SR:
        return src
    n = int(len(src) * SR / rate)
    out = []
    step = rate / SR
    for i in range(n):
        pos = i * step
        k = int(pos)
        f = pos - k
        a = src[k]
        b = src[k + 1] if k + 1 < len(src) else 0.0
        out.append(a + (b - a) * f)
    return out


def bed(n):
    """A loop-like music bed with lows, mids and bright highs, so muffle is easy to hear."""
    table_size = 2048
    saw = [sum(math.sin(2 * math.pi * h * i / table_size) / h for h in range(1, 13)) * 0.55
           for i in range(table_size)]
    notes = (110.0, 220.0, 261.63, 329.63, 392.0)          # A minor 7 over a low A
    weights = (0.5, 0.32, 0.26, 0.24, 0.2)
    out = [0.0] * n
    for hz, w in zip(notes, weights):
        phase, inc = 0.0, hz * table_size / SR
        for i in range(n):
            out[i] += saw[int(phase)] * w
            phase += inc
            if phase >= table_size:
                phase -= table_size
    seed = 0x2545F491                                        # deterministic noise: same bed every time
    beat = SR // 4
    for i in range(n):
        seed = (seed * 1103515245 + 12345) & 0x7FFFFFFF
        k = i % beat
        out[i] += math.exp(-k / (SR * 0.018)) * ((seed / 0x3FFFFFFF) - 1.0) * 0.5   # a bright hi-hat
    rms = math.sqrt(sum(v * v for v in out) / max(1, n))
    scale = BED_RMS / max(rms, 1e-9)
    fade = int(0.05 * SR)
    for i in range(n):
        g = scale
        if i < fade:
            g *= i / fade
        elif i >= n - fade:
            g *= (n - 1 - i) / fade
        out[i] *= g
    return out


def _glide(ms):
    return 1 - math.exp(-BLOCK / (SR * max(1.0, float(ms)) / 1000))


def render(mix, *, filtered, config=None, voice=None):
    """The preview as floats: (samples, speaking_start, speaking_end) in samples."""
    config = config or {}
    voice = read_clip() if voice is None else voice
    start = int(LEAD_S * SR)
    v_at = start + int(VOICE_GAP_S * SR)
    end = v_at + len(voice) + int(0.12 * SR)
    n = end + int(TAIL_S * SR)
    out = bed(n)

    hz, gain = sound_mix.cutoff_for(mix.muffle), sound_mix.background_gain(mix)
    if filtered:
        att, rel = _glide(config.get("bgfx_attack_ms", 180)), _glide(config.get("bgfx_release_ms", 900))
        q = float(config.get("bgfx_q", 0.8))
        state = [[0.0, 0.0, 0.0, 0.0], [0.0, 0.0, 0.0, 0.0]]     # x1, x2, y1, y2 for two biquads
        amt = 0.0
        for b0 in range(0, n, BLOCK):
            goal = 1.0 if start <= b0 < end else 0.0
            amt += (goal - amt) * (att if goal > amt else rel)
            fc = math.exp(math.log(sound_mix.OPEN_HZ) + amt * (math.log(hz) - math.log(sound_mix.OPEN_HZ)))
            c0, c1, c2, d1, d2 = sound_mix.lowpass(fc, q, SR)
            level = 1.0 + amt * (gain - 1.0)
            for i in range(b0, min(n, b0 + BLOCK)):
                x = out[i]
                for s in state:
                    y = c0 * x + c1 * s[0] + c2 * s[1] - d1 * s[2] - d2 * s[3]
                    s[0], s[1], s[2], s[3] = x, s[0], y, s[2]
                    x = y
                out[i] = x * level
    else:
        ramp = int(DUCK_RAMP_S * SR)
        release = end + int(float(config.get("duck_release_ms", 600)) / 1000 * SR)
        for i in range(n):
            if start <= i < release:
                k = min(1.0, (i - start) / ramp, (release - i) / ramp)
                out[i] *= 1.0 + k * (gain - 1.0)

    g = sound_mix.voice_gain(mix)
    for k, v in enumerate(voice):
        out[v_at + k] += v * g
    return out, start, end


def to_wav(samples):
    ceiling = 0.95
    pcm = array.array("h", (int(32767 * max(-ceiling, min(ceiling, v))) for v in samples))
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(pcm.tobytes())
    return buffer.getvalue()


def preview_wav(mix, *, filtered, config=None):
    return to_wav(render(mix, filtered=filtered, config=config)[0])
