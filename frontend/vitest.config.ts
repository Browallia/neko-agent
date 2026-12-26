import { defineConfig } from "vitest/config";

export default defineConfig({
  test: {
    include: ["test/batch-a/*.test.tsx"],
    environment: "happy-dom",
  },
});
