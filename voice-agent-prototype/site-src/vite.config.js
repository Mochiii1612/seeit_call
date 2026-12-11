// The landing page at https://callvilo.tech/. `npm run build` writes the finished page into
// ../site/, which is what the server gets (deploy/install_site.sh): the server never runs Node.
// Caddy serves / and /site/*, so every file is addressed under /site/.
import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

export default defineConfig({
  base: '/site/',
  plugins: [react()],
  build: {
    outDir: '../site',
    emptyOutDir: true,
    assetsDir: 'assets',
    sourcemap: false,
  },
});
