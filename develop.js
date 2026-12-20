// 🪄 自动修图 renderer for PhotoFlow: develops RAW / JPEG with Core Image. The source file is only read.
// usage: osascript -l JavaScript develop.js JOBS.json
// JOBS.json: [{src, out, long (0 = full size), tiff (16-bit instead of JPEG), r: recipe}] – prints one JSON line per job.
// Recipe (all optional, 0 = no change): straighten °, crop [x,y,w,h] 0–1 (after straightening, origin top-left),
//   exposure EV, temp / tint / highlights / shadows / contrast / blacks / whites / saturation / vibrance / clarity / vignette −100…100,
//   fade / grain 0…100, bw bool, hsl {red: [hue, sat, lum] −100…100, …}, split {shadows: [hue°, 0–100], highlights: […]},
//   local [{area: people|background|top|bottom|left|right|spot, box [x,y,w,h] (people), at [x,y] (spot), size 0–1, exposure, saturation, temp}]
ObjC.import('Foundation');
ObjC.import('CoreGraphics');
ObjC.import('CoreImage');
ObjC.import('Vision');
ObjC.import('ImageIO');

const P3 = () => $.CGColorSpaceCreateWithName($('kCGColorSpaceDisplayP3'));
const num = (v, d = 0) => (typeof v === 'number' && isFinite(v) ? v : d);
const clamp = (v, a = 0, b = 1) => Math.min(b, Math.max(a, v));
const vec = (x, y, z, w) => $.CIVector.vectorWithXYZW(x, y, z, w);
function filt(name, img, params) {
  const f = $.CIFilter.filterWithName(name);
  f.setDefaults;
  if (img) f.setValueForKey(img, 'inputImage');
  for (const k in params) f.setValueForKey(params[k], k);
  return f.outputImage;
}
const ext = img => { const e = img.extent; return {x: e.origin.x, y: e.origin.y, w: e.size.width, h: e.size.height}; };
const cropTo = (img, e) => img.imageByCroppingToRect($.CGRectMake(e.x, e.y, e.w, e.h));

/* ---- colour: everything global goes into one 33³ lookup table (Display P3, display brightness) */
const HUES = [['red', 0], ['orange', 30], ['yellow', 58], ['green', 120], ['aqua', 180], ['blue', 228], ['purple', 275], ['magenta', 320], ['red', 360]];
function hueWeights(h) {  // smooth mix of the two neighbouring colour ranges
  for (let i = 0; i < HUES.length - 1; i++) {
    const [a, x] = HUES[i], [b, y] = HUES[i + 1];
    if (h <= y) { const t = (1 - Math.cos(Math.PI * (h - x) / (y - x))) / 2; return [[a, 1 - t], [b, t]]; }
  }
  return [['red', 1]];
}
function rgb2hsl(r, g, b) {
  const mx = Math.max(r, g, b), mn = Math.min(r, g, b), l = (mx + mn) / 2, d = mx - mn;
  if (d < 1e-6) return [0, 0, l];
  const s = d / (1 - Math.abs(2 * l - 1) || 1);
  let h = mx === r ? ((g - b) / d) % 6 : mx === g ? (b - r) / d + 2 : (r - g) / d + 4;
  return [((h * 60) + 360) % 360, Math.min(1, s), l];
}
function hsl2rgb(h, s, l) {
  const c = (1 - Math.abs(2 * l - 1)) * s, x = c * (1 - Math.abs((h / 60) % 2 - 1)), m = l - c / 2, k = Math.floor(h / 60) % 6;
  const t = [[c, x, 0], [x, c, 0], [0, c, x], [0, x, c], [x, 0, c], [c, 0, x]][k];
  return [t[0] + m, t[1] + m, t[2] + m];
}
const luma = (r, g, b) => 0.229 * r + 0.692 * g + 0.079 * b;
function cube(R, N) {
  const shd = num(R.shadows) / 100, con = num(R.contrast) / 100, bl = num(R.blacks) / 100, wh = num(R.whites) / 100, fade = num(R.fade) / 100;
  const sat = num(R.saturation) / 100, vib = num(R.vibrance) / 100, hsl = R.hsl || {}, hasHsl = Object.keys(hsl).length > 0;
  const tone = v => {
    if (con > 0) v += con * 0.85 * (v * v * (3 - 2 * v) - v); else if (con < 0) v += con * 0.45 * (v - 0.45);
    if (shd > 0) v += shd * 0.55 * v * Math.pow(1 - clamp(v), 4); 
    v += bl * 0.14 * Math.pow(1 - clamp(v), 3) * (bl < 0 ? clamp(v * 8) : 1) + wh * 0.14 * Math.pow(clamp(v), 3);
    v = clamp(v);
    return fade > 0 ? fade * 0.22 + v * (1 - fade * 0.27) : v;
  };
  const sp = R.split || {}, tintOf = a => { if (!a || !num(a[1])) return null; const c = hsl2rgb(((a[0] % 360) + 360) % 360, 1, 0.5), y = luma(...c), k = a[1] / 100 * 0.22; return c.map(v => (v - y) * k); };
  const ts = tintOf(sp.shadows), th = tintOf(sp.highlights);
  const out = new Float32Array(N * N * N * 4);
  let o = 0;
  for (let bi = 0; bi < N; bi++) for (let gi = 0; gi < N; gi++) for (let ri = 0; ri < N; ri++) {
    let r = ri / (N - 1), g = gi / (N - 1), b = bi / (N - 1);
    // partly by brightness (keeps the hue), partly per channel (natural saturation); near black only per channel, or noise turns into colour
    const y0 = luma(r, g, b), k = y0 > 1e-4 ? tone(y0) / y0 : 1, q = 0.5 * clamp(y0 * 6 - 0.1);
    r = tone(r) * (1 - q) + Math.min(1, r * k) * q; g = tone(g) * (1 - q) + Math.min(1, g * k) * q; b = tone(b) * (1 - q) + Math.min(1, b * k) * q;
    if (hasHsl || sat || vib || R.bw) {
      let [h, s, l] = rgb2hsl(r, g, b);
      const chroma = Math.max(r, g, b) - Math.min(r, g, b), cw = clamp(chroma * 4);
      let dh = 0, ds = 0, dl = 0;
      if (hasHsl) for (const [name, w] of hueWeights(h)) { const v = hsl[name]; if (v) { dh += w * num(v[0]); ds += w * num(v[1]); dl += w * num(v[2]); } }
      h = (h + dh * 0.3 * cw + 360) % 360;
      const y = luma(r, g, b);
      let [R1, G1, B1] = hsl2rgb(h, s, l);
      let sc = (1 + ds / 100) * (1 + sat) * (1 + vib * (1 - clamp(chroma * 1.6)) * (h > 8 && h < 45 ? 0.5 : 1));
      if (R.bw) sc = 0;
      const y1 = luma(R1, G1, B1), lm = 1 + dl / 100 * 0.7 * cw;
      r = (y1 + (R1 - y1) * sc) * lm; g = (y1 + (G1 - y1) * sc) * lm; b = (y1 + (B1 - y1) * sc) * lm;
    }
    if (ts || th) {
      const y = clamp(luma(r, g, b)), a = Math.pow(1 - y, 2) * clamp(y * 5 + 0.04), c = y * y;
      if (ts) { r += ts[0] * a; g += ts[1] * a; b += ts[2] * a; }
      if (th) { r += th[0] * c; g += th[1] * c; b += th[2] * c; }
    }
    out[o++] = clamp(r); out[o++] = clamp(g); out[o++] = clamp(b); out[o++] = 1;
  }
  return out;
}
const B64 = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/';
function toData(f32) {
  const u = new Uint8Array(f32.buffer), parts = [];
  let s = '', i = 0;
  for (; i + 2 < u.length; i += 3) {
    const n = (u[i] << 16) | (u[i + 1] << 8) | u[i + 2];
    s += B64[n >> 18] + B64[(n >> 12) & 63] + B64[(n >> 6) & 63] + B64[n & 63];
    if (s.length > 30000) { parts.push(s); s = ''; }
  }
  if (i < u.length) { const n = (u[i] << 16) | ((u[i + 1] || 0) << 8); s += B64[n >> 18] + B64[(n >> 12) & 63] + (i + 1 < u.length ? B64[(n >> 6) & 63] : '=') + '='; }
  parts.push(s);
  return $.NSData.alloc.initWithBase64EncodedStringOptions(parts.join(''), 0);
}

/* ---- local areas: white = affected */
const color = v => $.CIColor.colorWithRedGreenBlue(v, v, v);
function vision(req, img) {
  const h = $.VNImageRequestHandler.alloc.initWithCIImageOptions(img, $.NSDictionary.dictionary);
  if (!h.performRequestsError($.NSArray.arrayWithObject(req), null)) return [];
  const res = req.results, out = [];
  for (let i = 0; res && !res.isNil() && i < res.count; i++) out.push(res.objectAtIndex(i));
  return out;
}
function segment(img, e) {  // person mask of region e, as a grey image in the same place
  const req = $.VNGeneratePersonSegmentationRequest.alloc.init;
  req.qualityLevel = 0;  // accurate
  const r = vision(req, cropTo(img, e).imageByApplyingTransform($.CGAffineTransformMakeTranslation(-e.x, -e.y)));
  if (!r.length) return null;
  const m = $.CIImage.imageWithCVPixelBuffer(r[0].pixelBuffer), me = ext(m);
  return cropTo(filt('CIColorMatrix', m.imageByApplyingTransform($.CGAffineTransformMakeScale(e.w / me.w, e.h / me.h)).imageByApplyingTransform($.CGAffineTransformMakeTranslation(e.x, e.y)),
    {inputRVector: vec(1, 0, 0, 0), inputGVector: vec(1, 0, 0, 0), inputBVector: vec(1, 0, 0, 0)}), e);
}
function peopleMask(img, e0, box) {  // box [x,y,w,h] 0–1 (origin top-left): where the people are, if known
  const bx = Array.isArray(box) && box.length === 4 && box.every(v => typeof v === 'number') ? box : null;
  const x0 = bx ? clamp(bx[0] - 0.04) : 0, y0 = bx ? clamp(bx[1] - 0.04) : 0, x1 = bx ? clamp(bx[0] + bx[2] + 0.04) : 1, y1 = bx ? clamp(bx[1] + bx[3] + 0.04) : 1;
  const e = {x: Math.round(e0.x + x0 * e0.w), y: Math.round(e0.y + (1 - y1) * e0.h), w: Math.max(8, Math.round((x1 - x0) * e0.w)), h: Math.max(8, Math.round((y1 - y0) * e0.h))};
  // find each person first, then cut them out close up: small figures and silhouettes are missed in the whole frame
  const bright = filt('CIExposureAdjust', img, {inputEV: $(1)}), seen = [];
  const req = $.VNDetectHumanRectanglesRequest.alloc.init;
  req.upperBodyOnly = false;
  for (const src of [img, bright]) for (const o of vision(req, cropTo(src, e).imageByApplyingTransform($.CGAffineTransformMakeTranslation(-e.x, -e.y)))) {
    const b = o.boundingBox, q = {x: b.origin.x, y: b.origin.y, w: b.size.width, h: b.size.height}, cx = q.x + q.w / 2, cy = q.y + q.h / 2;
    if (!seen.some(s => Math.abs(s.x + s.w / 2 - cx) < s.w * 0.4 && Math.abs(s.y + s.h / 2 - cy) < s.h * 0.4)) seen.push(q);
  }
  let all = null;
  if (!seen.length) { if (!bx) return null; all = segment(bright, e); }
  for (const q of seen.slice(0, 8)) {
    const px = Math.max(q.w * 0.45, 0.03), py = q.h * 0.25;
    const a0 = clamp(q.x - px), b0 = clamp(q.y - py), a1 = clamp(q.x + q.w + px), b1 = clamp(q.y + q.h + py);
    const r = {x: Math.round(e.x + a0 * e.w), y: Math.round(e.y + b0 * e.h), w: Math.round((a1 - a0) * e.w), h: Math.round((b1 - b0) * e.h)};
    const m = segment(q.h < 0.5 ? bright : img, r);
    if (m) all = all ? filt('CIMaximumCompositing', m, {inputBackgroundImage: all}) : m;
  }
  if (!all) return null;
  const black = cropTo(filt('CIConstantColorGenerator', null, {inputColor: color(0)}), e0);
  return cropTo(filt('CIGaussianBlur', filt('CIMorphologyMinimum', filt('CISourceOverCompositing', all, {inputBackgroundImage: black}).imageByClampingToExtent, {inputRadius: $(Math.max(e0.w, e0.h) / 1200)}), {inputRadius: $(Math.max(e0.w, e0.h) / 900)}), e0);
}
function areaMask(L, img, e) {
  const size = clamp(num(L.size, 0.5), 0.05, 1), pt = (x, y) => $.CIVector.vectorWithXY(e.x + x * e.w, e.y + (1 - y) * e.h);
  if (L.area === 'people' || L.area === 'background') {
    const m = peopleMask(img, e, L.box);
    if (!m) return null;
    return L.area === 'people' ? m : filt('CIColorInvert', m, {});
  }
  if (L.area === 'spot') {
    const at = L.at || [0.5, 0.5], rad = size * Math.max(e.w, e.h) / 2;
    return cropTo(filt('CIRadialGradient', null, {inputCenter: pt(num(at[0], 0.5), num(at[1], 0.5)), inputRadius0: $(rad * 0.25), inputRadius1: $(rad), inputColor0: color(1), inputColor1: color(0)}), e);
  }
  const ends = {top: [[0.5, 0], [0.5, size]], bottom: [[0.5, 1], [0.5, 1 - size]], left: [[0, 0.5], [size, 0.5]], right: [[1, 0.5], [1 - size, 0.5]]}[L.area];
  if (!ends) return null;
  return cropTo(filt('CISmoothLinearGradient', null, {inputPoint0: pt(...ends[0]), inputPoint1: pt(...ends[1]), inputColor0: color(1), inputColor1: color(0)}), e);
}

function develop(job) {
  const R = job.r || {}, url = $.NSURL.fileURLWithPath(job.src);
  if (!$.NSFileManager.defaultManager.fileExistsAtPath(job.src)) throw new Error('source not found');
  const isRaw = /\.(arw|dng|cr3|cr2|nef|raf|rw2|orf|pef|srw)$/i.test(job.src);
  let img, K = num(R.temp) * 28, T = num(R.tint) * 0.5;
  if (isRaw) {
    const raw = $.CIRAWFilter.filterWithImageURL(url);
    if (!raw || raw.isNil()) throw new Error('RAW format not supported');
    const ns = raw.nativeSize, full = Math.max(ns.width, ns.height);
    if (job.long) raw.scaleFactor = Math.min(1, job.long / (full * Math.max(0.35, R.crop ? Math.max(R.crop[2], R.crop[3]) : 1)));
    raw.exposure = num(R.exposure);
    raw.neutralTemperature = clamp(raw.neutralTemperature + K, 2000, 25000);
    raw.neutralTint = raw.neutralTint + T;
    img = raw.outputImage;
  } else {
    const o = $.NSMutableDictionary.alloc.init;
    o.setObjectForKey($.NSNumber.numberWithBool(true), $('kCIImageApplyOrientationProperty'));
    img = $.CIImage.imageWithContentsOfURLOptions(url, o);
    if (!img || img.isNil()) throw new Error('cannot read image');
    const e = ext(img), f = job.long ? Math.min(1, job.long / Math.max(e.w, e.h)) : 1;
    if (f < 1) img = filt('CILanczosScaleTransform', img, {inputScale: $(f), inputAspectRatio: $(1)});
    if (num(R.exposure)) img = filt('CIExposureAdjust', img, {inputEV: $(num(R.exposure))});
    if (K || T) img = filt('CITemperatureAndTint', img, {inputNeutral: $.CIVector.vectorWithXY(6500 + K, T), inputTargetNeutral: $.CIVector.vectorWithXY(6500, 0)});
  }
  if (!img || img.isNil()) throw new Error('develop failed');
  let e = ext(img);
  // straighten: rotate, then keep the largest rectangle of the same shape without empty corners
  const deg = clamp(num(R.straighten), -15, 15);
  if (deg) {
    const a = -deg * Math.PI / 180, cx = e.x + e.w / 2, cy = e.y + e.h / 2;
    let t = $.CGAffineTransformMakeTranslation(cx, cy); t = $.CGAffineTransformRotate(t, a); t = $.CGAffineTransformTranslate(t, -cx, -cy);
    img = img.imageByApplyingTransform(t);
    const sn = Math.abs(Math.sin(a)), cs = Math.abs(Math.cos(a)), z = Math.min(e.w / (e.w * cs + e.h * sn), e.h / (e.w * sn + e.h * cs));
    e = {x: cx - e.w * z / 2, y: cy - e.h * z / 2, w: e.w * z, h: e.h * z};
    img = cropTo(img, e);
  }
  const hl = num(R.highlights) / 100, sh = num(R.shadows) / 100, whole = Math.max(e.w, e.h);
  if (hl || sh) img = cropTo(filt('CIHighlightShadowAdjust', img.imageByClampingToExtent, {inputHighlightAmount: $(clamp(1 + Math.min(0, hl) * 0.7, 0, 1)), inputShadowAmount: $(clamp(sh, -1, 1) * 0.9), inputRadius: $(whole / 90)}), e);
  const warn = [];
  for (const L of (R.local || []).slice(0, 4)) {
    const m = areaMask(L, img, e);
    if (!m) { warn.push('no ' + L.area + ' found'); continue; }
    let v = img;
    if (num(L.exposure)) v = filt('CIExposureAdjust', v, {inputEV: $(clamp(num(L.exposure), -2.5, 2.5))});
    if (num(L.temp)) v = filt('CITemperatureAndTint', v, {inputNeutral: $.CIVector.vectorWithXY(6500 + num(L.temp) * 28, 0), inputTargetNeutral: $.CIVector.vectorWithXY(6500, 0)});
    if (num(L.saturation)) v = filt('CIColorControls', v, {inputSaturation: $(clamp(1 + num(L.saturation) / 100, 0, 2))});
    img = cropTo(filt('CIBlendWithMask', v, {inputBackgroundImage: img, inputMaskImage: m}), e);
  }
  const cl = num(R.clarity) / 100;
  if (cl > 0) img = cropTo(filt('CIUnsharpMask', img.imageByClampingToExtent, {inputRadius: $(whole / 70), inputIntensity: $(cl * 0.55)}), e);
  if (cl < 0) img = cropTo(filt('CIDissolveTransition', img, {inputTargetImage: cropTo(filt('CIGaussianBlur', img.imageByClampingToExtent, {inputRadius: $(whole / 160)}), e), inputTime: $(-cl * 0.45)}), e);
  // working space (linear sRGB) → Display P3 in display brightness → table → back, so wide-gamut sunsets survive
  img = filt('CILinearToSRGBToneCurve', filt('CIColorMatrix', img, {inputRVector: vec(0.8225, 0.1775, 0, 0), inputGVector: vec(0.0332, 0.9668, 0, 0), inputBVector: vec(0.0171, 0.0724, 0.9105, 0)}), {});
  img = filt('CIColorCube', img, {inputCubeDimension: $(33), inputCubeData: toData(cube(R, 33))});
  img = filt('CIColorMatrix', filt('CISRGBToneCurveToLinear', img, {}), {inputRVector: vec(1.2249, -0.2249, 0, 0), inputGVector: vec(-0.0420, 1.0420, 0, 0), inputBVector: vec(-0.0197, -0.0786, 1.0983, 0)});
  if (R.crop) {
    const c = R.crop;
    e = {x: Math.round(e.x + c[0] * e.w), y: Math.round(e.y + (1 - c[1] - c[3]) * e.h), w: Math.round(c[2] * e.w), h: Math.round(c[3] * e.h)};
    img = cropTo(img, e);
  } else { const x = Math.ceil(e.x), y = Math.ceil(e.y); e = {x, y, w: Math.floor(e.x + e.w) - x, h: Math.floor(e.y + e.h) - y}; img = cropTo(img, e); }
  const big = Math.max(e.w, e.h), vg = num(R.vignette) / 100;
  if (vg) img = cropTo(filt('CIVignetteEffect', img, {inputCenter: $.CIVector.vectorWithXY(e.x + e.w / 2, e.y + e.h / 2), inputRadius: $(big * 0.62), inputIntensity: $(clamp(vg, -1, 1)), inputFalloff: $(0.6)}), e);
  const gr = num(R.grain) / 100;
  if (gr > 0) {  // fine film grain, added in display brightness so the darks aren't flooded
    const k = Math.max(1, big / 1800), q = gr * 0.11;
    let g = $.CIFilter.filterWithName('CIRandomGenerator').outputImage.imageByApplyingTransform($.CGAffineTransformMakeScale(k, k));
    g = cropTo(filt('CIGaussianBlur', g, {inputRadius: $(0.6 * k)}), e);
    g = filt('CIColorMatrix', g, {inputRVector: vec(q, 0, 0, 0), inputGVector: vec(q, 0, 0, 0), inputBVector: vec(q, 0, 0, 0), inputAVector: vec(0, 0, 0, 0), inputBiasVector: vec(-q / 2, -q / 2, -q / 2, 0)});
    img = cropTo(filt('CISRGBToneCurveToLinear', filt('CIAdditionCompositing', g, {inputBackgroundImage: filt('CILinearToSRGBToneCurve', img, {})}), {}), e);
  }
  return {img, e, warn};
}

// copy the camera's metadata from j.meta_from into the finished JPEG j.src → j.out without touching its pixels
function copyMeta(j) {
  const raw = $.CGImageSourceCreateWithURL($.NSURL.fileURLWithPath(j.meta_from), null);
  const src = $.CGImageSourceCreateWithURL($.NSURL.fileURLWithPath(j.src), null);
  if (!raw || !src) throw new Error('cannot read');
  const md = $.CGImageSourceCopyMetadataAtIndex(raw, 0, null);
  if (!md) throw new Error('no metadata');
  const m = $.CGImageMetadataCreateMutableCopy(md);
  // the pixels are upright and cropped; no location in shared photos
  for (const t of ['tiff:Orientation', 'exif:PixelXDimension', 'exif:PixelYDimension', 'tiff:ImageWidth', 'tiff:ImageLength',
                   'exif:GPSLatitude', 'exif:GPSLongitude', 'exif:GPSAltitude', 'exif:GPSLatitudeRef', 'exif:GPSLongitudeRef',
                   'exif:GPSAltitudeRef', 'exif:GPSTimeStamp', 'exif:GPSDateStamp', 'exif:GPSMapDatum', 'exif:GPSVersionID'])
    $.CGImageMetadataRemoveTagWithPath(m, null, $(t));
  const dst = $.CGImageDestinationCreateWithURL($.NSURL.fileURLWithPath(j.out), $.CGImageSourceGetType(src), 1, null);
  const opts = $.NSMutableDictionary.alloc.init;
  opts.setObjectForKey(ObjC.castRefToObject(m), $('kCGImageDestinationMetadata'));
  opts.setObjectForKey($.NSNumber.numberWithBool(true), $('kCGImageDestinationMergeMetadata'));
  if (!$.CGImageDestinationCopyImageSource(dst, src, opts, null)) throw new Error('metadata copy failed');
  return {ok: true};
}

function run(argv) {
  const jobs = JSON.parse(ObjC.unwrap($.NSString.stringWithContentsOfFileEncodingError(argv[0], 4, null)));
  const ctx = $.CIContext.context, lines = [];
  for (const j of jobs) {
    if (j.meta_from) { try { lines.push(JSON.stringify(copyMeta(j))); } catch (err) { lines.push(JSON.stringify({ok: false, error: String(err.message || err)})); } continue; }
    try {
      let {img, e, warn} = develop(j);
      const url = $.NSURL.fileURLWithPath(j.out), opts = $.NSMutableDictionary.alloc.init;
      if (j.meta) {  // keep the camera's EXIF (date, camera, lens, settings) – the pixels are already upright
        const src = $.CGImageSourceCreateWithURL($.NSURL.fileURLWithPath(j.src), null);
        const props = src ? ObjC.castRefToObject($.CGImageSourceCopyPropertiesAtIndex(src, 0, null)) : null;
        if (props && !props.isNil()) {
          const m = props.mutableCopy;
          for (const k of ['Orientation', 'PixelWidth', 'PixelHeight', '{TIFF}', '{GPS}']) m.removeObjectForKey(k);  // no location in shared photos
          const tiff = props.objectForKey('{TIFF}');
          if (tiff && !tiff.isNil()) { const t = tiff.mutableCopy; t.removeObjectForKey('Orientation'); m.setObjectForKey(t, '{TIFF}'); }
          img = img.imageBySettingProperties(m);
        }
      }
      let ok;
      if (j.tiff) ok = ctx.writeTIFFRepresentationOfImageToURLFormatColorSpaceOptionsError(img, url, $.kCIFormatRGBA16, P3(), opts, null);
      else {
        opts.setObjectForKey($.NSNumber.numberWithDouble(0.9), $('kCGImageDestinationLossyCompressionQuality'));
        ok = ctx.writeJPEGRepresentationOfImageToURLColorSpaceOptionsError(img, url, P3(), opts, null);
      }
      lines.push(JSON.stringify(ok ? {ok: true, w: e.w, h: e.h, warn} : {ok: false, error: 'write failed'}));
    } catch (err) { lines.push(JSON.stringify({ok: false, error: String(err.message || err)})); }
  }
  return lines.join('\n');
}
