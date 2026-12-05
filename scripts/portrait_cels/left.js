// Bella's dark bob. Each row is a pencil pose of the controls and tip of a
// curve, in the coordinates of the 256px portrait. The roots stay on model.
// The long cheek lock sails first. Its underlayer and finer flyaway catch up.
const ink = '#030204';
const rim = '#d4bddd';
const skin = '#fcf5f4';

function pencil(phase, delay, poses) {
  const time = (((phase - delay) % 1 + 1) % 1) * poses.length;
  const i = Math.floor(time), f = time - i, n = poses.length;
  const a = poses[(i + n - 1) % n], b = poses[i],
        c = poses[(i + 1) % n], d = poses[(i + 2) % n];
  const f2 = f * f, f3 = f2 * f;
  return b.map((v, k) => .5 * ((2*v) + (-a[k]+c[k])*f
       + (2*a[k]-5*v+4*c[k]-d[k])*f2 + (-a[k]+3*v-3*c[k]+d[k])*f3));
}

function paint(ctx, spec, fill, outline = false) {
  const path = new Path2D(spec);
  if (outline) {
    ctx.lineWidth = 1.45;
    ctx.strokeStyle = rim;
    ctx.stroke(path);
  }
  ctx.fillStyle = fill;
  ctx.fill(path);
}

// Outer curl; the elbow can lift before the pointed end turns over.
const outer = [
  [5,189, 14,212, 32,221, 18,208, 16,197, 17,186],
  [5,191, 12,209, 27,216, 15,204, 15,194, 17,186],
  [9,193, 18,213, 38,217, 23,208, 18,198, 18,187],
  [13,199, 29,210, 48,209, 35,206, 22,196, 19,185],
  [11,195, 20,212, 40,217, 27,211, 18,198, 18,185],
  [6,189, 13,212, 32,223, 19,211, 15,198, 17,186],
];
// Back layer inside the bob. Here the broad nape splits into two fine ends.
const nape = [
  [37,216, 57,237, 77,243, 65,235, 60,228, 57,222, 75,241, 91,247, 99,248],
  [34,216, 53,236, 70,241, 60,234, 55,226, 54,221, 69,238, 82,248, 92,250],
  [39,220, 62,237, 82,239, 68,234, 63,228, 59,222, 77,238, 93,244, 103,243],
  [44,223, 66,234, 88,232, 74,231, 67,226, 62,221, 84,235, 96,237, 106,234],
  [42,222, 62,237, 82,240, 69,233, 62,227, 58,221, 76,239, 92,244, 103,243],
  [36,217, 55,237, 75,244, 64,236, 58,228, 55,222, 71,241, 87,249, 96,250],
];
// A thin, delayed outline on the far side. At the top of the gust there is
// daylight between this wisp and the arched, heavier outer curl.
const wisp = [
  [6,195, 12,208, 22,215, 14,207, 9,196, 10,186],
  [6,194, 10,204, 18,211, 12,203, 9,194, 10,185],
  [7,195, 14,208, 26,214, 16,205, 10,195, 11,186],
  [11,198, 22,210, 35,211, 24,207, 14,198, 12,186],
  [9,198, 16,212, 31,216, 19,208, 11,196, 11,187],
  [5,194, 10,208, 21,217, 13,209, 8,197, 10,185],
];
// Cheek brush. Three independently placed Beziers let the tip peel back
// from the cheek or flatten into a long, wind-swept stroke.
const cheek = [
  [51,197, 71,215, 91,212, 81,218, 67,216, 57,207, 62,224, 75,237, 86,244],
  [48,196, 65,214, 84,216, 76,220, 63,215, 54,206, 58,222, 69,237, 80,244],
  [52,198, 72,213, 94,208, 84,217, 70,215, 58,208, 63,223, 78,234, 92,239],
  [57,200, 78,209, 99,200, 90,211, 74,214, 61,208, 70,223, 83,229, 97,231],
  [55,198, 77,212, 96,207, 86,216, 72,215, 58,207, 66,223, 80,234, 93,237],
  [50,196, 69,215, 87,215, 77,220, 64,215, 55,207, 60,224, 71,238, 82,245],
];
// The calligraphic white slash on the rear lock follows its own surface.
const gleam = [
  [16,181, 17,191, 18,196, 16,190, 14,184, 15,174],
  [15,181, 15,189, 16,194, 14,189, 13,181, 15,174],
  [17,182, 19,191, 21,195, 18,191, 16,184, 16,175],
  [19,183, 23,191, 26,194, 22,192, 18,185, 17,175],
  [18,182, 20,192, 22,196, 19,191, 16,184, 16,175],
  [16,182, 16,191, 18,197, 15,190, 14,183, 15,174],
];

const replacement = `M -9 175 L 10.0 175
  C 16.5 173.4 23 173 27.2 174.5 C 34 176.3 40 179.2 44.7 181.2
  C 48.1 189.6 54.1 196.1 62.8 203.2
  C 72 210.3 83.5 213 97.7 208.6 L 101 212 L 98 220
  C 89 219.2 84.7 220.1 80 222.3 L 84.1 228.3
  C 88.8 235.7 99.5 241.8 117 249.9 L 117 266 L -9 266 Z`;

let paper, air;

export function drawLeft(target, phase) {
  const {width,height} = target.canvas;
  if (!paper || paper.width !== width || paper.height !== height) {
    paper = new OffscreenCanvas(width,height);
    air = new OffscreenCanvas(width,height);
  }
  const ctx = paper.getContext('2d');
  ctx.setTransform(1,0,0,1,0,0);
  ctx.clearRect(0,0,width,height);
  ctx.setTransform(target.getTransform());
  const o = pencil(phase, .08, outer), b = pencil(phase, .14, nape);
  const w = pencil(phase, .19, wisp), h = pencil(phase, 0, cheek);
  const gl = pencil(phase, .075, gleam);
  const c = (p, start=0) => ' C ' + p.slice(start,start+6).join(' ');

  ctx.save();
  ctx.lineJoin = 'round';
  // Skin revealed when the cheek brush parts. The jaw remains a fixed line.
  paint(ctx, `M 40 151 C 45 190 56 206 76.2 221
    C 83 228 93 234.4 104 238.6 L 118 172 Z`, skin);

  paint(ctx, 'M 16 140 C 11.5 156 8.3 170 8.5 183'
    + c(w) + c(w,6) + ' C 10.4 173.4 16 158 20 149 Z', ink, true);

  paint(ctx, 'M 18 137 C 17 164 20.8 190.8 31.7 207.7'
    + c(b) + c(b,6) + c(b,12)
    + ' C 82 237 76 219 72 201 C 64 180 43 152 33 134 Z', '#110c14', true);

  paint(ctx, 'M 16.5 140.2 C 11 155 8.4 168 8.6 181.8'
    + c(o) + c(o,6) + ' C 24 203 28 210 37 215'
    + ' C 24 198 26 164 31 137 L 24 131 Z', ink, true);

  paint(ctx, 'M 26 136 C 16.8 156.8 17.8 183.1 29.1 203.4'
    + ' C 36.5 218.6 47.5 228.6 ' + (b[4]-6.5) + ' ' + (b[5]-3.1)
    + ' C ' + (b[6]-5) + ' ' + (b[7]-3.1) + ' 48 218 44.5 205'
    + ' C 53 222 67 232 ' + (b[16]-4) + ' ' + (b[17]-.25)
    + ' C 70.6 231.7 66 208.5 58 189 C 47.1 171.3 42 148.4 41.4 136 Z', '#030204');

  paint(ctx, 'M 40.5 142.7 C 41 158.9 44.1 179.6 47.1 188.1'
    + c(h) + c(h,6) + c(h,12)
    + ' C 68 237 54.2 224.3 46.0 209.1'
    + ' C 46.1 216.6 48.6 222.3 51.4 225.4'
    + ' C 32.7 214.8 24.5 192.1 26.9 162 L 29.2 141.2 Z', ink);

  // Broad ink up front; the smaller upper flick briefly overlaps the cheek
  // brush in a gust instead of stretching either strand to fill the gap.
  paint(ctx, 'M 32.5 148 C 41 157.5 49 174.5 54.7 182'
    + ' C 59.8 190.5 65 195.8 ' + (h[4]-15.8) + ' ' + (h[5]-14.5)
    + ' C 62 195.4 54.9 190.0 47.4 181.4'
    + ' C 49.4 193.0 53.1 198.5 ' + (h[4]-9.7) + ' ' + (h[5]-3.1)
    + ' C 56.6 202.4 44.4 194.5 39 183.9'
    + ' C 31.6 168.4 28.5 156 32.5 148 Z', ink);

  paint(ctx, 'M 16.6 171 C 16.1 174.1 15.7 177.9 15.5 181.3'
    + ' C '+(gl[0]-.6)+' '+(gl[1]+4)+' '+(gl[2]-.3)+' '+gl[3]+' '+gl[4]+' '+gl[5]
    + ' C '+(gl[4]+.8)+' '+(gl[5]-.4)+' '+(gl[0]+1.4)+' '+(gl[1]+4)+' 18.1 179.5'
    + ' L 19.3 171 Z', '#fcf5f5');
  paint(ctx, 'M 22.4 169 C 24.5 178.1 27.8 183.4 32.8 188.7'
    + ' C 28.6 181.2 25.8 172.3 25.1 169.2 Z', '#f7edef');
  // Negative spaces between separate pencil contours, exposed to the
  // background as the heavier underlock follows the forward motion.
  const lift = pencil(phase,.105,[
    [23.3,194, 25.5,213, 40,228, 52,234, 32,230, 23,212],
    [22.5,192, 24,209, 34,224, 46,231, 28,227, 22.3,209],
    [24.5,195, 28,213, 43,226, 56,229, 37,229, 25.6,212],
    [26.6,194, 31,210, 47,223, 62,224, 40,226, 27,209],
    [25,194, 27,213, 43,227, 55,231, 34,231, 24,211],
    [22.8,193, 24.4,213, 37,229, 50,234, 31,231, 22.4,212],
  ]);
  ctx.globalCompositeOperation = 'destination-out';
  paint(ctx,'M '+lift.slice(0,2).join(' ')+c(lift,2)
    +' Q '+lift.slice(8,12).join(' ')+' Z','#000');
  ctx.globalCompositeOperation = 'source-over';
  paint(ctx,'M 44.1 201.2 C 48.1 216.8 '+(b[0]+14)+' '+(b[1]+11)+' '+(b[4]-6)+' '+(b[5]-4)
    +' C '+(b[4]-11)+' '+(b[5]-6.3)+' 48.2 227.7 44.1 201.2 Z','#e7dbe7');
  ctx.restore();

  // The skin under the front tip stays opaque through the cut. Remove only
  // what the new cel opens to air; wholesale erasure leaves a translucent
  // polygon seam even under an otherwise identical skin colour.
  const gaps = air.getContext('2d');
  gaps.globalCompositeOperation = 'source-over';
  gaps.fillStyle = '#fff';
  gaps.fillRect(0,0,width,height);
  gaps.globalCompositeOperation = 'destination-out';
  gaps.drawImage(paper,0,0);
  target.save();
  target.clip(new Path2D(replacement));
  target.setTransform(1,0,0,1,0,0);
  target.globalCompositeOperation = 'destination-out';
  target.drawImage(air,0,0);
  target.globalCompositeOperation = 'source-over';
  target.drawImage(paper,0,0);
  target.restore();
}
