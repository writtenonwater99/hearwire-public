"""Turn any sound file into a switch cue for speaker.py.

    .venv\\Scripts\\python.exe tools\\make_cue.py <in: mp3/wav/flac/ogg> cues\\switch.wav

Decodes, trims the silence around the sound, resamples to the speaker's 24 kHz, keeps stereo and
writes a 16-bit WAV. Then set "switch_cue_file": "cues/switch.wav" in config.json and restart the
speaker. The file is stored at full scale: the playback level is "switch_cue_gain" (its peak).
Prints level figures next to the generated two-note cue so the first loudness is close. Sound files
are not committed (cues/ is gitignored): keep the licence of whatever you use in mind."""
import sys, wave
import numpy as np, soundfile as sf
from scipy.signal import resample_poly
src, dst = sys.argv[1], sys.argv[2]
a, sr = sf.read(src, dtype="float32", always_2d=True)
SR = 24000
from math import gcd
g = gcd(SR, sr); a = resample_poly(a, SR // g, sr // g, axis=0).astype(np.float32)
env = np.abs(a).max(axis=1)
thr = env.max() * 10 ** (-50 / 20)                      # 50 dB under the peak
on = np.flatnonzero(env > thr)
start = max(0, on[0] - int(SR * 0.005)); end = min(len(a), on[-1] + int(SR * 0.03))
a = a[start:end].copy()
fade = int(SR * 0.004); a[:fade] *= np.linspace(0, 1, fade)[:, None]
fo = int(SR * 0.03); a[-fo:] *= np.linspace(1, 0, fo)[:, None]
a /= np.abs(a).max()                                     # stored at full scale; the speaker sets the level
def loud100(x):
    w = int(SR * 0.1); return max(float(np.sqrt((x[j:j + w] ** 2).mean())) for j in range(0, max(1, len(x) - w), w // 8))
db = lambda v: 20 * np.log10(max(v, 1e-9))
print(f"out: {len(a)/SR:.2f}s stereo, trimmed {start/SR*1000:.0f} ms of lead-in and {(len(env)-end)/SR:.2f}s of tail silence")
for name, x in (("left", a[:, 0]), ("right", a[:, 1]), ("mid (L+R)/2", a.mean(axis=1)), ("side (L-R)/2", (a[:, 0] - a[:, 1]) / 2)):
    print(f"  {name:13s} peak {np.abs(x).max():.3f}  loudest-100ms {db(loud100(x)):6.1f} dBFS  whole rms {db(float(np.sqrt((x**2).mean()))):6.1f} dBFS")
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__)))); import speaker
cur = speaker.cue_wave("two-note", 0.10)
lc = loud100(cur); lf = max(loud100(a[:, 0]), loud100(a[:, 1]))
print(f"current two-note cue at peak 0.10: loudest-100ms {db(lc):.1f} dBFS, length {len(cur)/SR*1000:.0f} ms")
print(f"file at peak 1.0: loudest-100ms per channel {db(lf):.1f} dBFS -> peak that matches the current cue's loudest 100 ms: {lc/lf:.3f}")
pcm = (np.clip(a, -1, 1) * 32767).astype("<i2")
with wave.open(dst, "wb") as w:
    w.setnchannels(2); w.setsampwidth(2); w.setframerate(SR); w.writeframes(pcm.tobytes())
print("wrote", dst, len(pcm) * 4, "bytes")
sys.stdout.flush()
