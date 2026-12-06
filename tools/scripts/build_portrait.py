"""Build the registered RGBA wind and eye atlases from the original Bella drawing.

Build-time only: Pillow, NumPy, SciPy and Microsoft Edge. The tray only needs Pillow.
    python scripts/build_portrait.py desktop/windows/portrait.png desktop/windows/portrait_assets
Coordinates in the rig are pixels in the unpadded 256 × 256 artist's drawing.
"""
import argparse
import base64
import hashlib
import json
import math
import os
import re
import subprocess
import tempfile
from io import BytesIO
from pathlib import Path

import numpy as np
from PIL import Image, ImageChops, ImageFilter
from scipy.ndimage import map_coordinates
from scipy.interpolate import PchipInterpolator

SOURCE_SHA = "19f4113c13f406ff2f6b6bec544a528d2616acf8bff6b3240febcec14025a778"
PAD = 8
SIDE = 256 + 2 * PAD
COUNT = 72
FRAME_MS = 60
COLS = 8
EYE_RECT = (54, 142, 150, 62)
EYE_COLS = 4
POSES = {
    "open": (0., 0., 0.),
    "attentive": (.045, .95, -.35),
    "waiting": (.16, -2.5, .65),
    "settled": (.32, -.6, .5),
    "half": (.58, -.3, .45),
    "closed": (1., 0., 0.),
}

# Upper lash edge, lower lash edge, and upper lash thickness. Each eye has its
# own registration; the artist drew the head on a slight diagonal.
LEFT = [
    (51,170,171,.7), (55,171,173.3,1.6), (60,170.6,177,4),
    (63,168.5,180.3,5.2), (68,163.5,185,5.3), (72,161.7,187,6.1),
    (76,161,188.9,5.7), (80,160.9,190.2,4.8), (84,161,190.9,4.0),
    (89,162,190.4,3.5), (94,163.4,189.4,3.5), (98,165.3,187.7,3.2),
    (102,167.7,183,2.75), (105,171.4,177,1.7), (108,175.8,176.5,.7),
]
RIGHT = [
    (139.5,168.2,170,.7), (142,159.1,168.8,2.7), (146,152.5,171.2,3.8),
    (150,147.9,174.6,4.5), (154,144.8,176.8,4.4), (160,141.9,176.2,4.8),
    (165,140.4,175.1,4.7), (170,139.9,172.7,5.6), (175,139.1,168,6.7),
    (179,139.6,163.5,7), (182.6,139.7,159.2,7.4), (186,139.8,153.4,5.8),
    (190,138.3,144.3,3.5), (195,133.6,135.8,1),
]


def clamp(t):
    return np.clip(t, 0., 1.)


def ease(start, end, value):
    t = clamp((value - start) / (end - start))
    return t * t * (3. - 2. * t)


def profile(coordinate, pairs):
    knots, values = zip(*pairs)
    return np.interp(coordinate, knots, values)


def eye_bounds(x, shape):
    knots, tops, bottoms, thickness = zip(*shape)
    return (np.interp(x, knots, tops), np.interp(x, knots, bottoms),
            np.interp(x, knots, thickness))


def closure_arc(x, shape):
    knots = ([(51,170.5),(60,175.4),(71,181.9),(83,184.1),(91,184.0),
              (100,181.6),(108,176.2)] if shape is LEFT else
             [(139.5,169),(146,167.7),(154,167.1),(164,164.2),(174,158.3),
              (184,148.2),(195,134.5)])
    xs,ys=zip(*knots)
    return PchipInterpolator(xs,ys)(np.clip(x,xs[0],xs[-1]))


def tint(pil):
    red, green, blue, alpha = pil.split()
    strength = ImageChops.subtract(ImageChops.darker(red,green),blue)
    iris = strength.point(lambda v: min(255,max(0,(v-15)*1.65)))
    idle = Image.composite(Image.new("RGBA",pil.size,"#9AA444"),pil,iris)
    idle.putalpha(alpha)
    halo = iris.filter(ImageFilter.GaussianBlur(2.15)).point(lambda v: round(v*.46))
    light = Image.new("RGBA",pil.size,"#ECFF46")
    light.putalpha(ImageChops.lighter(iris,halo))
    return idle,light


def eye_tile(source, pose):
    """Move each iris inside its aperture, and slide the original lashes over it."""
    closure, gaze, gaze_y = POSES[pose]
    bx, by, width, height = EYE_RECT
    # Build the small moving patches at 3x sampling, then downsample the matte
    # and paint together. Lashes collapse to a tapered hand-registered arc.
    ss = 3
    y,x = np.indices((height*ss,width*ss),dtype=float)
    x = bx-PAD + (x+.5)/ss-.5
    y = by-PAD + (y+.5)/ss-.5
    arr = np.asarray(source.convert("RGB"),dtype=float)
    def sample(sx,sy):
        return np.stack([map_coordinates(arr[:,:,k],[sy,sx],order=1,
                                          mode="nearest",prefilter=False)
                         for k in range(3)],axis=-1)
    original = sample(x,y)
    rgb = original.copy()
    footprint = np.zeros_like(x)
    for shape in (LEFT,RIGHT):
        upper,lower,thickness = eye_bounds(x,shape)
        inner = ease(shape[0][0]-1,shape[0][0]+.8,x)*(1-ease(shape[-1][0]-.7,shape[-1][0]+.65,x))
        top_pad = (.85 if shape is LEFT else
                   profile(x,[(139,3.7),(143,2.4),(148,.85),(195,.85)]))
        bottom_pad = (5 if shape is LEFT else
                      profile(x,[(139,4.8),(159,6.5),(168,7.4),(173,9.8),
                                 (181,11.1),(184,10.5),(187,6.6),(191,3.5),(195,1.7)]))
        region = inner*ease(upper-top_pad-1,upper-top_pad,y)*(1-ease(lower+bottom_pad,lower+bottom_pad+1,y))
        footprint = np.maximum(footprint,region)
        # Warm skin is sampled a short distance below both eyes, avoiding the
        # neighboring black temple locks at their outer corners.
        skin_x = np.clip(x,86,103) if shape is LEFT else np.clip(x,144,166)
        skin_y = np.full_like(x,201 if shape is LEFT else 183)
        skin = sample(skin_x,skin_y)
        center = closure_arc(x,shape)
        # A sliver of the upper lash remains at full closure. Keep the lower
        # lash still early on, then lift it to meet the upper arc.
        top = upper+(center-upper)*closure
        lift = float(ease(.38,1.,closure))
        low = lower+(center-lower)*lift
        gaze_mask = (ease(upper+thickness*.65,upper+thickness+2,y)
                     *(1-ease(lower-3,lower+1,y))
                     *ease(shape[0][0]+1,shape[0][0]+8,x)
                     *(1-ease(shape[-1][0]-7,shape[-1][0]-1,x)))
        painted = sample(x-gaze*gaze_mask, y-gaze_y*gaze_mask)
        # Start with cleared skin outside the visible aperture. The inner
        # artwork stays full height, so a lowering eyelid actually occludes it.
        up_thick = np.maximum(.45,thickness*(1.-.47*closure))
        visible = ease(top+up_thick-1,top+up_thick+.1,y)*(1-ease(low-.35,low+.65,y))
        painted = skin+(painted-skin)*visible[...,None]
        # Source contour, with antialiased darkness, carried on the moving lids.
        original_lash = sample(x,upper + (y-top)*thickness/np.maximum(up_thick,.4))
        ink = clamp(1.-original_lash[:,:,0]/np.maximum(145., skin[:,:,0]))
        band = ease(top-1.25,top-.30,y)*(1-ease(top+up_thick-.15,top+up_thick+1,y))
        core = ease(top-.1,top+.75,y)*(1-ease(top+up_thick-.9,top+up_thick+.2,y))
        ink_up = np.maximum(ink*band,core)
        painted *= (1-ink_up[...,None])
        # Preserve lower lashes and their tiny spikes using their original raster.
        under = sample(x,y+(lower-low))
        ink_low = clamp(1.-under[:,:,0]/np.maximum(145.,skin[:,:,0]))
        band_low = ease(low-1.6,low-.50,y)*(1-ease(low+bottom_pad-1,low+bottom_pad,y))
        painted *= (1-(1-lift)*ink_low*band_low)[...,None]
        if closure >= 1:
            # Smooth final contact stroke, tapered like the original lashes.
            u = clamp((x-shape[0][0])/(shape[-1][0]-shape[0][0]))
            lid_width = .24 + 1.31*np.sin(np.pi*u)**.72
            ink = (1-ease(lid_width-.37,lid_width+.50,np.abs(y-(center+.25))))*inner
            painted = skin*(1-ink[...,None])
        rgb = rgb+(painted-rgb)*region[...,None]
    tile = Image.fromarray(np.uint8(np.clip(np.rint(rgb),0,255))).resize((width,height),Image.Resampling.LANCZOS).convert("RGBA")
    mask = Image.fromarray(np.uint8(np.rint(footprint*255))).resize((width,height),Image.Resampling.LANCZOS)
    if pose=="open":
        tile = source.crop((bx-PAD,by-PAD,bx-PAD+width,by-PAD+height))
    # Tint the intact picture, then apply the change-area matte. Glow has its
    # own alpha channel and can be faded independently during real playback.
    idle,light = tint(tile)
    original_alpha = np.asarray(source.getchannel("A").crop((bx-PAD,by-PAD,bx-PAD+width,by-PAD+height)))
    # Only patch eye pixels in the dynamic poses. The hair atlas already holds
    # the neutral tinted eyes, so the open overlay is intentionally empty.
    idle.putalpha(mask if pose!="open" else Image.new("L",tile.size))
    idle.paste((0,0,0,0),(0,0,*idle.size),idle.getchannel("A").point(lambda a: 255 if a==0 else 0))
    if pose=="closed":
        light.putalpha(Image.new("L",tile.size))
    else:
        clip = Image.fromarray(np.where(original_alpha > 100,255,0).astype(np.uint8))
        light.putalpha(ImageChops.multiply(light.getchannel("A"),clip))
    return idle,light


def draw_hair_cels(neutral):
    """Photograph the three ink layers on the same open-eyed plate at every exposure."""
    source_dir = Path(__file__).with_name("portrait_cels")
    layers = []
    for name in ("left", "right", "fringe"):
        source = (source_dir / f"{name}.js").read_text(encoding="utf-8")
        layers.append("(() => {" + source.replace("export function", "function")
                      + f"\nreturn draw{name.capitalize()};" + "})()")
    source_png = BytesIO()
    neutral.save(source_png, format="PNG")
    encoded = base64.b64encode(source_png.getvalue()).decode("ascii")
    with tempfile.TemporaryDirectory(prefix="hearwire-cel-build-") as folder:
        base = Path(folder)
        camera = base / "camera.html"
        camera.write_text(f"""<!doctype html><meta charset="utf-8">
<img id="plate" src="data:image/png;base64,{encoded}"><pre id="frames"></pre>
<script>
const layers = [{','.join(layers)}];
window.onload = () => {{
  const film = document.createElement("canvas");
  film.width = film.height = {SIDE * 2};
  const ink = film.getContext("2d");
  ink.imageSmoothingQuality = "high";
  const shots = [];
  for (let i = 0; i < {COUNT}; i++) {{
    ink.resetTransform();
    ink.clearRect(0, 0, film.width, film.height);
    ink.drawImage(document.getElementById("plate"), 0, 0, film.width, film.height);
    ink.setTransform(2, 0, 0, 2, {PAD * 2}, {PAD * 2});
    for (const draw of layers) {{
      ink.save();
      draw(ink, i / {COUNT});
      ink.restore();
    }}
    shots.push(film.toDataURL("image/png").split(",")[1]);
  }}
  document.getElementById("frames").textContent = shots.join("\\n");
}};
</script>""", encoding="utf-8")
        browser = os.environ.get("BELLA_TEST_BROWSER") or str(
            Path(os.environ.get("ProgramFiles(x86)", "C:/Program Files (x86)"))
            / "Microsoft/Edge/Application/msedge.exe"
        )
        result = subprocess.run([browser, "--headless=new", "--disable-extensions",
            "--mute-audio", "--disable-background-networking", "--disable-component-update",
            "--no-first-run", "--no-default-browser-check", "--disable-sync",
            f"--user-data-dir={base / 'profile'}", "--dump-dom", camera.as_uri()],
            capture_output=True, check=True, timeout=90)
        output = re.search(rb'<pre id="frames">([A-Za-z0-9+/=\r\n]+)</pre>', result.stdout)
        if output is None or len(output[1].splitlines()) != COUNT:
            raise RuntimeError("The cel camera did not expose all hair drawings.")
        return [Image.open(BytesIO(base64.b64decode(frame))).convert("RGBA")
                for frame in output[1].splitlines()]


def build(source_path,out):
    checksum=hashlib.sha256(source_path.read_bytes()).hexdigest()
    if checksum != SOURCE_SHA:
        raise ValueError("This rig is registered to the specific original 256 px Bella portrait.")
    with Image.open(source_path) as im:
        source=im.convert("RGBA")
    out.mkdir(exist_ok=True,parents=True)
    idle,_ = tint(source)
    neutral = Image.new("RGBA",(SIDE,SIDE))
    neutral.paste(idle,(PAD,PAD))
    frames = draw_hair_cels(neutral)
    frames[0].resize((SIDE, SIDE), Image.Resampling.LANCZOS).save(
        out/"portrait-neutral.png", compress_level=9)
    compact_size = SIDE // 2
    compact = Image.new("RGBA", (COLS*compact_size, math.ceil(COUNT/COLS)*compact_size))
    for i, frame in enumerate(frames):
        thumb = frame.resize((compact_size,compact_size), Image.Resampling.LANCZOS)
        compact.paste(thumb,(i%COLS*compact_size,i//COLS*compact_size))
    compact.save(out/"hair-wind-native.png",compress_level=9)
    _,_,w,h=EYE_RECT
    eye_sheet=Image.new("RGBA",(EYE_COLS*w,math.ceil(len(POSES)/EYE_COLS)*h))
    glow_sheet=Image.new("RGBA",eye_sheet.size)
    for i,pose in enumerate(POSES):
        idle_patch,lit_patch=eye_tile(source,pose)
        pos = (i%EYE_COLS*w,i//EYE_COLS*h)
        eye_sheet.paste(idle_patch,pos)
        glow_sheet.paste(lit_patch,pos)
    eye_sheet.save(out/"eyes.png",compress_level=9)
    glow_sheet.save(out/"eyes-lit.png",compress_level=9)
    manifest = {
        "schemaVersion":1,"frameSize":[SIDE,SIDE],"padding":PAD,
        "fps":1000/FRAME_MS,"frameCount":COUNT,"cols":COLS,"rows":COUNT//COLS,
        "hairAtlas":"hair-cels.png","neutral":"portrait-neutral.png",
        "hairAtlasNative":"hair-wind-native.png","nativeFrameSize":[compact_size,compact_size],
        "eyeAtlas":"eyes.png","eyeGlowAtlas":"eyes-lit.png","eyeRect":list(EYE_RECT),
        "eyeFrameSize":[w,h],"eyeCols":EYE_COLS,
        "eyePoses":{name:i for i,name in enumerate(POSES)},
        "sourceSha256":checksum,
    }
    (out/"portrait-motion.json").write_text(json.dumps(manifest,indent=2)+"\n",encoding="utf-8")


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source",type=Path)
    parser.add_argument("assets",type=Path)
    args=parser.parse_args()
    build(args.source,args.assets)
