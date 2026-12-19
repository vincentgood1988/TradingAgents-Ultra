import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import path from 'path'

// 运营端入口前缀与后端运营参数同名；开发期代理据此转发，前缀改了不用改代码。
const ADMIN_PATH = (process.env.VITE_TA_ADMIN_PATH || 'admin').replace(/^\/+|\/+$/g, '')

export default defineConfig({
  plugins: [react()],
  resolve: {
    alias: {
      '@': path.resolve(__dirname, './src'),
    },
  },
  build: {
    // 只切两块公共依赖：vendor 是 React 运行时与路由，charts 是图形库（K 线用 lightweight-charts、
    // 智能体协作图用 @xyflow/react）。页面本身的块由 App.tsx 的按路由懒加载自然切出，不在这里枚举。
    // 不要按页面域继续切细：块数一多请求数上升，首屏收益反被抵消。
    rollupOptions: {
      output: {
        manualChunks(id: string) {
          if (!id.includes('node_modules')) return
          if (/[\\/]node_modules[\\/](react|react-dom|react-router|react-router-dom|scheduler)[\\/]/.test(id)) {
            return 'vendor'
          }
          if (/[\\/]node_modules[\\/](lightweight-charts|@xyflow)[\\/]/.test(id)) {
            return 'charts'
          }
        },
      },
    },
  },
  server: {
    port: 5173,
    proxy: {
      '/api': {
        target: 'http://localhost:8000',
        changeOrigin: true,
        rewrite: (path) => path.replace(/^\/api/, ''),
      },
      '/v1': {
        target: 'http://localhost:8000',
        changeOrigin: true,
      },
      [`/${ADMIN_PATH}/api`]: {
        target: 'http://localhost:8000',
        changeOrigin: true,
      },
      '/healthz': {
        target: 'http://localhost:8000',
        changeOrigin: true,
      },
      '/openapi.json': {
        target: 'http://localhost:8000',
        changeOrigin: true,
      },
      '/docs': {
        target: 'http://localhost:8000',
        changeOrigin: true,
      },
    },
  },
})
