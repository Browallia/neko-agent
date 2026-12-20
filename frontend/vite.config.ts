import { readFile } from "node:fs/promises";
import { defineConfig } from "vite";

// Allow isolated builds while the running server is serving dist/.
export default defineConfig({
  plugins: [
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
