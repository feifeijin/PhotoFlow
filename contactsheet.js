// Contact sheet for PhotoFlow's AI: one JPEG with labeled thumbnails, so the AI reads 1 image instead of N.
// usage: osascript -l JavaScript contactsheet.js OUT.jpg COLS CELL_W CELL_H img1 label1 img2 label2 ...
ObjC.import('AppKit');
function run(argv) {
  const out = argv[0], cols = +argv[1], cw = +argv[2], ch = +argv[3];
  const items = [];
  for (let i = 4; i + 1 < argv.length; i += 2) items.push([argv[i], argv[i + 1]]);
  const rows = Math.ceil(items.length / cols), W = cols * cw, H = rows * ch, LBL = 26;
  const rep = $.NSBitmapImageRep.alloc.initWithBitmapDataPlanesPixelsWidePixelsHighBitsPerSampleSamplesPerPixelHasAlphaIsPlanarColorSpaceNameBytesPerRowBitsPerPixel(
    null, W, H, 8, 4, true, false, $.NSDeviceRGBColorSpace, 0, 0);
  const g = $.NSGraphicsContext.graphicsContextWithBitmapImageRep(rep);
  $.NSGraphicsContext.saveGraphicsState;
  $.NSGraphicsContext.setCurrentContext(g);
  $.NSColor.colorWithCalibratedWhiteAlpha(0.08, 1).setFill;
  $.NSRectFill($.NSMakeRect(0, 0, W, H));
  const attrs = $.NSMutableDictionary.alloc.init;
  attrs.setObjectForKey($.NSFont.boldSystemFontOfSize(19), $('NSFont'));
  attrs.setObjectForKey($.NSColor.yellowColor, $('NSColor'));
  items.forEach(([path, label], i) => {
    const c = i % cols, r = Math.floor(i / cols);
    const x0 = c * cw, y0 = H - (r + 1) * ch;          // AppKit origin is bottom-left
    const img = $.NSImage.alloc.initWithContentsOfFile(path);
    if (img && !img.isNil()) {
      const s = img.size, aw = cw - 8, ah = ch - LBL - 8;
      const k = Math.min(aw / s.width, ah / s.height), dw = s.width * k, dh = s.height * k;
      img.drawInRectFromRectOperationFraction(
        $.NSMakeRect(x0 + (cw - dw) / 2, y0 + LBL + (ah - dh) / 2 + 4, dw, dh), $.NSZeroRect, $.NSCompositingOperationSourceOver, 1);
    }
    $(label).drawAtPointWithAttributes($.NSMakePoint(x0 + 6, y0 + 3), attrs);
  });
  $.NSGraphicsContext.restoreGraphicsState;
  const data = rep.representationUsingTypeProperties($.NSBitmapImageFileTypeJPEG, $.NSDictionary.dictionaryWithObjectForKey($.NSNumber.numberWithDouble(0.82), $.NSImageCompressionFactor));
  return data.writeToFileAtomically(out, true) ? 'ok' : 'fail';
}
