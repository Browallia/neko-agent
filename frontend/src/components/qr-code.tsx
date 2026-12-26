import { tr } from "../i18n/index.ts";
import { useEffect, useState } from "react";

export function QrCode({ url, className, label = tr("访问地址二维码") }: { url: string; className?: string; label?: string }) {
  const [image, setImage] = useState<{ url: string; size: number; path: string }>();
  useEffect(() => {
    let cancelled = false;
    void import("qrcode-generator").then(({ default: qrcode }) => {
      const qr = qrcode(0, "M");
      qr.addData(url);
      qr.make();
      const count = qr.getModuleCount();
      const cells = [];
      for (let row = 0; row < count; row++) {
        for (let col = 0; col < count; col++) {
          if (qr.isDark(row, col)) cells.push(`M${col + 4},${row + 4}h1v1h-1z`);
        }
      }
      if (!cancelled) setImage({ url, size: count + 8, path: cells.join("") });
    }).catch(() => {});
    return () => { cancelled = true; };
  }, [url]);
  if (!image || image.url !== url) return null;
  const { size, path } = image;
  return (
    <svg className={className} viewBox={`0 0 ${size} ${size}`} aria-label={label} role="img" shapeRendering="crispEdges">
      <rect width={size} height={size} fill="white" />
      <path d={path} fill="black" />
    </svg>
  );
}
