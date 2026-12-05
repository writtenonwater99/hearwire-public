// Bella's pale side. Coordinates are ink positions in the 256px drawing.
// Each row is an authored outline: hanging, caught by the wind, curled back.
// No sampled hair pixels are used to draw these cels.
const line = '#0c090e';
const edge = '#e0c6f1';

function drawings(hanging, lifted, recoil) {
  const tokenize = path => path.match(/[A-Za-z]|-?(?:\d+\.?\d*|\.\d+)/g)
    .map(token => Number.isNaN(Number(token)) ? token : Number(token));
  const poses = [hanging, lifted, recoil].map(tokenize);
  for (const pose of poses.slice(1)) {
    if (pose.length !== poses[0].length || pose.some((part, i) =>
      typeof part === 'string' && part !== poses[0][i])) {
      throw new Error('Unequal ink contours in a Bella hair cel');
    }
  }
  return (wind, settle) => new Path2D(poses[0].map((part, i) => typeof part === 'string'
    ? part : part + (poses[1][i] - part) * wind + (poses[2][i] - part) * settle).join(' '));
}

// A broad gust gathers, briefly relents, then catches the tips again on the way
// down. The return curl has a separate drawing; it doesn't retrace the upstroke.
const windKeys = [
  [0, .05, .16], [.12, .16, 0], [.36, 1, 0], [.51, .64, .07],
  [.61, .75, .02], [.80, .02, .71], [.90, 0, .8],
];
const velocities = windKeys.map((key, i) => {
  const prev = windKeys[(i + windKeys.length - 1) % windKeys.length];
  const next = windKeys[(i + 1) % windKeys.length];
  const before = (key[0] - prev[0] + 1) % 1;
  const after = (next[0] - key[0] + 1) % 1;
  return [1, 2].map(channel => {
    const arriving = (key[channel] - prev[channel]) / before;
    const leaving = (next[channel] - key[channel]) / after;
    return arriving * leaving > 0 ? 2 / (1 / arriving + 1 / leaving) : 0;
  });
});

function exposure(phase, delay) {
  const t = (phase + 1 - delay) % 1;
  const i = windKeys.findLastIndex(key => key[0] <= t);
  const j = (i + 1) % windKeys.length;
  const a = windKeys[i], b = windKeys[j];
  const duration = (b[0] - a[0] + 1) % 1;
  const u = (t - a[0]) / duration;
  const mix = u * u * (3 - 2 * u);
  return [1, 2].map((channel, k) => a[channel] * (1 - mix) + b[channel] * mix
    + duration * u * (1 - u) * ((1 - u) * velocities[i][k] - u * velocities[j][k]));
}

// The outermost section has the shortest free length. Its pointed end turns
// upward on the return and crosses behind the second section in the gust.
const outside = drawings(
  'M209 90 C222 91 229 99 231.5 110 C232 122 238.5 128 242 138 C249 150 258 168 246 186 C247 171 241 161 238 157 C236 171 233 180 224 187 C226 163 216 140 201 128 Z',
  'M209 90 C222 91 229 99 231.5 110 C232 122 238.5 128 242 138 C246 149 252 156 260 163.5 C254 162.7 252 159 247 155 C245 163 239 174 227 182 C230 159 217 139 201 128 Z',
  'M209 90 C222 91 229 99 231.5 110 C232 122 238.5 128 242 138 C249 152 254 169 242 187 C246 171 242 165 237 160 C236 176 229 183 224 188 C227 164 216 140 201 128 Z',
);

const outsideInk = drawings(
  'M221 118 C225 128 236 141 241 155 C245 166 246 175 246 181 C250 163 240 146 235 139 C228 130 225 124 221 118 Z',
  'M221 118 C226 129 239 140 247 148 C253 154 257 155 259 158 C251 147 239 137 234 134 C228 128 225 124 221 118 Z',
  'M221 118 C226 129 235 140 240 155 C245 169 245 176 243 182 C250 166 239 145 235 139 C228 130 225 124 221 118 Z',
);

// Lower rear flick. The negative space between this tip and the outer crescent
// opens up on the second gust, visible from outside the head as well as inside.
const rear = drawings(
  'M208 103 C219 106 227 119 235 140 C245 165 244 197 218 211 C225 203 230 193 229 183 C223 197 212 208 201 216 C209 191 208 164 195 137 Z',
  'M208 103 C219 106 227 119 235 140 C244 155 242 181 249 183 C245 184 238 181 234 175 C230 191 216 201 202 209 C215 188 211 160 195 137 Z',
  'M208 103 C219 106 227 119 235 140 C242 164 245 193 222 216 C226 200 226 197 226 188 C217 203 211 212 200 216 C208 190 208 164 195 137 Z',
);

const rearInk = drawings(
  'M229 137 C236 156 237 178 225 198 C239 185 242 160 229 137 Z',
  'M229 137 C239 153 238 174 246 181 C245 166 242 151 229 137 Z',
  'M229 137 C235 158 235 185 223 203 C236 190 241 159 229 137 Z',
);

// The lowest nape ribbon curves back on itself. Its inner edge folds over
// first; its terminal point follows later than the broad cheek section.
const nape = drawings(
  'M198 112 C211 113 226 131 230 151 C235 173 229 198 207 212 C197 228 188 237 175 242 C184 233 192 221 193 211 C183 226 176 233 161 241 C176 220 186 203 188 185 C193 164 190 139 185 129 Z',
  'M198 112 C211 113 226 131 230 151 C237 172 235 184 227 194 C220 211 213 222 197 231 C207 218 208 209 207 203 C200 218 187 229 175 234 C186 217 195 196 194 181 C196 161 191 138 185 129 Z',
  'M198 112 C211 113 226 131 230 151 C233 176 226 199 205 214 C195 233 185 241 170 244 C181 234 188 221 190 214 C181 228 174 237 159 242 C176 218 184 206 187 186 C193 165 190 139 185 129 Z',
);

const napeShadow = drawings(
  'M225 165 C225 185 217 202 204 212 C198 226 191 233 183 237 C192 225 197 210 200 204 C214 197 223 182 225 165 Z',
  'M225 165 C229 184 220 201 215 205 C208 218 203 224 200 228 C208 212 207 207 210 200 C219 193 226 179 225 165 Z',
  'M225 165 C224 187 215 204 202 214 C195 228 186 237 177 241 C190 225 194 212 197 206 C211 201 220 185 225 165 Z',
);

const mid = drawings(
  'M185 105 C204 108 217 127 217 154 C218 179 209 205 198 219 C186 232 174 239 164 241 C179 229 183 214 184 204 C181 212 177 218 173 221 C178 204 179 196 181 180 C189 161 193 148 185 125 Z',
  'M185 105 C204 108 217 127 217 154 C222 176 220 196 211 210 C204 220 192 227 181 231 C191 218 194 210 193 200 C188 207 183 213 178 215 C185 200 185 192 184 178 C189 161 193 148 185 125 Z',
  'M185 105 C204 108 217 127 217 154 C216 180 208 204 195 223 C184 237 170 244 160 244 C174 230 180 217 181 207 C178 215 176 218 170 222 C175 206 177 196 180 181 C189 161 193 148 185 125 Z',
);

const midInk = drawings(
  'M211 140 C216 164 210 185 204 198 C208 182 210 162 211 140 Z',
  'M211 140 C219 162 216 181 212 192 C213 174 213 158 211 140 Z',
  'M211 140 C217 164 208 188 201 202 C207 181 209 163 211 140 Z',
);

// Twin cheek points share a root, not a moving endpoint. The top point slips
// over the dark parting while the lower point lingers and lengthens.
const faceLock = drawings(
  'M187 111 C198 116 204 134 205 150 C206 172 200 190 192 201 C185 211 177 222 171 225 C176 216 180 207 181 203 C175 208 170 210 165 210 C180 201 189 187 192 173 C186 185 175 196 159 196 C177 194 184 179 188 164 C191 150 194 135 187 118 Z',
  'M187 111 C198 116 204 134 205 150 C208 169 204 186 200 193 C194 204 188 211 181 216 C186 207 188 201 188 197 C183 203 177 205 171 204 C182 199 191 185 193 175 C187 184 179 191 166 192 C179 190 186 177 189 164 C192 148 194 135 187 118 Z',
  'M187 111 C198 116 204 134 205 150 C205 171 200 190 192 202 C184 213 175 222 169 226 C174 216 179 207 179 205 C174 209 170 212 163 211 C178 205 188 188 191 174 C185 188 172 198 157 197 C177 193 184 178 188 164 C191 150 194 135 187 118 Z',
);

const cheekShade = drawings(
  'M204 148 C205 178 194 199 172 223 C177 213 179 208 181 202 C175 207 170 209 166 209 C187 198 197 176 204 148 Z',
  'M204 148 C207 175 201 193 182 213 C185 207 187 202 188 196 C182 202 176 204 172 204 C189 194 199 175 204 148 Z',
  'M204 148 C206 176 194 201 170 224 C175 214 178 208 180 203 C173 208 168 211 165 210 C186 198 198 175 204 148 Z',
);

const rightCut = 'M193.4 139 C196 136 196 131 193 126 C196 121 201 117 208 112 Q219 109 232 107 L268 103 V258 H149 L149 246 C154 244 164 236 166 231 C169 225 166 222 164 218 Q162 210 160 206 L155.5 199 L156.5 192 C168 190 179 183 184 177 C189 169 190.7 160 191.5 152 Q193.1 144 193.4 139 Z';

function paint(ctx, drawing, timing, color, exterior = false) {
  const shape = drawing(...timing);
  if (exterior) {
    ctx.lineWidth = 3.35;
    ctx.strokeStyle = edge;
    ctx.stroke(shape);
  }
  ctx.fillStyle = color;
  ctx.fill(shape);
  if (exterior) {
    ctx.lineWidth = 1.55;
    ctx.strokeStyle = line;
    ctx.stroke(shape);
  }
}

function inkCel(ctx, phase) {
  ctx.lineJoin = 'round';
  ctx.lineCap = 'round';
  const cheek = new Path2D('M123 157 L197 148 C196 179 187 199 178.5 214 C167 230 148.5 243 134 250 L121 249 Z');
  ctx.lineWidth = 5.1;
  ctx.strokeStyle = edge;
  ctx.stroke(cheek);
  const skin = ctx.createLinearGradient(159, 177, 180, 228);
  skin.addColorStop(0, '#fcf6f5');
  skin.addColorStop(1, '#faf3f2');
  ctx.fillStyle = skin;
  ctx.fill(cheek);
  ctx.lineWidth = 2.5;
  ctx.strokeStyle = line;
  ctx.stroke(cheek);

  const lilac = ctx.createLinearGradient(180, 123, 242, 225);
  lilac.addColorStop(0, '#e3d3e7');
  lilac.addColorStop(.57, '#e6d5ed');
  lilac.addColorStop(1, '#f0def5');
  const outsideAt = exposure(phase, .012), rearAt = exposure(phase, .13);
  const napeAt = exposure(phase, .094), midAt = exposure(phase, .055);
  const cheekAt = exposure(phase, .025);
  paint(ctx, outside, outsideAt, lilac, true);
  paint(ctx, outsideInk, outsideAt, '#18131d');
  paint(ctx, rear, rearAt, lilac, true);
  paint(ctx, rearInk, rearAt, '#1b1620');
  paint(ctx, nape, napeAt, lilac, true);
  paint(ctx, napeShadow, napeAt, '#b9a4c6');
  paint(ctx, mid, midAt, lilac, true);
  paint(ctx, midInk, midAt, '#302833');
  paint(ctx, faceLock, cheekAt, lilac, true);
  paint(ctx, cheekShade, cheekAt, line);
}

let sheet;
export function drawRight(ctx, phase) {
  const {width, height} = ctx.canvas;
  if (!sheet || sheet.width !== width || sheet.height !== height) {
    sheet = new OffscreenCanvas(width, height);
  }
  const ink = sheet.getContext('2d');
  ink.resetTransform();
  ink.clearRect(0, 0, width, height);
  ink.save();
  ink.setTransform(ctx.getTransform());
  inkCel(ink, phase);
  // The original ink at the stationary root stays registered. A short feather
  // rejoins the new strokes under it. Fade old and new coverage additively
  // so a clipped antialiased edge can't leave a grey line across the cheek.
  const rootBlend = ink.createLinearGradient(0, 125, 0, 148);
  rootBlend.addColorStop(0, 'transparent');
  rootBlend.addColorStop(1, '#fff');
  ink.globalCompositeOperation = 'destination-in';
  ink.fillStyle = rootBlend;
  ink.fillRect(139, 90, 133, 176);
  ink.restore();
  ctx.save();
  ctx.clip(new Path2D(rightCut));
  ctx.globalCompositeOperation = 'destination-out';
  ctx.fillStyle = rootBlend;
  ctx.fillRect(139, 90, 133, 176);
  ctx.globalCompositeOperation = 'lighter';
  ctx.resetTransform();
  ctx.drawImage(sheet, 0, 0);
  ctx.restore();
}
