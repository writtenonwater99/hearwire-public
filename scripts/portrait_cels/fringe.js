// Front fringe, in the original 256px drawing's coordinates. Each row is a
// pose for two ribbons in depth: crown-side bend, outer tip and inner tip.
// The short lock can curl back as the longer blade is still falling.
const poses = [
  [0,     -.6,  -1,    0,    -.8,  .6,   .4],
  [.16,   -.2,  -2.2,  .3,  -1.7,  .3,  -.4],
  [.34,   1.4,   3.2, -1.5,  1.4, -.4, -1.2],
  [.47,   1.1,   6.0, -3.1,  4.1, -2.5, -.8],
  [.62,    .1,   1.8, -1.4,  3.5, -2.0,  .4],
  [.76,   -.4,  -1.5,  .8,   -.4,   .2, 1.0],
  [.88,    .1,    .4, -.1,    .8,  -.6, -.3],
];

// Periodic Hermite in-betweens use the actual spacing of the key drawings.
function sample(phase) {
  let i = poses.findIndex(key => key[0] > phase) - 1;
  if (i < 0) i = poses.length - 1;
  const n = poses.length;
  const prev = poses[(i+n-1)%n], a = poses[i], b = poses[(i+1)%n], next = poses[(i+2)%n];
  const gap = (from,to) => (to[0]-from[0]+1)%1;
  const dt = gap(a,b);
  const t = (phase-a[0]+1)%1 / dt;
  const u = t*t, v = u*t;
  return a.slice(1).map((av,k) => {
    const j = k+1, bv = b[j];
    const m1 = dt*(bv-prev[j])/(gap(prev,a)+dt);
    const m2 = dt*(next[j]-av)/(dt+gap(b,next));
    return (2*v-3*u+1)*av + (v-2*u+t)*m1 + (3*u-2*v)*bv + (v-u)*m2;
  });
}

export function drawFringe(ctx, phase) {
  const [bow, tip, lift, thinTip, thinLift, split] = sample(phase);
  // Mask the completed cel once, so antialiasing at the root mixes only the
  // finished ink and the original drawing, never the skin underpaint.
  const plate=new OffscreenCanvas(ctx.canvas.width,ctx.canvas.height);
  const cel=plate.getContext("2d");
  cel.setTransform(ctx.getTransform());
  const paint = (color, path) => {cel.fillStyle=color;cel.fill(new Path2D(path));};
  cel.fillStyle="#fcf5f5";
  cel.fillRect(92,83,57,83);
  const pale = cel.createLinearGradient(124,103,135,158);
  pale.addColorStop(0,"#ecdaee"); pale.addColorStop(1,"#e6d5e5");
  // The fringe on the far side runs behind the turning ribbon.
  paint("#140e15", `M120 81 L150 82 L151 146.3 Q145 150.1 ${130+thinTip} ${154.9+thinLift} Q${134+bow} 140.6 ${131.5+bow} 123.4 Q130.5 104.8 120 81Z`);
  paint(pale, `M121.4 81 L149 81 L150.4 145.3 Q143.9 149.1 ${132.1+thinTip} ${152.1+thinLift} Q${136.4+bow} 137.4 ${133.5+bow} 120.6 Q130.9 101.6 121.4 81Z`);
  // Narrow flash of the light underside appears between the near and far tips.
  paint("#070608", `M119.8 81.2 C129.4 96.8 ${132.1+bow} 120 ${132.7+bow} 131.3 Q${133.7+tip*.5} ${146+lift*.3} ${124.2+tip} ${157.9+lift} Q${126.9+tip*.3} 145.6 ${125+bow} 128.4 C125.5 109.8 123.3 94 119.8 81.2Z`);
  paint("#f8ecf6", `M122.7 93.8 Q${130.4+bow} 115.8 ${130.2+bow} 132.9 Q${130.5+tip*.3} 146.8 ${125.4+tip} ${155.2+lift} Q${126.3+split} 141.4 ${124+bow} 125.1Z`);
  // The same near blade changes from convex to hooked during follow-through.
  paint("#010101", `M95 81 L119.8 83.9 C123.8 94.5 ${123.3+bow} 116.9 ${121.6+bow} 131.5 Q${121.3+tip*.3} ${148+lift*.4} ${114+tip} ${159.8+lift} Q${109.8+tip*.28} 152.8 102.7 135.7 C104.4 147.4 ${107.7+split} 155.1 ${111.1+split} 159.9 Q102.3 162.3 94 164 L90 120Z`);
  cel.globalCompositeOperation="destination-in";
  paint("#fff","M119.4 88.5 Q123 87 125.6 90 C132.3 100.4 137.6 109.6 139.3 125 C140.5 134 141.7 143.2 142.5 149.3 Q136.4 153.7 135.5 156.4 Q124 162 110 163 Q103 164 98.8 163.1 L98.7 146.2 L101.2 134.7 Q111 132.6 116.9 110.3Z");
  ctx.save();
  ctx.resetTransform();
  ctx.drawImage(plate,0,0);
  ctx.restore();
}
