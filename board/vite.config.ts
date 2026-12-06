import react from '@vitejs/plugin-react'
import { createReadStream, existsSync, readdirSync, readFileSync, statSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { defineConfig, type Plugin, type ProxyOptions } from 'vite'

const here = path.dirname(fileURLToPath(import.meta.url))

/**
 * pdfjs 需要按需拉取 CMap 与标准字体文件，否则 CID 字体（中文 PDF 几乎全是）
 * 会被渲染成纯空白。这些文件在 node_modules 里，不能靠 `?url` 一次性打包，
 * 所以这里用一个插件：开发期做静态中间件，构建期 emit 进产物。
 */
function pdfjsAssets(): Plugin {
  const mounts: Array<{ prefix: string; dir: string }> = [
    { prefix: '/pdfjs/cmaps/', dir: path.join(here, 'node_modules/pdfjs-dist/cmaps') },
    {
      prefix: '/pdfjs/standard_fonts/',
      dir: path.join(here, 'node_modules/pdfjs-dist/standard_fonts'),
    },
  ]

  return {
    name: 'pdfjs-assets',
    configureServer(server) {
      server.middlewares.use((req, res, next) => {
        const url = (req.url ?? '').split('?')[0]
        for (const { prefix, dir } of mounts) {
          if (!url.startsWith(prefix)) continue
          const name = url.slice(prefix.length)
          // 只允许一层文件名，杜绝目录穿越
          if (!name || name.includes('/') || name.includes('\\') || name.includes('..')) continue
          const file = path.join(dir, name)
          if (!existsSync(file) || !statSync(file).isFile()) continue
          res.setHeader(
            'Content-Type',
            name.endsWith('.bcmap') ? 'application/octet-stream' : 'font/ttf',
          )
          res.setHeader('Cache-Control', 'public, max-age=3600')
          createReadStream(file).pipe(res)
          return
        }
        next()
      })
    },
    generateBundle() {
      for (const { prefix, dir } of mounts) {
        if (!existsSync(dir)) continue
        for (const name of readdirSync(dir)) {
          const file = path.join(dir, name)
          if (!statSync(file).isFile()) continue
          this.emitFile({
            type: 'asset',
            fileName: `${prefix.slice(1)}${name}`,
            source: readFileSync(file),
          })
        }
      }
    },
  }
}

/**
 * 后端地址。fz-ctx-manager 自身没有 CORS 中间件，kviz serve 也没有，
 * 所以开发期统一走 Vite 代理 —— 这样两个后端仓库一行都不用改。
 * 生产部署需要一个等价的网关来做同样的路径转发。
 */
const FZ_ORIGIN = process.env.FZ_ORIGIN ?? 'http://127.0.0.1:8300'
const KVIZ_ORIGIN = process.env.KVIZ_ORIGIN ?? 'http://127.0.0.1:8765'

const proxy: Record<string, ProxyOptions> = {
  // fz 的 REST 接口（含 SSE 事件流）
  '/api': {
    target: FZ_ORIGIN,
    changeOrigin: true,
  },
  // fz 的前端工具桥（WebSocket）
  '/ws': {
    target: FZ_ORIGIN,
    changeOrigin: true,
    ws: true,
  },
  // kviz serve 的静态片段。kviz 以 / 为根托管 sessions 目录，
  // 所以这里要把 /kviz 前缀剥掉。
  '/kviz': {
    target: KVIZ_ORIGIN,
    changeOrigin: true,
    rewrite: (path) => path.replace(/^\/kviz/, ''),
  },
}

// https://vite.dev/config/
export default defineConfig({
  plugins: [react(), pdfjsAssets()],
  // dev 与 preview 共用同一套代理：打包后 `npm run preview` 也能直接跑
  server: { proxy },
  preview: { proxy },
})
