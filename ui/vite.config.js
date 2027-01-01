import { defineConfig } from 'vite'
import { svelte } from '@sveltejs/vite-plugin-svelte'

// The result is committed: installing the proxy needs no Node.
export default defineConfig({
  plugins: [svelte()],
  build: { outDir: '../wol_llm_proxy/web', emptyOutDir: true, assetsInlineLimit: 0 },
  server: { proxy: { '/api': 'http://127.0.0.1:8484' } },
})
