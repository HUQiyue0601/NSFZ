/**
 * 对话卡片：白板上的可拖动浮层，承载"框选讲解 + 连续追问"的完整对话。
 *
 * 为什么不是 tldraw 的 shape：形状里要放 textarea，tldraw 的工具快捷键会抢键
 * （按 v 切工具、按 Delete 删形状），要在 shape 内完整屏蔽非常脆弱；这里做成
 * DOM 浮层，可拖动、可收起，输入天然可靠。代价是它不随画布缩放平移 —— 对
 * "一边看白板一边追问"反而是好事。
 */
import { memo, useEffect, useRef, useState } from 'react'
import Markdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import './ChatPanel.css'

export interface ChatToolStep {
  name: string
  phase: 'call' | 'result'
  preview?: string
}

export interface ChatMessage {
  id: string
  role: 'user' | 'assistant' | 'notice'
  text: string
  /** 用户消息附带的框选缩略图（data URL）。 */
  images?: string[]
  /** 思考过程（思考模式模型才有）。 */
  reasoning?: string
  /** 本轮的工具调用轨迹。 */
  tools?: ChatToolStep[]
  /** 输出被截断。 */
  truncated?: boolean
  /** 正在流式输出。 */
  streaming?: boolean
}

export interface ChatPanelProps {
  messages: ChatMessage[]
  /** 是否有进行中的一轮。 */
  busy: boolean
  /** 是否允许取消（前置阶段也可以取消）。 */
  canCancel: boolean
  /** 后端会话不可用时禁用输入（例如导入失败）。 */
  disabled?: boolean
  /** 输入框占位提示。 */
  placeholder?: string
  onSend: (text: string) => void
  onCancel: () => void
  onClose: () => void
}

const PANEL_WIDTH = 384
/** 收起态宽度，必须与 ChatPanel.css 里 .is-collapsed 的 232px 保持一致。 */
const COLLAPSED_WIDTH = 232
const EDGE = 12
/** 无论怎么拖/收起，至少留这么多像素在视口内，保证标题栏上的按钮永远点得到。 */
const MIN_VISIBLE = 96

function initialPosition() {
  return {
    x: Math.max(EDGE, window.innerWidth - PANEL_WIDTH - 200),
    y: EDGE + 4,
  }
}

export function ChatPanel({
  messages,
  busy,
  canCancel,
  disabled,
  placeholder,
  onSend,
  onCancel,
  onClose,
}: ChatPanelProps) {
  const [pos, setPos] = useState(initialPosition)
  const [collapsed, setCollapsed] = useState(false)
  const [draft, setDraft] = useState('')
  const panelRef = useRef<HTMLElement | null>(null)
  /** 拖动起点：指针位置与面板位置。 */
  const dragRef = useRef<{ px: number; py: number; x: number; y: number } | null>(null)
  const listRef = useRef<HTMLDivElement | null>(null)
  /** 用户是否贴着底部看。贴底时新消息自动滚到底，向上翻看时不打扰。 */
  const stickRef = useRef(true)
  const inputRef = useRef<HTMLTextAreaElement | null>(null)

  // 有新内容就滚到底（除非用户正在往回翻）
  useEffect(() => {
    const list = listRef.current
    if (!list || !stickRef.current) return
    list.scrollTop = list.scrollHeight
  }, [messages, collapsed])

  const onScroll = () => {
    const list = listRef.current
    if (!list) return
    stickRef.current = list.scrollHeight - list.scrollTop - list.clientHeight < 24
  }

  const onHeaderPointerDown = (event: React.PointerEvent<HTMLDivElement>) => {
    if (event.button !== 0) return
    // 别把按钮上的点击当成拖动
    if ((event.target as HTMLElement).closest('button')) return
    event.preventDefault()
    event.currentTarget.setPointerCapture(event.pointerId)
    dragRef.current = { px: event.clientX, py: event.clientY, x: pos.x, y: pos.y }
  }

  const onHeaderPointerMove = (event: React.PointerEvent<HTMLDivElement>) => {
    const start = dragRef.current
    if (!start) return
    // 收起/展开后宽度会变（384 / 232），边界必须按**实际**宽度算，
    // 否则展开态拖到最左再收起，整块会跑到视口左侧、连按钮都点不到。
    const width = panelRef.current?.getBoundingClientRect().width ?? PANEL_WIDTH
    const nextX = clamp(
      start.x + (event.clientX - start.px),
      EDGE - width + MIN_VISIBLE,
      window.innerWidth - MIN_VISIBLE,
    )
    const nextY = clamp(start.y + (event.clientY - start.py), EDGE, window.innerHeight - 48)
    setPos({ x: nextX, y: nextY })
  }

  const endDrag = (event: React.PointerEvent<HTMLDivElement>) => {
    if (!dragRef.current) return
    dragRef.current = null
    if (event.currentTarget.hasPointerCapture(event.pointerId)) {
      event.currentTarget.releasePointerCapture(event.pointerId)
    }
  }

  const submit = () => {
    const text = draft.trim()
    if (!text || busy || disabled) return
    setDraft('')
    stickRef.current = true
    onSend(text)
  }

  return (
    <section
      ref={panelRef}
      className={`chat-panel${collapsed ? ' is-collapsed' : ''}`}
      style={{ left: pos.x, top: pos.y, width: PANEL_WIDTH }}
      // 面板整体吃掉指针事件，避免拖拽/点选穿透到画布
      onPointerDown={(event) => event.stopPropagation()}
      onKeyDown={(event) => event.stopPropagation()}
    >
      <header
        className="chat-panel__header"
        onPointerDown={onHeaderPointerDown}
        onPointerMove={onHeaderPointerMove}
        onPointerUp={endDrag}
        onPointerCancel={endDrag}
      >
        <span className="chat-panel__title">讲解对话</span>
        {busy ? <span className="chat-panel__dot" title="正在处理" /> : null}
        <div className="chat-panel__actions">
          <button
            type="button"
            className="chat-panel__icon"
            title={collapsed ? '展开' : '收起'}
            onClick={() => {
              const next = !collapsed
              setCollapsed(next)
              const width = next ? COLLAPSED_WIDTH : PANEL_WIDTH
              setPos((p) => ({
                ...p,
                x: clamp(p.x, EDGE - width + MIN_VISIBLE, window.innerWidth - MIN_VISIBLE),
              }))
            }}
          >
            {collapsed ? '▴' : '▾'}
          </button>
          <button type="button" className="chat-panel__icon" title="关闭（可重新打开）" onClick={onClose}>
            ×
          </button>
        </div>
      </header>

      {collapsed ? (
        <div className="chat-panel__collapsed-hint">
          {busy ? '正在处理…' : messages.length > 0 ? `${messages.length} 条消息（已收起）` : '已收起'}
        </div>
      ) : (
        <>
          <div className="chat-panel__list" ref={listRef} onScroll={onScroll}>
            {messages.length === 0 ? (
              <p className="chat-panel__empty">
                在 PDF 上框选一块内容并写下需求，Agent 会讲解并（在适合时）生成动画。
                之后可以直接在这里追问，不必再框选。
              </p>
            ) : null}
            {messages.map((message) => (
              <ChatBubble key={message.id} message={message} />
            ))}
          </div>

          <div className="chat-panel__footer">
            <textarea
              ref={inputRef}
              className="chat-panel__input"
              rows={2}
              value={draft}
              placeholder={placeholder ?? (disabled ? '当前无可用后端会话' : '追问…（Enter 发送，Shift+Enter 换行）')}
              disabled={disabled}
              onChange={(event) => setDraft(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) {
                  event.preventDefault()
                  submit()
                }
              }}
            />
            <div className="chat-panel__footer-actions">
              {busy && canCancel ? (
                <button type="button" className="chat-panel__btn chat-panel__btn-ghost" onClick={onCancel}>
                  取消
                </button>
              ) : null}
              <button
                type="button"
                className="chat-panel__btn"
                onClick={submit}
                disabled={busy || disabled || draft.trim() === ''}
              >
                {busy ? '处理中…' : '发送'}
              </button>
            </div>
          </div>
        </>
      )}
    </section>
  )
}

const ChatBubble = memo(function ChatBubble({ message }: { message: ChatMessage }) {
  if (message.role === 'notice') {
    return <p className="chat-msg chat-msg--notice">{message.text}</p>
  }

  if (message.role === 'user') {
    return (
      <div className="chat-msg chat-msg--user">
        {message.images && message.images.length > 0 ? (
          <div className="chat-msg__thumbs">
            {message.images.map((src, index) => (
              <img key={index} src={src} alt={`框选 ${index + 1}`} />
            ))}
          </div>
        ) : null}
        <p className="chat-msg__text">{message.text}</p>
      </div>
    )
  }

  return (
    <div className="chat-msg chat-msg--assistant">
      {message.tools && message.tools.length > 0 ? (
        <details className="chat-msg__details">
          <summary>工具调用（{message.tools.length}）</summary>
          <ul>
            {message.tools.map((step, index) => (
              <li key={index}>
                <code>{step.name}</code>
                {step.phase === 'call' ? ' 调用中…' : step.preview ? ` → ${step.preview}` : ' 已返回'}
              </li>
            ))}
          </ul>
        </details>
      ) : null}

      {message.reasoning ? (
        <details className="chat-msg__details">
          <summary>思考过程</summary>
          <pre className="chat-msg__reasoning">{message.reasoning}</pre>
        </details>
      ) : null}

      {message.text ? (
        <div className="chat-msg__markdown">
          <Markdown remarkPlugins={[remarkGfm]}>{message.text}</Markdown>
        </div>
      ) : message.streaming ? (
        <p className="chat-msg__thinking">正在思考…</p>
      ) : null}

      {message.truncated ? (
        <p className="chat-msg__warn">本轮输出被截断（输出预算耗尽），回答可能不完整。</p>
      ) : null}
    </div>
  )
})

function clamp(value: number, min: number, max: number): number {
  if (max < min) return min
  return Math.min(Math.max(value, min), max)
}
