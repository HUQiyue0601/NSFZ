import { useCallback, useRef, useState } from 'react'
import {
  BaseBoxShapeUtil,
  HTMLContainer,
  T,
  useEditor,
  type RecordProps,
  type TLShape,
} from 'tldraw'
import './AnimationCardShape.css'

export const ANIMATION_CARD_TYPE = 'animation-card' as const

// 增强 tldraw 本身而不是内部的 @tldraw/tlschema：后者不是本项目的直接依赖，
// 它能不能被解析出来取决于包管理器的提升策略（pnpm 严格布局下就解析不到，
// 增强会静默失效，自定义 shape 的类型全部退化成 unknown）。
declare module 'tldraw' {
  interface TLGlobalShapePropsMap {
    'animation-card': {
      w: number
      h: number
      /** 旧字段：单段动画。保留它是为了兼容已存在的卡片。 */
      animationUrl: string
      /** 片段链：按顺序连续播放，段与段首末帧相接。 */
      clips: string[]
      explanation: string
      sourceText: string
    }
  }
}

export type AnimationCardShape = TLShape<'animation-card'>

/** 优先用片段链；没有链时退回单段字段。 */
function playlistOf(props: AnimationCardShape['props']): string[] {
  if (props.clips.length > 0) return props.clips
  return props.animationUrl ? [props.animationUrl] : []
}

function AnimationCardBody({ shape }: { shape: AnimationCardShape }) {
  const editor = useEditor()
  const { explanation, sourceText } = shape.props
  const playlist = playlistOf(shape.props)

  const [index, setIndex] = useState(0)
  const [failed, setFailed] = useState(false)
  /** 已经加载失败的片段下标；全部失败时停止轮转，避免无限空转。 */
  const brokenRef = useRef<Set<number>>(new Set())

  /** 推进到下一个还没坏的片段；一个都没有时返回 -1。 */
  const nextPlayable = useCallback(
    (from: number): number => {
      const total = Math.max(playlist.length, 1)
      for (let step = 1; step <= total; step += 1) {
        const candidate = (from + step) % total
        if (!brokenRef.current.has(candidate)) return candidate
      }
      return -1
    },
    [playlist.length],
  )

  const advance = useCallback(() => {
    setIndex((current) => {
      const next = nextPlayable(current)
      // 全部片段都坏了：停在原地，由 onError 收敛为 failed
      return next < 0 ? current : next
    })
  }, [nextPlayable])

  // 如果被打上隐藏标记，直接不渲染（视觉消失）
  if (shape.meta?.isHidden) {
    return null
  }

  // 点击关闭：打上隐藏标记，并移到无限远处
  const handleClose = (e: React.MouseEvent) => {
    e.stopPropagation()
    editor.updateShape({
      id: shape.id,
      type: 'animation-card',
      meta: { ...shape.meta, isHidden: true },
      x: -99999,
      y: -99999,
    })
  }

  const currentUrl = playlist[index] ?? ''
  const showVideo = !failed && currentUrl !== ''

  return (
    <HTMLContainer className="ac-card" style={{ position: 'relative' }}>
      <button
        onClick={handleClose}
        onPointerDown={(e) => e.stopPropagation()}
        className="ac-close"
        title="关闭卡片"
      >
        ×
      </button>

      <div className="ac-handle">
        拖这里移动卡片
        {playlist.length > 1 ? (
          <span className="ac-segments">
            第 {index + 1} / {playlist.length} 段
          </span>
        ) : null}
      </div>

      <div className="ac-stage" onPointerDown={(event) => event.stopPropagation()}>
        {showVideo ? (
          <video
            // key 强制换段时重建 <video>，autoPlay 才能可靠生效
            key={`${index}-${currentUrl}`}
            className="ac-video"
            src={currentUrl}
            autoPlay
            muted
            playsInline
            // 单段链没有"下一段"可切，靠 loop 循环；多段链靠 onEnded 顺序推进
            loop={playlist.length === 1}
            onEnded={advance}
            onError={() => {
              const broken = new Set(brokenRef.current)
              broken.add(index)
              brokenRef.current = broken
              if (broken.size >= playlist.length) {
                setFailed(true)
                return
              }
              if (playlist.length > 1) advance()
            }}
          />
        ) : (
          <div className="ac-fallback">
            <span>动画地址无法播放</span>
            {failed ? (
              <button
                type="button"
                className="ac-retry"
                onPointerDown={(event) => event.stopPropagation()}
                onClick={(event) => {
                  event.stopPropagation()
                  // 清掉失败记录后重挂 <video>，给网络抖动导致的失败一次机会
                  brokenRef.current = new Set()
                  setIndex(0)
                  setFailed(false)
                }}
              >
                重试
              </button>
            ) : null}
          </div>
        )}
      </div>

      <div className="ac-copy" onPointerDown={(event) => event.stopPropagation()}>
        <div className="ac-explanation">{explanation}</div>
        {sourceText ? <div className="ac-source">需求：{sourceText}</div> : null}
      </div>
    </HTMLContainer>
  )
}

export class AnimationCardShapeUtil extends BaseBoxShapeUtil<AnimationCardShape> {
  static override type = ANIMATION_CARD_TYPE

  static override props: RecordProps<AnimationCardShape> = {
    w: T.number,
    h: T.number,
    animationUrl: T.string,
    clips: T.arrayOf(T.string),
    explanation: T.string,
    sourceText: T.string,
  }

  getDefaultProps(): AnimationCardShape['props'] {
    return {
      w: 360,
      h: 320,
      animationUrl: '',
      clips: [],
      explanation: '',
      sourceText: '',
    }
  }

  component(shape: AnimationCardShape) {
    // 片段链变化（卡片被复用/更新）时整体重建内部组件：
    // 用 key 重挂载而不是 effect 里 setState —— 后者会先渲染一帧旧状态，
    // 表现为片段变短时闪一帧"动画地址无法播放"。
    const playlist = playlistOf(shape.props)
    return <AnimationCardBody key={playlist.join('|')} shape={shape} />
  }

  getIndicatorPath(shape: AnimationCardShape) {
    const path = new Path2D()
    path.rect(0, 0, shape.props.w, shape.props.h)
    return path
  }
}
