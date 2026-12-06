import { useEffect, useRef, useState } from 'react'
import {
  BaseBoxShapeUtil,
  HTMLContainer,
  T,
  type RecordProps,
  type TLShape,
} from 'tldraw'
import { openDocument, renderPage } from './pdfjs'

export const PDF_PAGE_TYPE = 'pdf-page' as const

declare module 'tldraw' {
  export interface TLGlobalShapePropsMap {
    [PDF_PAGE_TYPE]: {
      w: number
      h: number
      pdfUrl: string // 暂存 PDF 的 Blob URL
      pageNumber: number // 第几页
    }
  }
}

export type PdfPageShape = TLShape<typeof PDF_PAGE_TYPE>

// 内部组件：负责在进入视野时渲染 PDF
function PdfPageBody({ shape }: { shape: PdfPageShape }) {
  const [dataUrl, setDataUrl] = useState<string | null>(null)
  const containerRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    if (dataUrl) return // 已经渲染过了就跳过

    const element = containerRef.current
    if (!element) return

    // 使用 IntersectionObserver 监听是否进入视野
    const observer = new IntersectionObserver(
      async (entries) => {
        if (entries[0].isIntersecting) {
          observer.disconnect() // 一旦进入视野，停止监听，开始渲染

          try {
            // 异步加载 PDF 并渲染特定页
            const pdf = await openDocument({ url: shape.props.pdfUrl })
            const page = await pdf.getPage(Number(shape.props.pageNumber))

            // 设置较高的缩放倍率保证清晰度
            const viewport = page.getViewport({ scale: 1.5 })
            const canvas = document.createElement('canvas')
            canvas.width = viewport.width
            canvas.height = viewport.height

            await renderPage(page, canvas, viewport)
            setDataUrl(canvas.toDataURL('image/jpeg', 0.85))
          } catch (err) {
            console.error('PDF 页面渲染失败', err)
          }
        }
      },
      { rootMargin: '200px' } // 提前 200px 预加载，滑动更丝滑
    )

    observer.observe(element)
    return () => observer.disconnect()
  }, [shape.props.pdfUrl, shape.props.pageNumber, dataUrl])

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
          <div style={{ color: '#aaa', fontSize: '16px' }}>
            正在加载第 {shape.props.pageNumber} 页...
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
    return <PdfPageBody shape={shape} />
  }

  getIndicatorPath(shape: PdfPageShape) {
    const path = new Path2D()
    path.rect(0, 0, shape.props.w, shape.props.h)
    return path
  }

  // 👇 完美锁定 X 轴：在拖拽的瞬间强行覆盖引擎计算
  override onTranslate(_prev: PdfPageShape, next: PdfPageShape) {
    // 从 next 的形状元数据里拿到一开始锁定的 X 坐标
    const lockedX = next.meta?.lockedX as number | undefined

    // 如果之前没有记录过，那就把当前的 X 作为永久锁定值
    if (lockedX === undefined) {
      return {
        ...next,
        meta: { ...next.meta, lockedX: next.x },
      }
    }

    // 核心：如果引擎想改变 X，我们直接把它按死在原处
    if (next.x !== lockedX) {
      return {
        ...next,
        x: lockedX as number,
      }
    }

    return next
    }
}