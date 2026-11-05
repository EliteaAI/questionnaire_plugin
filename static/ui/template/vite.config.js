import { defineConfig, loadEnv } from 'vite'
import react from '@vitejs/plugin-react'

// https://vitejs.dev/config/
export default ({ mode }) => {
  const env = loadEnv(mode, process.cwd(), '')
  const { VITE_DEV_SERVER = 'https://dev.elitea.ai' } = env

  return defineConfig({
    plugins: [react()],
    base: './',
    build: {
      outDir: '../dist',
      emptyOutDir: true,
      sourcemap: true,
    },
    server: {
      port: 5176, // Different port from other UIs
      proxy: {
        // In dev the UI calls the platform proxy path: /app/ui_host/questionnaire/api/<project_id>/...
        '/app': {
          target: VITE_DEV_SERVER,
          changeOrigin: true,
          secure: false,
        },
      },
    },
  })
}
