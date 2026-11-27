// @vitest-environment node
import { expect, it } from 'vitest';
import { createServer } from 'vite';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';

it('keeps public brand images out of the module graph behind the backend brand route', async () => {
  const cache = await mkdtemp(join(tmpdir(), 'career-vite-assets-'));
  const server = await createServer({
    configFile: fileURLToPath(new URL('../vite.config.ts', import.meta.url)),
    root: fileURLToPath(new URL('../', import.meta.url)),
    cacheDir: cache,
    logLevel: 'silent',
    server: { middlewareMode: true, watch: null, hmr: false },
    optimizeDeps: { noDiscovery: true, include: [] },
  });
  try {
    for (const path of ['/src/App.vue', '/src/views/LoginView.vue']) {
      const result = await server.transformRequest(path);
      expect(result?.code).toContain('/brand/logo-light.png');
      expect(result?.code).not.toMatch(/(?:import|from)\s*["']\/brand\/[^"']*\?import/);
    }
  } finally {
    await server.close();
    await rm(cache, { recursive: true, force: true });
  }
}, 15000);
