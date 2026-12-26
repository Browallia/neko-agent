const MB = 1024 ** 2;

function jpegSize(bytes: DataView) {
  let pos = 2;
  while (pos + 4 <= bytes.byteLength && bytes.getUint8(pos) === 255) {
    while (pos < bytes.byteLength && bytes.getUint8(pos) === 255) pos++;
    if (pos + 3 > bytes.byteLength) break;
    const marker = bytes.getUint8(pos++);
    if (marker === 0xda || marker === 0xd9) break;
    const length = bytes.getUint16(pos);
    if (length < 2 || pos + length > bytes.byteLength) break;
    if (length >= 8 && marker >= 0xc0 && marker <= 0xcf && ![0xc4, 0xc8, 0xcc].includes(marker)) {
      return [bytes.getUint16(pos + 5), bytes.getUint16(pos + 3)];
    }
    pos += length;
  }
  return undefined;
}

function bitmapSize(bytes: DataView, png: boolean, jpg: boolean) {
  if (jpg) return jpegSize(bytes);
  if (png && bytes.byteLength >= 24) return [bytes.getUint32(16), bytes.getUint32(20)];
  if (png || bytes.byteLength < 25) return;
  switch (bytes.getUint32(12)) {
    case 0x56503858: // Extended WebP canvas
      if (bytes.byteLength < 30) break;
      return [24, 27].map(i => 1 + bytes.getUint8(i) + bytes.getUint8(i + 1) * 256 + bytes.getUint8(i + 2) * 65536);
    case 0x5650384c: { // Lossless WebP
      const dimensions = bytes.getUint32(21, true);
      return [(dimensions & 0x3fff) + 1, ((dimensions >>> 14) & 0x3fff) + 1];
    }
    case 0x56503820: // Lossy WebP
      if (bytes.byteLength >= 30) return [bytes.getUint16(26, true) & 0x3fff, bytes.getUint16(28, true) & 0x3fff];
  }
  return undefined;
}

export async function prepareThemeImageUpload(file: File, purpose: "slot" | "wallpaper") {
  if (!file.size || file.size > 24 * MB) throw Error("图片太大，请先缩小后再试");
  return prepareImageUpload(file, (purpose === "slot" ? 1 : 4) * MB, purpose === "slot" ? 2048 : 4096, false);
}

export async function prepareDropImageUpload(file: File) {
  if (!file.size || file.size > 24 * MB) throw Error("图片太大或为空，请换一张");
  return prepareImageUpload(file, 2 * MB, 2048, true);
}

async function prepareImageUpload(file: File, limit: number, maxEdge: number, keepAnimation: boolean) {
  const header = new Uint8Array(await file.slice(0, 33).arrayBuffer());
  const text = (offset: number, length: number) => String.fromCharCode(...header.slice(offset, offset + length));
  const png = header[0] === 137 && text(1, 7) === "PNG\r\n\x1a\n";
  const jpg = header[0] === 255 && header[1] === 216 && header[2] === 255;
  const webp = text(0, 4) === "RIFF" && text(8, 4) === "WEBP";
  const gif = text(0, 6) === "GIF87a" || text(0, 6) === "GIF89a";
  const original = { file, optimized: false };
  const originalAnimation = () => {
    if (file.size > 10 * MB) throw Error("动图太大，请选一张小一点的图片");
    return original;
  };
  if (keepAnimation && gif) return originalAnimation();
  if (!png && !jpg && !webp) throw Error(keepAnimation ? "请选择 PNG、JPEG、GIF 或 WebP 图片" : "请选择静态 PNG、JPEG 或 WebP 图片");
  if (keepAnimation && file.size <= limit) return original;
  let size = bitmapSize(new DataView(jpg ? await file.slice(0, 256 * 1024).arrayBuffer() : header.buffer), png, jpg);
  if (jpg && !size) size = jpegSize(new DataView(await file.arrayBuffer()));
  if (file.size <= limit && (!size || Math.max(...size) <= maxEdge)) return { file, optimized: false };
  if (!size || size.some(edge => edge <= 0 || edge > 12000) || size[0] * size[1] > 64_000_000) {
    throw Error("图片尺寸过大或无法读取，请先缩小后再试");
  }
  if (png || webp) {
    // Do not silently flatten animations during optimization.
    const bytes = new DataView(await file.arrayBuffer());
    for (let pos = png ? 8 : 12; pos + 8 <= bytes.byteLength;) {
      const kind = bytes.getUint32(pos + (png ? 4 : 0));
      if ([0x6163544c, 0x6663544c, 0x66644154, 0x414e494d, 0x414e4d46].includes(kind) ||
          (kind === 0x56503858 && pos + 8 < bytes.byteLength && bytes.getUint8(pos + 8) & 2)) {
        if (keepAnimation) return originalAnimation();
        throw Error("请选择不会动的图片");
      }
      const size = bytes.getUint32(pos + (png ? 0 : 4), webp);
      pos += size + (png ? 12 : 8 + size % 2);
    }
  }
  const bitmap = await createImageBitmap(file).catch(() => { throw Error("打不开这张图片，请换一张"); });
  const canvas = document.createElement("canvas");
  try {
    const context = canvas.getContext("2d");
    if (!context) throw Error("无法缩小图片，请换一张");
    const type = jpg ? "image/jpeg" : "image/webp"; // WebP preserves transparency.
    let scale = Math.min(1, maxEdge / Math.max(bitmap.width, bitmap.height));
    for (let attempt = 0; attempt < 7; attempt++, scale *= 0.72) {
      canvas.width = Math.max(1, Math.floor(bitmap.width * scale));
      canvas.height = Math.max(1, Math.floor(bitmap.height * scale));
      context.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
      const encoded = await new Promise<Blob | null>(resolve => canvas.toBlob(resolve, type, .86));
      if (encoded?.size && encoded.size <= limit) return { file: new File([encoded], file.name, { type: encoded.type }), optimized: true };
    }
    throw Error("图片太大，请先缩小后再试");
  } finally {
    bitmap.close();
    canvas.width = canvas.height = 0;
  }
}
