// High-quality crop/convert for PhotoFlow's platform versions (ImageIO: full resolution, keeps the ICC profile).
// usage: osascript -l JavaScript render.js IN OUT QUALITY [x y w h]   (crop rect in pixels, origin top-left, optional)
ObjC.import('Foundation');
ObjC.import('CoreGraphics');
ObjC.import('ImageIO');
function run(argv) {
  const [inp, out, q] = argv;
  const src = $.CGImageSourceCreateWithURL($.NSURL.fileURLWithPath(inp), null);
  if (!src) return 'fail: cannot read';
  // apply EXIF orientation so the pixels are upright
  const opts = $.NSDictionary.dictionaryWithObjectsForKeys(
    [$.NSNumber.numberWithBool(true), $.NSNumber.numberWithBool(true), $.NSNumber.numberWithInt(1e6)],
    [$.kCGImageSourceCreateThumbnailWithTransform, $.kCGImageSourceCreateThumbnailFromImageAlways, $.kCGImageSourceThumbnailMaxPixelSize]);
  let img = $.CGImageSourceCreateThumbnailAtIndex(src, 0, opts);
  if (!img) return 'fail: decode';
  if (argv.length >= 7) {
    const [x, y, w, h] = argv.slice(3, 7).map(Number);
    img = $.CGImageCreateWithImageInRect(img, $.CGRectMake(x, y, w, h));
  }
  const dst = $.CGImageDestinationCreateWithURL($.NSURL.fileURLWithPath(out), $('public.jpeg'), 1, null);
  const props = $.NSMutableDictionary.alloc.init;
  props.setObjectForKey($.NSNumber.numberWithDouble(+q), $.kCGImageDestinationLossyCompressionQuality);
  $.CGImageDestinationAddImage(dst, img, props);
  return $.CGImageDestinationFinalize(dst) ? 'ok ' + $.CGImageGetWidth(img) + 'x' + $.CGImageGetHeight(img) : 'fail: write';
}
