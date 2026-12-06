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

/** 打开 PDF 文档，参数已统一补全。 */
export function openDocument(source: DocumentSource): Promise<PDFDocumentProxy> {
  return pdfjsLib.getDocument({
    ...source,
    cMapUrl: `${BASE}pdfjs/cmaps/`,
    cMapPacked: true,
    standardFontDataUrl: `${BASE}pdfjs/standard_fonts/`,
  }).promise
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
