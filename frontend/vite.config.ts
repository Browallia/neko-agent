import { readFile } from "node:fs/promises";
import { defineConfig } from "vite";

// Allow isolated builds while the running server is serving dist/.
export default defineConfig({
  plugins: [
    {
      name: "neko-release-metadata",
      apply: "build",
      transformIndexHtml() {
        const { VITE_NEKO_VERSION: version, VITE_NEKO_BUILD_ID: buildId } = process.env;
        if (version && buildId) {
          return [
            { tag: "meta", attrs: { name: "neko-version", content: version } },
            { tag: "meta", attrs: { name: "neko-build-id", content: buildId } },
          ];
        }
      },
    },
    {
      name: "inline-apple-touch-icon",
      apply: "build",
      transformIndexHtml: {
        order: "pre",
        async handler(html) {
          const icon = await readFile(new URL("./public/icon-180.png", import.meta.url));
          const dataUrl = `data:image/png;base64,${icon.toString("base64")}`;
          return html.replace(
            /(<link\s+rel="apple-touch-icon"[^>]*\shref=")\/icon-180\.png(?=")/g,
            (_match, prefix: string) => prefix + dataUrl,
          );
        },
      },
    },
  ],
  build: {
    ...(process.env.AGENT_BUILD_DIR
      ? { outDir: process.env.AGENT_BUILD_DIR, emptyOutDir: false }
      : {}),
    rollupOptions: { output: { manualChunks: { markdown: ["markdown-it"] } } },
  },
});
