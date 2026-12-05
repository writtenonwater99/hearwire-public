"""The tray character at native icon sizes, with light confined to its two eyes."""
from functools import lru_cache
from io import BytesIO
from pathlib import Path

PORTRAIT = Path(__file__).with_name("portrait.png")
EYE_STEPS = 12


@lru_cache(maxsize=1)
def _poses():
    from PIL import Image, ImageChops, ImageFilter

    with Image.open(PORTRAIT) as file:
        master = file.convert("RGBA")
    red, green, blue, alpha = master.split()
    # Only the irises in the supplied artwork carry saturated yellow. Derive
    # their antialiased mask before reducing to tiny notification-area sizes.
    yellow = ImageChops.subtract(ImageChops.darker(red, green), blue)
    eyes = yellow.point(lambda channel: min(255, max(0, (channel - 15) * 1.65)))
    idle = Image.composite(Image.new("RGBA", master.size, "#9AA444"), master, eyes)
    halo = eyes.filter(ImageFilter.GaussianBlur(4)).point(lambda value: value * .72)
    neon = Image.new("RGBA", master.size, "#ECFF46")
    bright = Image.composite(neon, master, ImageChops.lighter(eyes, halo))
    for pose in (idle, bright):
        pose.putalpha(alpha)
    return idle, bright


@lru_cache(maxsize=20)
def _sized_poses(size):
    from PIL import Image

    return tuple(pose.resize((size, size), Image.Resampling.LANCZOS) for pose in _poses())


def portrait_image(size, step=EYE_STEPS):
    from PIL import Image

    idle, bright = _sized_poses(size)
    return Image.blend(idle, bright, step / EYE_STEPS)


@lru_cache(maxsize=96)
def portrait_png(size, step):
    buffer = BytesIO()
    portrait_image(size, step).save(buffer, format="PNG")
    return buffer.getvalue()
