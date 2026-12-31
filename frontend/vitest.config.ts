import { defineConfig } from "vitest/config";

export default defineConfig({
  test: {
    include: ["test/batch-a/*.test.tsx", "test/batch-d.test.tsx", "test/memory-*.test.tsx", "test/i18n.test.tsx", "test/execution-drawer.test.tsx"],
    environment: "happy-dom",
  },
});
