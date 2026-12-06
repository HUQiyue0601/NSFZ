/**
 * 框选区域截图。
 *
 * board 的 PDF 页是 canvas 位图，没有文本层，所以"框选文字"实际拿不到文字。
 * 这里把与框选矩形相交的 PDF 页重新渲染一遍并裁出相交区域，作为多模态图片
 * 随需求一起发给 Agent —— 让 Agent 至少能"看见"用户选了什么。
 */
import type { Editor, TLShapeId } from 'tldraw'
import { acquireDocument, releaseDocument, renderPage } from '../pdfjs'
import type { CapturedImage, SelectedRect } from './port'

/**
 * 输出图片长边上限。
 *
 * 图片以 base64 随消息发给后端，并会被原样写进会话历史；后端对图片按固定 token
 * 估算，长边越大，实际 token 与落盘体积越高。1024 已经足够 Agent 看清公式与图表。
 */
const MAX_EDGE = 1024
const JPEG_QUALITY = 0.8
/** 与 PdfPageShape 的渲染倍率保持一致，避免裁剪坐标错位。 */
const RENDER_SCALE = 1.5
/** 单次最多带几张图，避免一次请求塞进太多图片。 */
const MAX_IMAGES = 3

const PDF_PAGE_TYPE = 'pdf-page'

interface PdfPageProps {
  w: number
  h: number
  pdfUrl: string
  pageNumber: number
}

interface PageHit {
  shapeId: TLShapeId
  props: PdfPageProps
  bounds: { x: number; y: number; w: number; h: number }
  bookKey: string | null
}

/** 找出与框选矩形相交的 PDF 页（按页码排序，保证顺序稳定）。 */
function findPageHits(editor: Editor, rect: SelectedRect): PageHit[] {
  const hits: PageHit[] = []
  for (const shape of editor.getCurrentPageShapes()) {
    if (shape.type !== PDF_PAGE_TYPE) continue
    const bounds = editor.getShapePageBounds(shape.id)
    if (!bounds) continue

    const overlapX = Math.min(rect.x + rect.w, bounds.maxX) - Math.max(rect.x, bounds.minX)
    const overlapY = Math.min(rect.y + rect.h, bounds.maxY) - Math.max(rect.y, bounds.minY)
    if (overlapX <= 1 || overlapY <= 1) continue

    const props = shape.props as unknown as PdfPageProps
    if (!props.pdfUrl) continue

    const meta = shape.meta as { bookKey?: unknown } | undefined
    hits.push({
      shapeId: shape.id,
      props,
      bounds: { x: bounds.minX, y: bounds.minY, w: bounds.width, h: bounds.height },
      bookKey: typeof meta?.bookKey === 'string' ? meta.bookKey : null,
    })
  }
  hits.sort((a, b) => a.props.pageNumber - b.props.pageNumber)
  return hits
}

/**
 * 框选区域属于哪本书。
 *
 * 框选跨了多本书时返回 null：一份讲解动画只能对应一本书的会话，
 * 硬取第一本会让 Agent 拿错上下文。调用方此时走临时会话，由用户自己描述需求。
 */
export function resolveBookKey(editor: Editor, rect: SelectedRect): string | null {
  const keys = new Set<string>()
  for (const hit of findPageHits(editor, rect)) {
    if (hit.bookKey) keys.add(hit.bookKey)
  }
  if (keys.size === 1) return [...keys][0]
  return null
}

/**
 * 截取框选区域。框选不含 PDF 页时返回空数组。
 *
 * `signal` 用于在逐页渲染期间响应取消：多页截图可能耗时数秒（每页要重新
 * 光栅化），不接信号的话用户点取消后仍会继续截完，并在随后被 `setStatus`
 * 覆盖掉「已取消」的提示。
 */
export async function captureSelection(
  editor: Editor,
  rect: SelectedRect,
  signal?: AbortSignal,
): Promise<CapturedImage[]> {
  const allHits = findPageHits(editor, rect)
  const hits = allHits.slice(0, MAX_IMAGES)
  const images: CapturedImage[] = []

  for (const hit of hits) {
    // 每页渲染前后都复查：abort 必须立刻停下，而不是截完剩下的页
    if (signal?.aborted) throw new Error('生成已取消')
    try {
      const dataUrl = await renderHit(hit, rect)
      if (signal?.aborted) throw new Error('生成已取消')
      if (dataUrl) {
        images.push({ dataUrl, label: `第 ${hit.props.pageNumber} 页的框选区域` })
      }
    } catch (error) {
      if (signal?.aborted) throw error
      // 单页失败不影响其余页
      console.warn('[capture] 页面截图失败', hit.props.pageNumber, error)
    }
  }

  // 超出上限时明确告知，而不是静默丢掉 —— 否则 Agent 会以为只框到这几页
  if (allHits.length > hits.length) {
    console.warn(
      `[capture] 框选跨了 ${allHits.length} 页，只截取前 ${MAX_IMAGES} 页（其余 ${
        allHits.length - hits.length
      } 页未包含）`,
    )
  }

  return images
}

async function renderHit(hit: PageHit, rect: SelectedRect): Promise<string | null> {
  // 与页面 shape 共用同一个 PDFDocumentProxy（见 pdfjs.ts 的引用计数）
  const { doc } = await acquireDocument(hit.props.pdfUrl)
  try {
    const page = await doc.getPage(hit.props.pageNumber)

    const unscaled = page.getViewport({ scale: 1 })
    // shape 的宽高就是页面按 baseWidth 等比缩放的结果，没有留白，所以页面与 shape 一一对应
    const fitScale = hit.props.w / unscaled.width
    const viewport = page.getViewport({ scale: fitScale * RENDER_SCALE })

    const source = document.createElement('canvas')
    source.width = Math.max(1, Math.round(viewport.width))
    source.height = Math.max(1, Math.round(viewport.height))
    await renderPage(page, source, viewport)
    // ⚠️ 不调 page.cleanup()：同一页可能正被页面 shape 并发渲染，
    // cleanup 会清掉对方仍在使用的字体/图像缓存。回收由引用计数统一负责。

    // 相交区域换算到源画布像素
    const left = Math.max(rect.x, hit.bounds.x)
    const top = Math.max(rect.y, hit.bounds.y)
    const right = Math.min(rect.x + rect.w, hit.bounds.x + hit.bounds.w)
    const bottom = Math.min(rect.y + rect.h, hit.bounds.y + hit.bounds.h)
    const cropX = (left - hit.bounds.x) * RENDER_SCALE
    const cropY = (top - hit.bounds.y) * RENDER_SCALE
    const cropW = (right - left) * RENDER_SCALE
    const cropH = (bottom - top) * RENDER_SCALE
    if (cropW < 2 || cropH < 2) return null

    const cropped = document.createElement('canvas')
    cropped.width = Math.max(1, Math.round(cropW))
    cropped.height = Math.max(1, Math.round(cropH))
    const croppedContext = cropped.getContext('2d')
    if (!croppedContext) return null
    croppedContext.drawImage(
      source,
      cropX,
      cropY,
      cropW,
      cropH,
      0,
      0,
      cropped.width,
      cropped.height,
    )

    return downscale(cropped)
  } finally {
    releaseDocument(hit.props.pdfUrl)
  }
}

/** 长边超过 MAX_EDGE 时等比缩小，降低图片 token 成本。 */
function downscale(canvas: HTMLCanvasElement): string {
  const longest = Math.max(canvas.width, canvas.height)
  if (longest <= MAX_EDGE) return canvas.toDataURL('image/jpeg', JPEG_QUALITY)

  const ratio = MAX_EDGE / longest
  const target = document.createElement('canvas')
  target.width = Math.max(1, Math.round(canvas.width * ratio))
  target.height = Math.max(1, Math.round(canvas.height * ratio))
  const context = target.getContext('2d')
  if (!context) return canvas.toDataURL('image/jpeg', JPEG_QUALITY)
  context.imageSmoothingQuality = 'high'
  context.drawImage(canvas, 0, 0, target.width, target.height)
  return target.toDataURL('image/jpeg', JPEG_QUALITY)
}
