/**
 * 框选区域截图。
 *
 * board 的 PDF 页是 canvas 位图，没有文本层，所以"框选文字"实际拿不到文字。
 * 这里把与框选矩形相交的 PDF 页重新渲染一遍并裁出相交区域，作为多模态图片
 * 随需求一起发给 Agent —— 让 Agent 至少能"看见"用户选了什么。
 */
import type { Editor, TLShapeId } from 'tldraw'
import { openDocument, renderPage, type PDFDocumentProxy } from '../pdfjs'
import type { CapturedImage, SelectedRect } from './port'

/** 输出图片长边上限，控制 token 成本。 */
const MAX_EDGE = 1600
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

/** 同一个 Blob URL 的 PDF 只解析一次。 */
const documentCache = new Map<string, Promise<PDFDocumentProxy>>()

function loadDocument(url: string): Promise<PDFDocumentProxy> {
  const cached = documentCache.get(url)
  if (cached) return cached
  const pending = openDocument({ url })
  documentCache.set(url, pending)
  pending.catch(() => documentCache.delete(url))
  return pending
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
 * 框选区域属于哪本书。取相交 PDF 页里第一个带 bookKey 的 shape。
 * 框选不含任何 PDF 页时返回 null（走临时会话）。
 */
export function resolveBookKey(editor: Editor, rect: SelectedRect): string | null {
  for (const hit of findPageHits(editor, rect)) {
    if (hit.bookKey) return hit.bookKey
  }
  return null
}

/** 截取框选区域。框选不含 PDF 页时返回空数组。 */
export async function captureSelection(
  editor: Editor,
  rect: SelectedRect,
): Promise<CapturedImage[]> {
  const hits = findPageHits(editor, rect).slice(0, MAX_IMAGES)
  const images: CapturedImage[] = []

  for (const hit of hits) {
    try {
      const dataUrl = await renderHit(hit, rect)
      if (dataUrl) {
        images.push({ dataUrl, label: `第 ${hit.props.pageNumber} 页的框选区域` })
      }
    } catch (error) {
      // 单页失败不影响其余页
      console.warn('[capture] 页面截图失败', hit.props.pageNumber, error)
    }
  }

  return images
}

async function renderHit(hit: PageHit, rect: SelectedRect): Promise<string | null> {
  const pdf = await loadDocument(hit.props.pdfUrl)
  const page = await pdf.getPage(hit.props.pageNumber)

  const unscaled = page.getViewport({ scale: 1 })
  // shape 的宽高就是页面按 baseWidth 等比缩放的结果，没有留白，所以页面与 shape 一一对应
  const fitScale = hit.props.w / unscaled.width
  const viewport = page.getViewport({ scale: fitScale * RENDER_SCALE })

  const source = document.createElement('canvas')
  source.width = Math.max(1, Math.round(viewport.width))
  source.height = Math.max(1, Math.round(viewport.height))
  await renderPage(page, source, viewport)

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
