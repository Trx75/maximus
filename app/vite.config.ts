import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// The backend binds an ephemeral loopback port per launch (docs/ARCHITECTURE.md,
// "Process lifecycle"), so the port/token arrive via .env.local in dev and via an
// injected global under Tauri. No proxy: WebSockets are not subject to CORS, and a
// proxy would hide the real loopback boundary we are trying to test.
// The callback form is only here for `mode`: a release bundle must not carry what a dev server
// wants. `vite build` runs in "production"; `vite` (the dev server) and vitest do not.
export default defineConfig(({ mode }) => ({
  plugins: [react()],
  clearScreen: false,
  // Vitest stubs a CSS import out of the box, which is right for a suite that renders components to a
  // string. One test needs the stylesheet as text — the rule that gives the standing-instruction box the
  // width of its row (ADR-136) is geometry, and there is no layout engine and no jsdom here to observe
  // it in, so the only honest assertion is the one made against the rule where it is written.
  test: { css: true },
  server: {
    // Not 5173: another dev server on this machine owns it, and strictPort means a
    // collision fails loudly instead of silently moving the port under the docs.
    port: 5180,
    strictPort: true,
    host: "127.0.0.1",
  },
  build: {
    target: "es2022",
    outDir: "dist",
    // Measured on the bundle this repository was about to ship: `sourcemap: true` put a `.js.map`
    // beside every chunk, and a map is the whole TypeScript tree — every file, every comment — one
    // DevTools press away from whoever has the folder. `scripts/package.ps1` now refuses a `dist`
    // that contains one; this is the same decision made where it is cheap to make.
    sourcemap: mode !== "production",
    rollupOptions: {
      output: { manualChunks: { three: ["three"] } },
    },
  },
}));
