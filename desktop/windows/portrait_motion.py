"""Sample the registered Bella wind and expression atlases in a Windows tray.

PortraitFrames(asset_dir).frame(index, pose="open", size=68, glow=0.0) returns a
cached straight-alpha PIL image. Treat returned images as read-only. Pass None
for the neutral still. The caller owns animation timing, blink and playback
state; this module does no I/O beyond its own local assets and has no timers.
"""
import json
from functools import lru_cache
from pathlib import Path

from PIL import Image

from .design import HAIR_TINTS, eye_swatch, hair_swatch


def _light_hair(rgb):
    import numpy as np

    red, green, blue = rgb.transpose(2, 0, 1)
    lavender = np.minimum(red - green, blue - green)
    return np.clip((lavender - 7) / 15, 0, 1) * np.clip((green - 82) / 95, 0, 1)


def recolour_hair(image, tint):
    import numpy as np

    rgba = np.array(image)
    amount = _light_hair(rgba[:, :, :3].astype(np.int16))
    source = bytes.fromhex(HAIR_TINTS["Lilac"][1:])
    target = bytes.fromhex(hair_swatch(tint)[1:])
    delta = np.asarray([new - old for old, new in zip(source, target)])
    rgba[:, :, :3] = np.clip(np.rint(rgba[:, :, :3] + amount[:, :, None] * delta), 0, 255)
    return Image.fromarray(rgba)


def boost_hair_speaking(image, colour, strength):
    """Amplify hair colour vibrancy proportionally to speech energy when enabled."""
    import numpy as np

    if strength <= 0:
        return image
    rgba = np.array(image)
    rgb = rgba[:, :, :3].astype(float)
    hair_mask = _light_hair(rgba[:, :, :3].astype(np.int16))[:, :, None]
    swatch = eye_swatch(colour) if colour != "Lilac" else "#C9A0FF"
    target = np.asarray(tuple(bytes.fromhex(swatch[1:])), dtype=float)
    mix = min(0.55, 0.18 + 0.37 * min(1.0, max(0.0, strength)))
    rgb = rgb + hair_mask * mix * (target - rgb)
    rgba[:, :, :3] = np.clip(np.rint(rgb), 0, 255)
    return Image.fromarray(rgba)


def colour_face(image, glow, greyscale):
    """Retain the drawing's tonal modelling and alpha while replacing yellow pigment."""
    import numpy as np

    rgba = np.array(image)
    rgb = rgba[:, :, :3].astype(float)
    red, green, blue = rgb.transpose(2, 0, 1)
    yellow = np.minimum(red, green) - blue
    coverage = np.clip((yellow - 8) / 8, 0, 1)[:, :, None]
    art = rgb
    if greyscale:
        # Give the light hair a distinct silver value even next to a pale theme.
        silver = np.asarray(image.convert("L")) - 38 * _light_hair(rgb)
        art = silver[:, :, None]
    pigment = rgb
    if glow != "Lime":
        target = np.array(tuple(bytes.fromhex(eye_swatch(glow)[1:]))) / 255
        # Preserve each iris's black point and highlight intensity. A neutral
        # preset removes all the source chroma, including its green shoulder.
        low = rgb.min(axis=2, keepdims=True)
        pigment = low + (rgb.max(axis=2, keepdims=True) - low) * target
    rgb = art + coverage * (pigment - art)
    rgba[:, :, :3] = np.clip(np.rint(rgb), 0, 255)
    return Image.fromarray(rgba)


class PortraitFrames:
    def __init__(self, asset_dir, tint="Lilac", glow="Lime", greyscale=False):
        self.tint, self.glow, self.greyscale = tint, glow, greyscale
        self.directory = Path(asset_dir)
        self.manifest = json.loads((self.directory / "portrait-motion.json").read_text(encoding="utf-8"))
        self.frame_count = self.manifest["frameCount"]
        self.fps = self.manifest["fps"]
        self.poses = tuple(self.manifest["eyePoses"])
        self._full = self.manifest["frameSize"][0]
        self._small = self.manifest["nativeFrameSize"][0]
        self._has_full = (self.directory / self.manifest["hairAtlas"]).is_file()
        self._has_small = (self.directory / self.manifest["hairAtlasNative"]).is_file()
        self._image = lru_cache(maxsize=5)(self._open)
        self._overlay = lru_cache(maxsize=64)(self._make_overlay)
        self._cached_frame = lru_cache(maxsize=96)(self._render)

    def frame(self, index, pose="open", size=68, glow=0.0):
        """Sample a cycle phase and eye pose, with 0..1 playback illumination."""
        if pose not in self.manifest["eyePoses"]:
            raise ValueError(f"Unknown Bella eye pose {pose!r}")
        if not isinstance(size, int) or size < 1:
            raise ValueError("size must be a positive integer")
        level = round(min(1.0, max(0.0, glow)) * 12)
        if pose == "closed":
            level = 0
        return self._cached_frame(None if index is None else index % self.frame_count, pose, size, level)

    def _open(self, key):
        with Image.open(self.directory / self.manifest[key]) as image:
            return image.convert("RGBA")

    @staticmethod
    def _cell(atlas, index, columns, width, height):
        x = (index % columns) * width
        y = (index // columns) * height
        return atlas.crop((x, y, x + width, y + height))

    def _make_overlay(self, pose, level, tile_size):
        if pose == "open" and not level:
            return None
        x, y, width, height = self.manifest["eyeRect"]
        index = self.manifest["eyePoses"][pose]
        cols = self.manifest["eyeCols"]
        patch = self._cell(self._image("eyeAtlas"), index, cols, width, height)
        if level:
            light = self._cell(self._image("eyeGlowAtlas"), index, cols, width, height)
            if level < 12:
                light.putalpha(light.getchannel("A").point(lambda v: round(v * level / 12)))
            patch.alpha_composite(light)
        if tile_size == self._full:
            return patch, (x, y)
        # Resize on the whole registered canvas before cropping: odd DPIs and
        # noninteger offsets must not make the eyes drift relative to the face.
        registered = Image.new("RGBA", (self._full, self._full))
        registered.paste(patch, (x, y))
        registered = registered.resize((tile_size, tile_size), Image.Resampling.LANCZOS)
        box = registered.getbbox()
        return (registered.crop(box), box[:2]) if box else None

    def _render(self, index, pose, size, level):
        if index is None:
            base = self._image("neutral").copy()
            tile_size = self._full
        else:
            use_small = self._has_small and (size <= self._small or not self._has_full)
            tile_size = self._small if use_small else self._full
            atlas = self._image("hairAtlasNative" if use_small else "hairAtlas")
            base = self._cell(atlas, index, self.manifest["cols"], tile_size, tile_size)
        overlay = self._overlay(pose, level, tile_size)
        if overlay:
            patch, position = overlay
            base.alpha_composite(patch, position)
        if base.size != (size, size):
            base = base.resize((size, size), Image.Resampling.LANCZOS)
        # Apply the pigment when loading an output frame into the cache. This
        # keeps the resampler from spreading the tint into adjacent dark ink.
        if self.tint != "Lilac" and not self.greyscale:
            base = recolour_hair(base, self.tint)
        if self.greyscale or self.glow != "Lime":
            return colour_face(base, self.glow, self.greyscale)
        return base
