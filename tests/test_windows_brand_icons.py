"""The Windows brand and OS badges draw the real bundled Mac artwork."""
from io import BytesIO

import pytest
from PIL import Image

from desktop.windows import brand_icons

BRANDS = ("claude", "codex", "openai", "antigravity", "gemini", "deepseek", "ollama")
OSES = ("mac", "windows", "linux", "iphone")


def _image(data):
    assert data is not None and data.startswith(b"\x89PNG\r\n\x1a\n")
    return Image.open(BytesIO(data)).convert("RGBA")


def test_every_bundled_asset_is_present_and_128px():
    for kind in brand_icons.FULL_COLOR | brand_icons.MONOCHROME:
        with Image.open(brand_icons.ASSET_DIR / f"{kind}.png") as art:
            assert art.size == (128, 128)


@pytest.mark.parametrize("kind", BRANDS)
@pytest.mark.parametrize("px", (13, 16, 26))
def test_brands_render_real_non_empty_pngs(kind, px):
    brand_icons._asset_png.cache_clear()
    img = _image(brand_icons._render_brand_png(kind, px, "#F3F4F6"))
    assert img.size == (px, px)
    assert img.getchannel("A").getextrema()[1] > 0
    assert brand_icons._asset_png(kind, px, "#F3F4F6") is not None


@pytest.mark.parametrize("kind", OSES)
def test_oses_render_non_empty_pngs(kind):
    img = _image(brand_icons._render_os_png(kind, 14, "#8A94A2"))
    assert img.size == (14, 14)
    assert img.getchannel("A").getextrema()[1] > 0
    real = brand_icons._asset_png(kind, 14, "#8A94A2")
    assert (real is None) == (kind == "iphone")


@pytest.mark.parametrize("kind", ("codex", "openai", "ollama", "mac", "windows", "linux"))
@pytest.mark.parametrize("ink", ("#251F2A", "#F7F2F9", "#C8BFCE"))
def test_monochrome_marks_take_exactly_the_requested_ink(kind, ink):
    img = _image(brand_icons._asset_png(kind, 32, ink))
    want = brand_icons._hex_rgb(ink)
    colours = {px[:3] for px in img.getdata() if px[3] > 0}
    assert colours == {want}


def test_full_colour_marks_keep_their_own_colours():
    img = _image(brand_icons._asset_png("claude", 32, "#FFFFFF"))
    r, g, b, _ = max((px for px in img.getdata() if px[3] == 255), key=lambda px: px[0] - px[2])
    assert r > b + 60  # terracotta, not tinted to the white ink


def test_missing_asset_falls_back_to_drawn_shape(monkeypatch, tmp_path):
    monkeypatch.setattr(brand_icons, "ASSET_DIR", tmp_path)
    brand_icons._asset_png.cache_clear()
    brand_icons._render_brand_png.cache_clear()
    try:
        assert brand_icons._asset_png("claude", 16, "#FFFFFF") is None
        assert _image(brand_icons._render_brand_png("claude", 16, "#FFFFFF")).size == (16, 16)
    finally:
        brand_icons._asset_png.cache_clear()
        brand_icons._render_brand_png.cache_clear()


def test_resolvers_follow_mac_match_words():
    assert brand_icons.resolve_brand("", "claude-sonnet-5") == "claude"
    assert brand_icons.resolve_brand("", "gemini-3-neon") == "antigravity"
    assert brand_icons.resolve_brand("codex", "") == "codex"
    assert brand_icons.resolve_brand("", "gpt-6") == "openai"
    assert brand_icons.resolve_brand("ollama", "") == "ollama"
    assert brand_icons.resolve_os("", "", "osx") == "mac"
    assert brand_icons.resolve_os("", "ubuntu-box", "") == "linux"
    assert brand_icons.resolve_os("", "Desk PC", "") == "windows"


@pytest.mark.parametrize("name,expected", [
    ("Mac mini", "mac"), ("MacBook-Air", "mac"), ("iMac", "mac"), ("mac-mini", "mac"),
    ("DESKTOP-4F2", "windows"), ("LAPTOP-AB12", "windows"), ("Windows laptop", "windows"),
    ("ubuntu-22", "linux"), ("Arch box", "linux"), ("iPhone 15", "iphone"),
    # Whole words only: no OS hides inside another word.
    ("search", ""), ("machine", ""), ("winston", ""), ("pci", ""), ("zeneca", ""), ("wolf", ""),
])
def test_resolve_os_matches_whole_words_only(name, expected):
    assert brand_icons.resolve_os("", name, "") == expected


def test_os_device_name_falls_back_past_an_unrecognised_hostname():
    from types import SimpleNamespace

    from desktop.windows.panel import os_device_name

    devices = (SimpleNamespace(id="m1", name="Mac mini", form=""),)
    model = {"heading_device": "zeneca-host", "speaker_id": "m1", "devices": devices}
    assert os_device_name(model, "Mac mini") == "Mac mini"
    model = {"heading_device": "", "speaker_id": "m1",
             "devices": (SimpleNamespace(id="m1", name="Studio", form="macOS"),)}
    assert os_device_name(model, "Studio") == "macOS"
    assert os_device_name({"heading_device": "DESKTOP-1", "speaker_id": "", "devices": ()}, "") == "DESKTOP-1"
