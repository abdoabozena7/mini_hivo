import { fileURLToPath } from "node:url";
import { defineConfig } from "vitest/config";
import studioConfig from "./vite.config";

const protocolDir = fileURLToPath(new URL("./src/protocol/orchcode", import.meta.url));

export default defineConfig({
  ...studioConfig,
  root: fileURLToPath(new URL(".", import.meta.url)),
  resolve: {
    alias: [
      { find: /^@hivo\/protocol$/, replacement: `${protocolDir}/index.ts` },
      { find: /^@hivo\/protocol\/(.*)$/, replacement: `${protocolDir}/$1` },
    ],
  },
  test: {
    environment: "jsdom",
    include: ["src/**/*.{test,spec}.{ts,tsx}"],
  },
});
