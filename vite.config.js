import { defineConfig, loadEnv } from 'vite'
import vue from '@vitejs/plugin-vue'

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), '')
  return {
    plugins: [vue()],
    server: {
      host: '127.0.0.1', port: 15173, strictPort: true,
      proxy: { '/ops/api/v1': { target: env.API_PROXY_TARGET || 'http://127.0.0.1:18000', changeOrigin: false } },
    },
    preview: { host: '127.0.0.1', port: 4173, strictPort: true },
    build: { rolldownOptions: { output: { codeSplitting: { groups: [{ name: 'element-plus', test: /node_modules[\\/]element-plus/ }] } } } },
  }
})
