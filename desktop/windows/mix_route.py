"""Play the Sound mix preview where Bella plays: the physical listening output, never the cable.

With bgfx live, the Windows default is CABLE Input and everything played there is filtered and
lowered again on its way to the headphones. The preview has its own filter and level baked in, so
it opens the device the speaker would open (audio_route.resolve_output, the speaker's own policy)
and plays straight to it, at the cable slider's level as Bella hears it (bgfx.follow_slider), scaled
in the samples so no per-app volume is written (core_audio only reads, with ctypes).

It stops early, with a sentence for the listener, when Bella starts speaking (the `speaking` flag),
when the listening route changes (Windows default, bgfx target, the speaker's output setting), or
when the device fails mid-play (unplugged). Nothing is captured or recorded; sounddevice is the
speaker's existing dependency.
"""
import array
from dataclasses import dataclass
from pathlib import Path
import threading
import time

import audio_route
import sound_mix

from . import core_audio

CHECK_S = 0.2           # how often the route and the speaking flag are looked at
BLOCK_S = 0.05          # a stop is heard within about one block


class PreviewStopped(Exception):
    """The preview ended for a reason the listener should read. quiet: not a fault."""

    def __init__(self, message, *, quiet=False):
        super().__init__(message)
        self.quiet = quiet


@dataclass(frozen=True)
class Route:
    index: int
    name: str
    wanted: str = ""        # the output Bella is set to use; "" = the Windows default
    follow: bool = False

    @property
    def honored(self):
        want = self.wanted.casefold()
        name = self.name.casefold()
        return not want or want.startswith("endpoint:") or name == want or (not self.follow and want in name)

    def describe(self):
        if self.honored:
            return f"Plays on {self.name}, where Bella speaks."
        return (f"{self.wanted} isn't available, so this plays on {self.name}, "
                f"where Bella speaks right now.")


def speaking(root):
    return (Path(root) / "speaking").exists()


def default_render_id():
    """The Windows default playback endpoint id (about 1 ms); None if there is none or Windows won't say."""
    endpoint = core_audio.default_render(details=False)
    return endpoint and endpoint.id


apartment = core_audio.apartment     # COM for this worker thread, undone when it ends


def fingerprint(root, default_id=default_render_id):
    """Everything that decides Bella's output. A change means the preview is on the wrong device."""
    config = sound_mix.read_config(root)
    pinned = (config.get("output_device") or "").strip()
    follow = audio_route.follows(config, "output_device")
    live = audio_route.live(root)
    target = audio_route.read_target(root) if live else {}
    pinned_only = pinned and not follow                      # a pinned device ignores the default
    return (pinned, follow, live, target.get("id"), target.get("name"),
            None if pinned_only else default_id())


def resolve(sd, root, config, refresh=None):
    want, follow = audio_route.wanted_output(config, root)
    try:
        index = audio_route.resolve_output(sd, config, refresh, root=root)
    except audio_route.OutputSelectionError as exc:
        raise PreviewStopped(str(exc)) from None
    except RuntimeError:
        raise PreviewStopped("No headphones or speakers are available. Hearwire plays Bella on a real "
                             "output, never the virtual cable.") from None
    return Route(index, sd.query_devices(index)["name"], want, follow)


def _wasapi(sd):
    return next((i for i, h in enumerate(sd.query_hostapis()) if "WASAPI" in h["name"]), None)


def cable_level(root, name, default=core_audio.default_render):
    """Bella's level on `name` while bgfx is live: the cable slider's (bgfx.follow_slider), else 1.

    Bella gets it as her per-app volume. Windows remembers per-app volume for the tray's Python
    after it exits, so the preview never sets it: the factor is applied to the samples instead."""
    if not audio_route.live(root) or audio_route.is_virtual(name):
        return 1.0
    endpoint = default()
    if endpoint is None or "cable input" not in endpoint.name.casefold():
        return 1.0
    return endpoint.gain


def play(samples, rate, root, stop, *, com=apartment, **options):
    """Play mono float samples on Bella's physical output. Returns normally when finished or
    stopped; raises PreviewStopped with a sentence for the listener otherwise.

    Runs on a thread of its own, so the audition worker stays free for the voice catalog's MFPlay
    previews (multithreaded COM)."""
    failure = []

    def run():
        try:
            with com():
                _play(samples, rate, root, stop, **options)
        except BaseException as exc:      # handed to the caller's thread below
            failure.append(exc)

    worker = threading.Thread(target=run, name="Hearwire mix preview", daemon=True)
    worker.start()
    worker.join()
    if failure:
        raise failure[0]


def _play(samples, rate, root, stop, *, sd=None, may_refresh=lambda: False, on_route=None,
          default_id=default_render_id, level=cable_level, clock=time.monotonic):
    if stop.is_set():
        return
    if speaking(root):
        raise PreviewStopped("Bella is speaking. Preview again when she finishes.", quiet=True)
    if sd is None:
        import sounddevice as sd
    before = fingerprint(root, default_id)
    config = sound_mix.read_config(root)

    def refresh():          # PortAudio pins its device list; never while the tray's mic is open
        sd._terminate()
        sd._initialize()

    route = resolve(sd, root, config, refresh if may_refresh() else None)
    if on_route is not None:
        on_route(route)
    extra = {}
    if sd.query_devices(route.index)["hostapi"] == _wasapi(sd):
        extra["extra_settings"] = sd.WasapiSettings(auto_convert=True)   # shared mode, device rate
    try:
        stream = sd.RawOutputStream(samplerate=rate, channels=1, dtype="float32", device=route.index, **extra)
        stream.start()
    except Exception:
        raise PreviewStopped(f"Windows could not open {route.name} for the preview. "
                             "Another app may be using it exclusively.") from None
    finished = False

    def gain():
        try:
            return level(root, route.name)
        except Exception:
            return 1.0                                         # level only; the route is still right

    try:
        factor = gain()
        pcm = array.array("f", samples)
        block = max(1, int(rate * BLOCK_S))
        check = clock()
        for start in range(0, len(pcm), block):
            if stop.is_set():
                return
            if clock() >= check:
                check = clock() + CHECK_S
                if speaking(root):
                    raise PreviewStopped("Stopped so you can hear Bella.", quiet=True)
                if fingerprint(root, default_id) != before:
                    raise PreviewStopped("The listening output changed, so the preview stopped. "
                                         "Preview again to hear it where Bella plays now.")
                factor = gain()                                # the cable slider moves live, as for Bella
            chunk = pcm[start:start + block]
            if factor != 1.0:
                chunk = array.array("f", (x * factor for x in chunk))
            try:
                stream.write(chunk.tobytes())
            except Exception:
                raise PreviewStopped(f"{route.name} stopped playing. Check that it is still connected, "
                                     "then preview again.") from None
        finished = True
    finally:
        try:
            if finished and not stop.is_set():
                stream.stop()                                  # let the last block play out
            else:
                stream.abort()                                 # silence now
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass
