/**
 * 画布竖向滚动条：贴在视口右边缘，拖动 = 上下平移白板。
 *
 * 为什么不是浏览器的滚动条：tldraw 的画布是无限大的，页面本身 `overflow: hidden`
 * （见 index.css），没有可滚动的文档高度。所以这里自己画一条，把"滚动"映射到
 * 相机（camera）的 y 位移上 —— 拖动时只改 y、保持缩放不变。
 *
 * 度量口径：
 * - **滚动范围**取 PDF 页形状的纵向包围盒（`pdf-page`），而不是 `getCurrentPageBounds()`。
 *   后者会把动画卡片也算进去，而卡片被关闭时会被移到 y = -99999
 *   （见 AnimationCardShape.tsx 的 handleClose），一旦算进来滚动条就彻底失真。
 * - 没有 PDF 时退回"全部未隐藏形状"，这样在空白板上拖图片也能用。
 * - 内容比视口矮时整条不渲染。
 */
import { useCallback, useRef, useState } from 'react'
import { useEditor, useValue } from 'tldraw'
import type { Editor } from 'tldraw'
import './CanvasScrollbar.css'

/** 轨道上下留白（像素）。 */
const TRACK_INSET = 14
/** 滑块最小高度（像素），避免内容极长时滑块细到抓不住。 */
const MIN_THUMB = 36

interface Region {
  minY: number
  height: number
}

/** 需要被"滚动"的内容纵向范围。 */
function contentRegion(editor: Editor): Region | null {
  const shapes = editor
    .getCurrentPageShapes()
    .filter((shape) => !(shape.meta as { isHidden?: unknown } | undefined)?.isHidden)
  const pdfPages = shapes.filter((shape) => shape.type === 'pdf-page')
  const use = pdfPages.length > 0 ? pdfPages : shapes
  if (use.length === 0) return null

  let minY = Number.POSITIVE_INFINITY
  let maxY = Number.NEGATIVE_INFINITY
  for (const shape of use) {
    const bounds = editor.getShapePageBounds(shape.id)
    if (!bounds) continue
    if (bounds.minY < minY) minY = bounds.minY
    if (bounds.maxY > maxY) maxY = bounds.maxY
  }
  if (!Number.isFinite(minY) || !Number.isFinite(maxY) || maxY <= minY) return null
  return { minY, height: maxY - minY }
}

interface Metrics {
  track: number
  thumbHeight: number
  thumbTop: number
  /** 可滚动的页面距离（内容高度 − 视口高度）。 */
  range: number
  regionMinY: number
  viewportHeight: number
  viewportTop: number
}

export function CanvasScrollbar() {
  const editor = useEditor()
  const [dragging, setDragging] = useState(false)
  /** 拖拽起点：指针的 clientY 与当时的滑块顶部。 */
  const dragRef = useRef<{ pointerY: number; thumbTop: number } | null>(null)

  const metrics = useValue<Metrics | null>(
    'canvas-scrollbar',
    () => {
      const viewport = editor.getViewportPageBounds()
      const region = contentRegion(editor)
      const track = editor.getViewportScreenBounds().h - TRACK_INSET * 2
      if (!region || track <= MIN_THUMB) return null
      // 内容没比视口高（含浮点误差）就不显示
      if (region.height <= viewport.h + 1) return null

      const range = region.height - viewport.h
      const offset = clamp(viewport.minY - region.minY, 0, range)
      const thumbHeight = Math.max(MIN_THUMB, track * (viewport.h / region.height))
      const thumbTop = (offset / range) * (track - thumbHeight)
      return {
        track,
        thumbHeight,
        thumbTop,
        range,
        regionMinY: region.minY,
        viewportHeight: viewport.h,
        viewportTop: viewport.minY,
      }
    },
    [editor],
  )

  /** 把滑块位置换算成相机 y 位移，保持缩放不变。 */
  const scrollTo = useCallback(
    (thumbTop: number, m: Metrics) => {
      const travel = m.track - m.thumbHeight
      if (travel <= 0) return
      const targetTop = m.regionMinY + (clamp(thumbTop, 0, travel) / travel) * m.range
      const currentTop = editor.getViewportPageBounds().minY
      const delta = targetTop - currentTop
      if (Math.abs(delta) < 0.01) return
      const camera = editor.getCamera()
      // ⚠️ 方向：tldraw 的 camera 是**加到**页坐标上的
      // （pageToScreen = (page + camera) * z + screenBounds），
      // 所以 viewport 顶边 = -camera.y —— camera.y 变大，画面反而往上走。
      // 这里必须减 delta；加 delta 会让拖拽方向与位移相反，撞到文档顶端后
      // offset 被 clamp 成 0，滑块就"跳到顶端不动"。
      editor.setCamera({ x: camera.x, y: camera.y - delta, z: camera.z })
    },
    [editor],
  )

  if (!metrics) return null

  const onPointerDown = (event: React.PointerEvent<HTMLDivElement>) => {
    if (event.button !== 0) return
    event.preventDefault()
    event.stopPropagation()
    event.currentTarget.setPointerCapture(event.pointerId)
    dragRef.current = { pointerY: event.clientY, thumbTop: metrics.thumbTop }
    setDragging(true)
  }

  const onPointerMove = (event: React.PointerEvent<HTMLDivElement>) => {
    const start = dragRef.current
    if (!start) return
    event.preventDefault()
    event.stopPropagation()
    scrollTo(start.thumbTop + (event.clientY - start.pointerY), metrics)
  }

  const endDrag = (event: React.PointerEvent<HTMLDivElement>) => {
    if (!dragRef.current) return
    dragRef.current = null
    setDragging(false)
    if (event.currentTarget.hasPointerCapture(event.pointerId)) {
      event.currentTarget.releasePointerCapture(event.pointerId)
    }
  }

  /** 点击轨道空白处翻一屏（与浏览器滚动条一致的手感）。 */
  const onTrackClick = (event: React.MouseEvent<HTMLDivElement>) => {
    if (event.target !== event.currentTarget) return
    const rect = event.currentTarget.getBoundingClientRect()
    const y = event.clientY - rect.top
    if (y < metrics.thumbTop) {
      scrollTo(metrics.thumbTop - metrics.track * 0.9, metrics)
    } else if (y > metrics.thumbTop + metrics.thumbHeight) {
      scrollTo(metrics.thumbTop + metrics.track * 0.9, metrics)
    }
  }

  return (
    <div className="canvas-scrollbar" onPointerDown={(event) => event.stopPropagation()}>
      <div className="canvas-scrollbar__track" onClick={onTrackClick}>
        <div
          className={`canvas-scrollbar__thumb${dragging ? ' is-dragging' : ''}`}
          style={{ height: metrics.thumbHeight, top: metrics.thumbTop }}
          onPointerDown={onPointerDown}
          onPointerMove={onPointerMove}
          onPointerUp={endDrag}
          onPointerCancel={endDrag}
          role="scrollbar"
          aria-orientation="vertical"
          aria-valuemin={0}
          aria-valuemax={100}
          aria-valuenow={
            metrics.range > 0
              ? Math.round(
                  (clamp(metrics.viewportTop - metrics.regionMinY, 0, metrics.range) /
                    metrics.range) *
                    100,
                )
              : 0
          }
        />
      </div>
    </div>
  )
}

function clamp(value: number, min: number, max: number): number {
  return Math.min(Math.max(value, min), max)
}
