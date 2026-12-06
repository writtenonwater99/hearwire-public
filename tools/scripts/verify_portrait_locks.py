"""Check drawn hair and stationary facial features at the tray's real 68 px size.

From the checkout:
    python scripts/verify_portrait_locks.py desktop/windows/portrait_assets --check

The comparison reads the previous compact atlas from Git, never the checkout's
current copies. Measurements use the rendered pixels only.
"""
import argparse
import json
from pathlib import Path
import subprocess
import tempfile
import sys

import numpy as np
from PIL import Image

sys.path[:0] = [str(Path(__file__).resolve().parents[2]), str(Path(__file__).resolve().parents[2] / "core")]
from desktop.windows.portrait_motion import PortraitFrames


def edge_positions(alpha, y):
    """Measure the half-opacity silhouette on a row between pixel centers."""
    lo = int(y)
    row = (lo + 1 - y) * alpha[lo] + (y - lo) * alpha[lo+1]
    solid = np.flatnonzero(row >= 127.5)
    left, right = solid[0], solid[-1] + 1
    return [i - 1 + (127.5 - row[i-1])/(row[i] - row[i-1]) for i in (left, right)]


def measure(assets):
    reader = PortraitFrames(assets)
    frames = np.stack([np.asarray(reader.frame(i, size=68)) for i in range(reader.frame_count)])
    alpha = frames[:,:,:,3] / 255
    rgb = frames[:,:,:,:3] * alpha[:,:,:,None] + 42 * (1 - alpha[:,:,:,None])
    # Upper and lower sections can cross, changing which lock is outermost.
    # Track their actual silhouettes instead of matching disappearing ink details.
    contour = np.array([[edge_positions(frame[:,:,3], y) for y in (46.25, 52.75, 58.25)]
                        for frame in frames])
    lower = contour[:,2,:]
    maxima = np.argmax(lower, axis=0)
    lag = abs(int(maxima[0]) - int(maxima[1]))
    ink_steps = np.abs(rgb - np.roll(rgb,1,axis=0)).mean(axis=(1,2,3))
    # Include a patch from inside each open iris to detect accidental baked blinks.
    fixed = [(25,5,36,13),(21,44,26,47),(41,41,44,44),(29,49,38,55),(31,63,36,65)]
    drift = max(float(np.ptp(rgb[:,y:b,x:r],axis=0).max()) for x,y,r,b in fixed)
    return {
        "frameCount": reader.frame_count, "durationMs": round(1000*reader.frame_count/reader.fps),
        "distinctImages": len({frame.tobytes() for frame in frames}),
        "lowerLockTravelPx": np.ptp(lower,axis=0).round(2).tolist(),
        "differentTravelWithinEachSidePx": np.ptp(contour[:,1,:]-lower,axis=0).round(2).tolist(),
        "lowerTipPeakLagFrames": min(lag, reader.frame_count-lag),
        "meanPixelChangeAtSeam": round(float(ink_steps[0]),2),
        "meanPixelChangeAtOrdinaryStep": round(float(np.median(ink_steps[1:])),2),
        "maximumVisibleChangeOnRegisteredFace": round(drift,2),
    }


def previous(repo, ref, dest):
    base = "desktop/windows/portrait_assets/"
    for name in ("portrait-motion.json","portrait-neutral.png","hair-wind-native.png","eyes.png","eyes-lit.png"):
        (dest/name).write_bytes(subprocess.check_output(["git","-C",str(repo),"show",ref+":"+base+name]))
    return measure(dest)


def check_readability(result):
    if result["frameCount"] != 72 or result["durationMs"] != 4320:
        raise ValueError("Expected the 72 cel, 60 ms exposure sheet")
    if result["distinctImages"] != result["frameCount"]:
        raise ValueError("A hair exposure is duplicated")
    if min(result["lowerLockTravelPx"]) < 1.5:
        raise ValueError("One side of the bob does not move visibly at tray size")
    if min(result["differentTravelWithinEachSidePx"]) < 1 or result["lowerTipPeakLagFrames"] < 5:
        raise ValueError("Expected separate lock movement and follow-through")
    if result["maximumVisibleChangeOnRegisteredFace"] > 1:
        raise ValueError("The crown, eyes, cheek or chin moved with the hair")
    if result["meanPixelChangeAtSeam"] > 1.7 * result["meanPixelChangeAtOrdinaryStep"]:
        raise ValueError("The cycle has a visible first-to-last jump")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("assets", type=Path)
    parser.add_argument("--baseline-repo", type=Path)
    parser.add_argument("--ref", default="6004549")
    parser.add_argument("--check", action="store_true", help="fail when the candidate loses readable lock motion")
    args = parser.parse_args()
    result = {}
    if args.baseline_repo:
        with tempfile.TemporaryDirectory() as folder:
            result["prior"] = previous(args.baseline_repo,args.ref,Path(folder))
    result["candidate"] = measure(args.assets)
    print(json.dumps(result, indent=2))
    if args.check:
        check_readability(result["candidate"])
