import assert from "node:assert/strict";
import test, { type TestContext } from "node:test";
import { prepareThemeImageUpload } from "../src/lib/image-optimize.ts";

const MB = 1024 ** 2;
const file = (bytes: Uint8Array, name = "photo.png") => new File([bytes], name);
const jpegFrame = (width: number, height: number) => Buffer.from([
  0xff, 0xc2, 0, 11, 8, height >> 8, height & 255, width >> 8, width & 255, 1, 1, 0x11, 0,
]);
function jpeg(width: number, height: number, largeMetadata = false) {
  const segments = [Buffer.from([0xff, 0xd8])];
  if (largeMetadata) {
    // Each APP segment has a 16-bit length. The metadata as a whole exceeds 256 KiB.
    const app = Buffer.alloc(65537);
    app.set([0xff, 0xe1, 0xff, 0xff]);
    app.write("Exif\0\0", 4);
    app.set([0xff, 0xd9, ...jpegFrame(1, 1)], 10);
    segments.push(app, app, app, app, app);
  }
  return file(Buffer.concat([...segments, jpegFrame(width, height), Buffer.from([0xff, 0xd9])]), "photo.jpg");
}
function png(width: number, height: number, animated = false) {
  const bytes = Buffer.alloc(animated ? 53 : 33);
  bytes.set(Buffer.from("\x89PNG\r\n\x1a\n", "latin1"));
  bytes.writeUInt32BE(13, 8);
  bytes.write("IHDR", 12);
  bytes.writeUInt32BE(width, 16);
  bytes.writeUInt32BE(height, 20);
  if (animated) { bytes.writeUInt32BE(8, 33); bytes.write("acTL", 37); }
  return file(bytes);
}
function webp(kind: "VP8X" | "VP8L" | "VP8 ", width: number, height: number, animation?: "flag" | "ANIM" | "ANMF") {
  const bytes = Buffer.alloc(animation && animation !== "flag" ? 38 : 30);
  bytes.write("RIFF");
  bytes.writeUInt32LE(bytes.length - 8, 4);
  bytes.write("WEBP" + kind, 8);
  bytes.writeUInt32LE(10, 16);
  if (kind === "VP8X") {
    bytes[20] = animation === "flag" ? 2 : 0;
    bytes.writeUIntLE(width - 1, 24, 3);
    bytes.writeUIntLE(height - 1, 27, 3);
    if (animation && animation !== "flag") bytes.write(animation, 30);
  } else if (kind === "VP8L") {
    bytes[20] = 0x2f;
    bytes.writeUInt32LE((width - 1) | ((height - 1) << 14), 21);
  } else {
    bytes.writeUInt16LE(width, 26);
    bytes.writeUInt16LE(height, 28);
  }
  return file(bytes, "photo.webp");
}

function canvasMocks(t: TestContext, width: number, height: number, encode: (attempt: number) => number | null) {
  const close = t.mock.fn();
  const canvas = {
    width: 0, height: 0,
    getContext: () => ({ drawImage: t.mock.fn() }),
    toBlob: (callback: (blob: Blob | null) => void, type: string, quality: number) => {
      passes.push([canvas.width, canvas.height, type, quality]);
      const size = encode(passes.length);
      callback(size === null ? null : new Blob([new Uint8Array(size)], { type }));
    },
  };
  const passes: [number, number, string, number][] = [];
  const globals = { document: { createElement: () => canvas }, createImageBitmap: t.mock.fn(async () => ({ width, height, close })) };
  for (const [key, value] of Object.entries(globals)) {
    const old = Object.getOwnPropertyDescriptor(globalThis, key);
    Object.defineProperty(globalThis, key, { value, configurable: true });
    t.after(() => old ? Object.defineProperty(globalThis, key, old) : Reflect.deleteProperty(globalThis, key));
  }
  return { close, passes, canvas, decode: globals.createImageBitmap };
}

test("JPEG under 4 MiB still scales when its real frame follows more than 256 KiB of metadata", async t => {
  const mocks = canvasMocks(t, 6000, 4000, () => 64);
  const original = jpeg(6000, 4000, true);
  assert.ok(original.size > 256 * 1024 && original.size < 4 * MB);
  const result = await prepareThemeImageUpload(original, "wallpaper");
  assert.equal(result.optimized, true);
  assert.equal(result.file.name, original.name);
  assert.equal(result.file.type, "image/jpeg");
  assert.deepEqual(mocks.passes, [[4096, 2730, "image/jpeg", .86]]);
  assert.equal(mocks.close.mock.callCount(), 1);
  assert.equal(mocks.canvas.width, 0);
  assert.equal(mocks.canvas.height, 0);
});

test("small PNG, JPEG and all three WebP headers pass through without decoding", async () => {
  for (const original of [png(100, 200), jpeg(100, 200, true), ...(["VP8X", "VP8L", "VP8 "] as const).map(kind => webp(kind, 100, 200))]) {
    assert.deepEqual(await prepareThemeImageUpload(original, "slot"), { file: original, optimized: false });
  }
});

test("rejects unsupported and oversized input before decoding", async () => {
  await assert.rejects(prepareThemeImageUpload(new File(["<svg/>"], "photo.png"), "slot"), /静态/);
  await assert.rejects(prepareThemeImageUpload(new File([new Uint8Array(24 * MB + 1)], "photo.png"), "slot"), /图片太大/);
  await assert.rejects(prepareThemeImageUpload(png(9000, 9000), "wallpaper"), /图片尺寸过大/);
});

test("does not flatten APNG or animated WebP when resizing is needed", async () => {
  for (const original of [png(3000, 3000, true), ...(["flag", "ANIM", "ANMF"] as const).map(kind => webp("VP8X", 3000, 3000, kind))]) {
    await assert.rejects(prepareThemeImageUpload(original, "slot"), /不会动/);
  }
});

test("preserves transparency with WebP and shrinks again if encoding is too large", async t => {
  const mocks = canvasMocks(t, 3000, 1500, attempt => attempt === 1 ? MB + 1 : 64);
  const result = await prepareThemeImageUpload(png(3000, 1500), "slot");
  assert.equal(result.file.type, "image/webp");
  assert.equal(result.file.size, 64);
  assert.deepEqual(mocks.passes, [[2048, 1024, "image/webp", .86], [1474, 737, "image/webp", .86]]);
  assert.equal(mocks.close.mock.callCount(), 1);
});

test("releases the bitmap and canvas even when every encode fails", async t => {
  const mocks = canvasMocks(t, 3000, 3000, () => null);
  await assert.rejects(prepareThemeImageUpload(webp("VP8L", 3000, 3000), "slot"), /图片太大/);
  assert.equal(mocks.passes.length, 7);
  assert.equal(mocks.close.mock.callCount(), 1);
  assert.equal(mocks.canvas.width, 0);
  assert.equal(mocks.canvas.height, 0);
});
