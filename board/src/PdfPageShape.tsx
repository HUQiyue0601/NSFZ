import { useEffect, useRef, useState } from 'react'
import {
  BaseBoxShapeUtil,
  HTMLContainer,
  T,
  type RecordProps,
  type TLShape,
} from 'tldraw'
import { acquireDocument, releaseDocument, renderPage } from './pdfjs'
import { getPdfUrl } from './persist'

export const PDF_PAGE_TYPE = 'pdf-page' as const

declare module 'tldraw' {
  export interface TLGlobalShapePropsMap {
    [PDF_PAGE_TYPE]: {
      w: number
      h: number
      /** 已废弃：早期版本把 blob URL 存在这里，刷新后必然失效。现在走 meta.bookKey。 */
      pdfUrl: string
      pageNumber: number // 第几页
    }
  }
}

export type PdfPageShape = TLShape<typeof PDF_PAGE_TYPE>

type RenderState = 'loading' | 'ready' | 'error' | 'missing'

/** 这本书的指纹；URL 由 persist.ts 按指纹取出，不再写进 shape。 */
function bookKeyOf(shape: PdfPageShape): string {
  const meta = shape.meta as { bookKey?: unknown } | undefined
  return typeof meta?.bookKey === 'string' ? meta.bookKey : ''
}

// 内部组件：负责在进入视野时渲染 PDF
function PdfPageBody({ shape }: { shape: PdfPageShape }) {
  const [dataUrl, setDataUrl] = useState<string | null>(null)
  const [state, setState] = useState<RenderState>('loading')
  const containerRef = useRef<HTMLDivElement>(null)
  const bookKey = bookKeyOf(shape)

  useEffect(() => {
    const element = containerRef.current
    if (!element) return

    let cancelled = false
    let acquiredUrl: string | null = null
    let rendered = false

    // 使用 IntersectionObserver 监听是否进入视野
    const observer = new IntersectionObserver(
      async (entries) => {
        if (!entries[0].isIntersecting) return
        observer.disconnect() // 一旦进入视野，停止监听，开始渲染

        try {
          // 刷新后本地可能没有这份 PDF（换浏览器、清过站点数据、被浏览器驱逐）
          const url = await getPdfUrl(bookKey)
          if (!url) {
            if (!cancelled) setState('missing')
            return
          }
          // 同一份 PDF 的所有页面共用一个 PDFDocumentProxy（见 pdfjs.ts 的引用计数）
          const { doc } = await acquireDocument(url)
          acquiredUrl = url
          if (cancelled) {
            // 卸载/换页发生在 await 期间：cleanup 早就跑完了（那时 acquiredUrl 还是
            // null，它不会 release），这里必须自己还回去。否则整份 PDFDocumentProxy
            // + worker + 字体/图像缓存永远不归零 —— 一本几百页的书会被钉在标签页上
            // 直到关闭；换书时删掉一张仍在加载的页面就足以触发。
            releaseDocument(url)
            acquiredUrl = null
            return
          }
          const page = await doc.getPage(Number(shape.props.pageNumber))

          // 设置较高的缩放倍率保证清晰度
          const viewport = page.getViewport({ scale: 1.5 })
          const canvas = document.createElement('canvas')
          canvas.width = viewport.width
          canvas.height = viewport.height

          await renderPage(page, canvas, viewport)
          // ⚠️ 这里不能调 page.cleanup()：同一份文档的其它页面 shape 与框选截图
          // 可能正在并发渲染这一页，cleanup 会把别人用着的字体/图像缓存一起清掉。
          // 内存由 pdfjs.ts 的引用计数在最后一个使用者释放时统一回收。
          if (cancelled) return
          rendered = true
          setDataUrl(canvas.toDataURL('image/jpeg', 0.85))
          setState('ready')
        } catch (err) {
          console.error('PDF 页面渲染失败', err)
          if (!cancelled) setState('error')
        }
      },
      { rootMargin: '200px' } // 提前 200px 预加载，滑动更丝滑
    )

    observer.observe(element)
    return () => {
      cancelled = true
      observer.disconnect()
      if (acquiredUrl) releaseDocument(acquiredUrl)
      // 卸载时释放已渲染的位图：300 页的 PDF 全部留着约 75MB。
      // 用微任务延后，避免在同一轮渲染里 setState 触发额外重排。
      if (rendered) {
        queueMicrotask(() => setDataUrl(null))
      }
    }
  }, [bookKey, shape.props.pageNumber])

  return (
    // 👇 换成普通的 HTMLContainer，不传 ref
    <HTMLContainer
      style={{
        width: shape.props.w,
        height: shape.props.h,
        backgroundColor: '#f5f5f5',
        boxShadow: '0 4px 12px rgba(0,0,0,0.1)',
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'center',
        position: 'relative',
      }}
    >
      {/* 👇 里面套一个 div 接收 ref，撑满整个容器 */}
      <div
        ref={containerRef}
        style={{
          width: '100%',
          height: '100%',
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'center',
        }}
      >
        {dataUrl ? (
          <img
            src={dataUrl}
            style={{ width: '100%', height: '100%', objectFit: 'contain', display: 'block' }}
            draggable={false}
          />
        ) : (
          <div style={{ color: '#aaa', fontSize: '16px', padding: '0 24px', textAlign: 'center' }}>
            {state === 'error'
              ? `第 ${shape.props.pageNumber} 页渲染失败`
              : state === 'missing'
                ? `本地没有这本书的 PDF，请重新导入（第 ${shape.props.pageNumber} 页）`
                : `正在加载第 ${shape.props.pageNumber} 页...`}
          </div>
        )}
      </div>

      {/* 页码标签保持不变 */}
      <div
        style={{
          position: 'absolute',
          top: 10,
          left: 10,
          background: 'rgba(0,0,0,0.5)',
          color: '#fff',
          padding: '2px 8px',
          borderRadius: 10,
          fontSize: 12,
          pointerEvents: 'none',
        }}
      >
        第 {shape.props.pageNumber} 页
      </div>
    </HTMLContainer>
  )
}

export class PdfPageShapeUtil extends BaseBoxShapeUtil<PdfPageShape> {
  static override type = PDF_PAGE_TYPE

  static override props: RecordProps<PdfPageShape> = {
    w: T.number,
    h: T.number,
    pdfUrl: T.string,
    pageNumber: T.number,
  }

  getDefaultProps(): PdfPageShape['props'] {
    return { w: 800, h: 1000, pdfUrl: '', pageNumber: 1 }
  }

  component(shape: PdfPageShape) {
    // 换页或换书时重建内部组件，渲染状态随之重置
    return <PdfPageBody key={`${bookKeyOf(shape)}:${shape.props.pageNumber}`} shape={shape} />
  }

  getIndicatorPath(shape: PdfPageShape) {
    const path = new Path2D()
    path.rect(0, 0, shape.props.w, shape.props.h)
    return path
  }

  // 锁定 X 轴：只允许上下移动。锁定值取拖拽**前**的 x，
  // 否则第一次拖拽会把"移动后的 x"当成锁定值，等于放行了第一次横向移动。
  override onTranslate(prev: PdfPageShape, next: PdfPageShape) {
    const lockedX = (prev.meta?.lockedX as number | undefined) ?? prev.x
    return {
      ...next,
      x: lockedX,
      meta: { ...next.meta, lockedX },
    }
  }
}
