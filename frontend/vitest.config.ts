import { defineConfig } from "vitest/config";

export default defineConfig({
  test: {
    include: ["test/batch-a/*.test.tsx", "test/batch-d.test.tsx", "test/memory-*.test.tsx"],
    environment: "happy-dom",
  },
});
