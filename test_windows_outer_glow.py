"""The desktop light traces a single contour and leaves the panel's controls untouched."""

import ctypes as c
from ctypes import wintypes as w
import sys

import pytest


@pytest.mark.parametrize("dpi", [96, 120, 144, 192])
@pytest.mark.parametrize("radius_dip", [0, 4, 8])
def test_signed_contour_wraps_all_four_corners(dpi, radius_dip):
    import math
    import numpy as np
    from desktop.windows.outer_glow import LIGHT_BLEED_DIP, _INSIDE_DIP, _colors, _pixel_map

    scale = dpi / 96
    width, height = round(408 * scale), round(456 * scale)
    pad = round(LIGHT_BLEED_DIP * scale)
    radius, inside = radius_dip * scale, _INSIDE_DIP * scale
    pixels, phase, depth = _pixel_map(np, width, height, pad, radius, inside)
    alpha = np.zeros((height + pad*2, width + pad*2), dtype=np.uint8)
    alpha.flat[pixels] = _colors(np, "dark")[depth, 63] >> 24
    # A point one DIP outside the frame should be bright at the mid-angle of
    # every corner just as it is along the middle of every straight edge.
    diagonal = round(radius - (radius + scale) / math.sqrt(2) - .5)
    reference = alpha[pad - round(scale), pad + width // 2]
    for image in (alpha, alpha[::-1], alpha[:, ::-1], alpha[::-1, ::-1]):
        assert abs(int(image[pad + diagonal, pad + diagonal]) - int(reference)) <= 8
    # Arc phase is higher-resolution than the original 256 audio bins.
    assert phase.max() > 4080 and set(phase % 16) == set(range(16))
    edge = math.ceil(max(inside, radius))
    assert not alpha[pad+edge:pad+height-edge, pad+edge:pad+width-edge].any()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows layered window")
def test_halo_is_external_owned_click_through_and_releases_gdi():
    from desktop.windows.outer_glow import OuterGlow, _API
    import numpy as np

    api = _API()
    user = c.WinDLL("user32", use_last_error=True)
    graphics = user.GetGuiResources
    graphics.argtypes = (w.HANDLE, w.DWORD)
    graphics.restype = w.DWORD
    style = user.GetWindowLongW
    style.argtypes = (w.HWND, c.c_int)
    style.restype = w.LONG
    # Exercise real HWNDs without putting another window in the user's workspace.
    owner = api.create(0x08000080, "STATIC", "Hearwire halo fixture", 0x80000000,
                       15000, 15000, 280, 220, None, None, None, None)
    assert owner
    glow = OuterGlow()
    try:
        api.show(owner, 8)
        before = graphics(-1, 0)
        for width in (280, 320, 340):
            assert api.setpos(owner, None, 15000 + width, 15000, width, 220, 0x0014)
            assert glow.paint(owner, [54] * 256, "light")
            assert api.neighbor(glow.hwnd, 4) == owner  # GW_OWNER
            assert style(glow.hwnd, -20) & 0x080800A0 == 0x080800A0
            surface = glow.surface
            pad = surface.key[2]
            bitmap = surface.bitmap_pixels.reshape(surface.size.cy, surface.size.cx)
            assert not np.any(bitmap[pad+8:-pad-8, pad+8:-pad-8])
            assert bitmap[pad, pad + width//2] >> 24 > 150  # The native border is part of the same rim.
            core, shoulder, fade = [int(bitmap[round(pad * factor), pad + width//2])
                                    for factor in (.94, .56, .08)]
            assert core >> 24 > shoulder >> 24 > fade >> 24
            assert shoulder >> 24 > 50  # Still visible about 10 DIPs into the desktop.
            for color in (core, shoulder, fade):
                assert all((color >> shift) & 255 <= color >> 24 for shift in (0, 8, 16))
            rect, bounds = w.RECT(), w.RECT()
            assert api.rect(owner, c.byref(rect)) and api.rect(glow.hwnd, c.byref(bounds))
            assert (bounds.left, bounds.right) == (rect.left-pad, rect.right+pad)
        assert api.setpos(owner, None, 15800, 15300, 0, 0, 0x0015)
        assert glow.sync_position() and glow.position == (15800-pad, 15300-pad)
        api.show(owner, 0)
        assert not glow.sync_position() and not api.visible(glow.hwnd)
        glow.close()
        glow.close()
        assert graphics(-1, 0) <= before
    finally:
        glow.close()
        api.destroy(owner)
