/**
 * pdfjs 的统一入口。
 *
 * ⚠️ 必须带 `cMapUrl` 与 `standardFontDataUrl`：缺了它们，pdfjs 无法解析
 * 预定义 CMap 的 CID 字体，页面会被渲染成**纯空白**（不报错、不出占位图）。
 * 中文 PDF 绝大多数都用 CID 字体，所以这不是可选优化，而是能否显示的前提。
 *
 * 资源由 vite.config.ts 里的 `pdfjsAssets` 插件提供：
 * - 开发期从 node_modules 直接读
 * - 构建期 emit 到 `pdfjs/cmaps/`、`pdfjs/standard_fonts/`
 */
import * as pdfjsLib from 'pdfjs-dist'
import pdfjsWorker from 'pdfjs-dist/build/pdf.worker.min.mjs?url'

pdfjsLib.GlobalWorkerOptions.workerSrc = pdfjsWorker

const BASE = import.meta.env.BASE_URL

export type DocumentSource =
  | { url: string }
  | { data: ArrayBuffer | Uint8Array }

export type PDFDocumentProxy = pdfjsLib.PDFDocumentProxy

/** 打开后的文档，附带销毁能力（pdfjs v6 的类型里 PDFDocumentProxy 不暴露 destroy）。 */
export interface LoadedDocument {
  doc: PDFDocumentProxy
  /** 销毁文档并回收它的 Web Worker。 */
  destroy(): Promise<void>
}

/** 打开 PDF 文档，参数已统一补全。调用方负责在用完后 `destroy()`。 */
export async function loadDocument(source: DocumentSource): Promise<LoadedDocument> {
  const task = pdfjsLib.getDocument({
    ...source,
    cMapUrl: `${BASE}pdfjs/cmaps/`,
    cMapPacked: true,
    standardFontDataUrl: `${BASE}pdfjs/standard_fonts/`,
  })
  try {
    const doc = await task.promise
    return { doc, destroy: () => task.destroy() }
  } catch (error) {
    // 加载失败也必须销毁：pdfjs 只在 LoadingTask.destroy() 里回收 worker，
    // 只 await 失败的 promise 会把这个 worker 永久留下。
    void task.destroy().catch(() => {})
    throw error
  }
}

// ---------------------------------------------------------------------------
// 按 url 共享文档
// ---------------------------------------------------------------------------
// 同一份 PDF 会被 N 个页面 shape 和框选截图反复打开。每次 `getDocument` 都会新建
// 一个 PDFDocumentProxy 和一个 Web Worker，并把整份 PDF 读进内存 —— 200 页的 PDF
// 就是 200 个 worker，滚动浏览足以把标签页撑爆。所以这里按 url 共享，并做引用计数：
// 最后一个使用者释放时销毁，worker 与内存随之回收。

interface CacheEntry {
  promise: Promise<LoadedDocument>
  refs: number
  /** 已排队的销毁定时器；重新被引用时取消它。 */
  destroyTimer: number | null
}

const urlCache = new Map<string, CacheEntry>()

/**
 * 引用归零后延迟销毁的窗口。
 *
 * 页面 shape 会在"渲染完成"后立刻释放引用，但 tldraw 可能马上又挂载同一个 url
 * （重排、撤销、StrictMode 重挂）。立即销毁会把正在飞行的渲染打断，
 * 表现为页面永久停在"正在加载"。留一个短窗口让重新获取取消销毁。
 */
const DESTROY_DELAY_MS = 2000

/** 取得（必要时打开）某个 url 对应的文档，并增加一次引用。必须配对 `releaseDocument`。 */
export function acquireDocument(url: string): Promise<LoadedDocument> {
  let entry = urlCache.get(url)
  if (!entry) {
    const promise = loadDocument({ url })
    entry = { promise, refs: 0, destroyTimer: null }
    const created = entry
    urlCache.set(url, created)
    promise.catch(() => {
      if (urlCache.get(url) === created) urlCache.delete(url)
    })
  }
  if (entry.destroyTimer !== null) {
    window.clearTimeout(entry.destroyTimer)
    entry.destroyTimer = null
  }
  entry.refs += 1
  return entry.promise
}

/** 释放一次引用；归零后延迟销毁文档。 */
export function releaseDocument(url: string): void {
  const entry = urlCache.get(url)
  if (!entry) return
  entry.refs = Math.max(0, entry.refs - 1)
  if (entry.refs > 0 || entry.destroyTimer !== null) return
  entry.destroyTimer = window.setTimeout(() => {
    // 定时器触发时可能又被引用了（期间 acquire 会把 timer 置空并 refs++）
    const current = urlCache.get(url)
    if (current !== entry || entry.refs > 0) return
    urlCache.delete(url)
    void entry.promise.then((loaded) => loaded.destroy()).catch(() => {})
  }, DESTROY_DELAY_MS)
}

/**
 * 在画布上渲染一页。
 *
 * 先铺白底再渲染：pdfjs 不会自动填充背景，画布默认全透明，
 * 之后转成 JPEG（无 alpha）时透明会变成**黑色**，Agent 收到的就是黑底图。
 */
export async function renderPage(
  page: pdfjsLib.PDFPageProxy,
  canvas: HTMLCanvasElement,
  viewport: pdfjsLib.PageViewport,
): Promise<void> {
  const context = canvas.getContext('2d')
  if (!context) throw new Error('无法获取 2D 绘图上下文')
  context.fillStyle = '#ffffff'
  context.fillRect(0, 0, canvas.width, canvas.height)
  await page.render({ canvas, canvasContext: context, viewport }).promise
}
