import { defineConfig } from "vite";
import vue from "@vitejs/plugin-vue";
const target = process.env.CAREER_API_TARGET || "http://127.0.0.1:8000";
const proxy = Object.fromEntries(
  ["/web-api", "/api/auth/browser-", "/api/interview-sessions"].map((path) => [
    path,
    { target, ws: true, changeOrigin: false },
  ]),
);
function health(server: any, mode: string) {
  server.middlewares.use("/_career/health", (_: any, res: any) => {
    res.setHeader("Content-Type", "application/json");
    res.end(JSON.stringify({ status: "ok", frontend: "vue", mode }));
  });
  server.middlewares.use("/_stcore/health", (_: any, res: any) => {
    res.setHeader("Content-Type", "text/plain");
    res.end("ok");
  });
}
export default defineConfig({
  plugins: [
    // Absolute public URLs also belong to backend routes at the gateway.
    // Keep them as image URLs instead of requesting PNGs as ?import modules.
    vue({ template: { transformAssetUrls: { includeAbsolute: false } } }),
    {
      name: "health",
      configureServer: (server) => health(server, "dev"),
      configurePreviewServer: (server) => health(server, "preview"),
    },
  ],
  server: { proxy },
  preview: { proxy },
  build: {
    target: "es2022",
    rollupOptions: {
      output: {
        manualChunks: {
          "vue-vendor": ["vue", "vue-router"],
          "markdown-vendor": ["markdown-it", "dompurify"],
          "icons-vendor": ["lucide-vue-next"],
        },
      },
    },
  },
});
