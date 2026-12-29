import { createHash } from "node:crypto";
import { fileURLToPath } from "node:url";
import { readFile } from "node:fs/promises";
import { defineConfig } from "vite";
import { nekoCssLayers } from "./build/css-layers";

// Allow isolated builds while the running server is serving dist/.
export default defineConfig({
  server: { fs: { allow: [
    fileURLToPath(new URL(".", import.meta.url)),
    fileURLToPath(new URL("../backend/core/reply_limits.json", import.meta.url)),
    fileURLToPath(new URL("../backend/plugins/theme_palettes.json", import.meta.url)),
    fileURLToPath(new URL("../backend/plugins/theme_textures.json", import.meta.url)),
  ] } },
  plugins: [
    nekoCssLayers(),
    {
      name: "neko-release-metadata",
      apply: "build",
      transformIndexHtml: {
        order: "post",
        async handler(html, context) {
          const { version: sourceVersion } = JSON.parse(
            await readFile(new URL("./package.json", import.meta.url), "utf8"),
          ) as { version: string };
          const version = process.env.VITE_NEKO_VERSION || sourceVersion;
          const hash = createHash("sha256").update(html);
          for (const name of Object.keys(context.bundle ?? {}).sort()) hash.update(name);
          const buildId = process.env.VITE_NEKO_BUILD_ID || `${version}+${hash.digest("hex").slice(0, 12)}`;
          return [
            { tag: "meta", attrs: { name: "neko-version", content: version } },
            { tag: "meta", attrs: { name: "neko-build-id", content: buildId } },
          ];
        },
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
    rollupOptions: {
      output: {
        manualChunks: {
          markdown: ["markdown-it"],
          "wiki-graph-engine": ["d3-force", "d3-quadtree"],
          codemirror: [
            "@codemirror/state", "@codemirror/view", "@codemirror/commands",
            "@codemirror/language", "@codemirror/lang-markdown", "@codemirror/autocomplete",
          ],
        },
      },
    },
  },
});
