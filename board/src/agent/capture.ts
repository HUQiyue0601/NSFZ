/**
 * 框选区域截图。
 *
 * board 的 PDF 页是 canvas 位图，没有文本层，所以"框选文字"实际拿不到文字。
 * 这里把与框选矩形相交的 PDF 页重新渲染一遍并裁出相交区域，作为多模态图片
 * 随需求一起发给 Agent —— 让 Agent 至少能"看见"用户选了什么。
 *
 * ⚠️ 两份坐标系的换算必须与 PdfPageShape 的显示方式完全一致：
 * shape 的 props.w/h 决定页面在画布上的框，页面位图以 `object-fit: contain`
 * 铺在这个框里（纵横比不一致时四周留白）。所以这里也按 contain 的方式把页
 * 画进一个 `props.w/h × RENDER_SCALE` 的画布，再按同样的比例裁剪 —— 否则
 * 页面纵横比与第 1 页不一致时，裁出来的区域会整体偏移、且纵向被拉伸。
 *
 * PDF 文档地址不来自 shape：持久化之后 shape 只留 `meta.bookKey`，
 * URL 由 persist.ts 按指纹从 IndexedDB 现取（blob URL 刷新即失效，
 * 写进 store 还会跨标签页互相覆盖）。shape 里的 `pdfUrl` 是废弃字段，
 * 升级前的快照里存的是上一次页面生命周期创建的地址，必然已失效 ——
 * 所以这里不认它，和 PdfPageShape 保持一致。
 */
import type { Editor, TLShapeId } from 'tldraw'
import { acquireDocument, releaseDocument, renderPage } from '../pdfjs'
import { getPdfUrl } from '../persist'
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
  /** 废弃字段：持久化之后恒为空，且旧快照里的值必然失效，不再使用。 */
  pdfUrl?: string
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
    // 阈值跟着框选尺寸走：原来固定 1 页单位，只是"擦到边"也会算一页，
    // 结果是一张几像素宽的碎片图随需求发出去，反而干扰模型。
    const minOverlap = Math.max(2, Math.min(rect.w, rect.h) * 0.02)
    if (overlapX < minOverlap || overlapY < minOverlap) continue

    const props = shape.props as unknown as PdfPageProps
    const meta = shape.meta as { bookKey?: unknown } | undefined
    const bookKey = typeof meta?.bookKey === 'string' && meta.bookKey ? meta.bookKey : null
    // 没有书籍指纹就拿不到文档（旧版 pdfUrl 不认，见文件头）
    if (!bookKey) continue

    hits.push({
      shapeId: shape.id,
      props,
      bounds: { x: bounds.minX, y: bounds.minY, w: bounds.width, h: bounds.height },
      bookKey,
    })
  }
  hits.sort((a, b) => a.props.pageNumber - b.props.pageNumber)
  return hits
}

/**
 * 框选区域属于哪本书。
 *
 * 框选跨了多本书时返回 null：一份讲解动画只能对应一本书的会话，
 * 硬取第一本会让 Agent 拿错上下文。调用方（App.handleSubmit）目前保留原来的
 * 对话目标 —— 白板一次只放一本书，"跨书"实际只会出现在框选不含 PDF 页的场景。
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

/** 取这一页对应的 PDF 文档地址；取不到返回 null（调用方按"本地没有"处理）。 */
async function resolvePageUrl(hit: PageHit): Promise<string | null> {
  if (!hit.bookKey) return null
  try {
    return await getPdfUrl(hit.bookKey)
  } catch (error) {
    // IndexedDB 不可用（隐私模式/被禁用）时不该把整页判成"渲染失败"
    console.warn('[capture] 读取本地 PDF 缓存失败', error)
    return null
  }
}

async function renderHit(hit: PageHit, rect: SelectedRect): Promise<string | null> {
  const url = await resolvePageUrl(hit)
  if (!url) {
    // PDF 已被浏览器驱逐 / 换过浏览器：页面 shape 那边会显示"请重新导入"，
    // 这里也没法再造出图来。
    console.warn('[capture] 本地没有这本书的 PDF，无法截图', hit.bookKey)
    return null
  }

  // 与页面 shape 共用同一个 PDFDocumentProxy（见 pdfjs.ts 的引用计数）
  const { doc } = await acquireDocument(url)
  try {
    const page = await doc.getPage(Number(hit.props.pageNumber))

    const unscaled = page.getViewport({ scale: 1 })
    // 页面按 shape 宽度等比放大，再乘 RENDER_SCALE —— 与 PdfPageShape 里的 1.5 对齐
    const fitScale = hit.bounds.w / unscaled.width
    const pageViewport = page.getViewport({ scale: fitScale * RENDER_SCALE })

    const pageCanvas = document.createElement('canvas')
    pageCanvas.width = Math.max(1, Math.round(pageViewport.width))
    pageCanvas.height = Math.max(1, Math.round(pageViewport.height))
    await renderPage(page, pageCanvas, pageViewport)
    // ⚠️ 不调 page.cleanup()：同一页可能正被页面 shape 并发渲染，
    // cleanup 会清掉对方仍在使用的字体/图像缓存。回收由引用计数统一负责。

    // 目标画布 = shape 框 × RENDER_SCALE。页面按 contain 放进去，
    // 与 <img style="objectFit: contain"> 的显示方式逐像素对应。
    const targetW = Math.max(1, Math.round(hit.bounds.w * RENDER_SCALE))
    const targetH = Math.max(1, Math.round(hit.bounds.h * RENDER_SCALE))
    const source = document.createElement('canvas')
    source.width = targetW
    source.height = targetH
    const sourceContext = source.getContext('2d')
    if (!sourceContext) return null
    // 与 PdfPageShape 的容器底色一致：混纵横比页四周的留白在屏幕上就是这个颜色
    sourceContext.fillStyle = '#f5f5f5'
    sourceContext.fillRect(0, 0, targetW, targetH)
    const contain = Math.min(targetW / pageCanvas.width, targetH / pageCanvas.height)
    const drawW = pageCanvas.width * contain
    const drawH = pageCanvas.height * contain
    sourceContext.imageSmoothingQuality = 'high'
    sourceContext.drawImage(
      pageCanvas,
      (targetW - drawW) / 2,
      (targetH - drawH) / 2,
      drawW,
      drawH,
    )

    // 相交区域换算到源画布像素（此时 1 页单位 = RENDER_SCALE 像素）
    const left = Math.max(rect.x, hit.bounds.x)
    const top = Math.max(rect.y, hit.bounds.y)
    const right = Math.min(rect.x + rect.w, hit.bounds.x + hit.bounds.w)
    const bottom = Math.min(rect.y + rect.h, hit.bounds.y + hit.bounds.h)
    const cropX = (left - hit.bounds.x) * RENDER_SCALE
    const cropY = (top - hit.bounds.y) * RENDER_SCALE
    const cropW = (right - left) * RENDER_SCALE
    const cropH = (bottom - top) * RENDER_SCALE
    if (cropW < 2 || cropH < 2) return null

    if (import.meta.env.DEV) {
      // 排查"截图区域对不上"时，这三组数字就是全部依据：
      // rect/bounds 是页坐标，source 是合成画布像素，crop 是最终裁剪窗口。
      console.info('[capture] 裁剪参数', {
        page: hit.props.pageNumber,
        rect,
        bounds: hit.bounds,
        source: { w: targetW, h: targetH },
        pageCanvas: { w: pageCanvas.width, h: pageCanvas.height },
        crop: { x: cropX, y: cropY, w: cropW, h: cropH },
      })
    }

    const cropped = document.createElement('canvas')
    cropped.width = Math.max(1, Math.round(cropW))
    cropped.height = Math.max(1, Math.round(cropH))
    const croppedContext = cropped.getContext('2d')
    if (!croppedContext) return null
    croppedContext.fillStyle = '#ffffff'
    croppedContext.fillRect(0, 0, cropped.width, cropped.height)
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
    releaseDocument(url)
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