# One gdk-pixbuf loader cache over every loader the shell shows images with (DECISIONS D21, D32):
# gdk-pixbuf's own (PNG and JPEG are built into the library; the cache lists the rest), librsvg's and the WebP loader. The cache a wrapper hook builds
# from gdk-pixbuf alone has no WebP, and `PixbufDecoder` then refuses every WebP.
{
  runCommand,
  gdk-pixbuf,
  librsvg,
  webp-pixbuf-loader,
}:
let
  dir = "lib/gdk-pixbuf-2.0/2.10.0";
in
runCommand "gdk-pixbuf-loaders" { } ''
    mkdir -p $out/${dir}
    ${gdk-pixbuf.dev}/bin/gdk-pixbuf-query-loaders \
      ${gdk-pixbuf}/${dir}/loaders/*.so \
      ${librsvg}/${dir}/loaders/*.so \
      ${webp-pixbuf-loader}/${dir}/loaders/*.so > $out/${dir}/loaders.cache
    grep -q '"image/webp"' $out/${dir}/loaders.cache
    grep -q '"image/svg+xml"' $out/${dir}/loaders.cache
  ''
