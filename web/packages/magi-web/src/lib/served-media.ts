const INLINE_TYPES = /^(image\/(png|jpe?g|gif|webp|avif|bmp)|(audio|video)\/[\w.+-]+)$/;

export function servedMediaHeaders(mimeType: string): Record<string, string> {
  const type = mimeType.split(";", 1)[0].trim().toLowerCase();
  const inline = INLINE_TYPES.test(type);
  return {
    "Content-Type": inline || type === "image/svg+xml" ? type : "application/octet-stream",
    ...(inline ? {} : { "Content-Disposition": "attachment" }),
    "Content-Security-Policy": "default-src 'none'; sandbox",
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "private, max-age=31536000, immutable",
  };
}
