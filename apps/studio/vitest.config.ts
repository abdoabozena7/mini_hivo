import { fileURLToPath } from "node:url";
import { defineConfig } from "vitest/config";
import studioConfig from "./vite.config";

export default defineConfig({
  ...studioConfig,
  root: fileURLToPath(new URL(".", import.meta.url)),
  test: {
    environment: "jsdom",
    include: ["src/**/*.{test,spec}.{ts,tsx}"],
  },
});
