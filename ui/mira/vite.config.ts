// Modified by the Mira forked for Claude Code project; see NOTICE.
import path from "path"
import tailwindcss from "@tailwindcss/vite"
import react from "@vitejs/plugin-react"
import { defineConfig } from "vite"

import branding from "../../src/mira/branding.json"

// https://vite.dev/config/
export default defineConfig({
  plugins: [
    react(),
    tailwindcss(),
    {
      name: "product-name",
      transformIndexHtml: (html) =>
        html.replaceAll("%PRODUCT_NAME%", branding.product_name),
    },
  ],
  // The dev server must be allowed to read the shared branding file.
  server: {
    fs: { allow: [__dirname, path.resolve(__dirname, "../../src/mira/branding.json")] },
  },
  resolve: {
    alias: {
      "@": path.resolve(__dirname, "./src"),
    },
  },
})
