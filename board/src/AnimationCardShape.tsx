import { useCallback, useEffect, useState } from 'react'
import {
  BaseBoxShapeUtil,
  HTMLContainer,
  T,
  useEditor,
  type RecordProps,
  type TLShape,
  type TLShapeId,
} from 'tldraw'
import './AnimationCardShape.css'

export const ANIMATION_CARD_TYPE = 'animation-card' as const

declare module '@tldraw/tlschema' {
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

declare module '@tldraw/editor' {
  interface Editor {
    zoomToShape(shapeId: TLShapeId): void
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

  // 片段链变化（卡片被复用/更新）时从头播放
  const playlistKey = playlist.join('|')
  useEffect(() => {
    setIndex(0)
    setFailed(false)
  }, [playlistKey])

  const advance = useCallback(() => {
    setIndex((current) => (current + 1) % Math.max(playlist.length, 1))
  }, [playlist.length])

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
            onEnded={advance}
            onError={() => {
              if (playlist.length > 1) advance()
              else setFailed(true)
            }}
          />
        ) : (
          <div className="ac-fallback">动画地址无法播放</div>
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
    return <AnimationCardBody shape={shape} />
  }

  getIndicatorPath(shape: AnimationCardShape) {
    const path = new Path2D()
    path.rect(0, 0, shape.props.w, shape.props.h)
    return path
  }
}
