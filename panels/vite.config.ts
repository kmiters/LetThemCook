import { fileURLToPath } from 'node:url'
import { defineConfig } from 'vite'
import tailwindcss from '@tailwindcss/vite'

export default defineConfig({
  resolve: { alias: { '@': fileURLToPath(new URL('./src', import.meta.url)) } },
  plugins: [tailwindcss()],
  build: {
    assetsInlineLimit: 0,
    manifest: true,
    rollupOptions: { input: { board: 'board.html', usage: 'usage.html' } },
  },
})
