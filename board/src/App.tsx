import { useCallback, useEffect, useRef, useState } from 'react'
import {
  Tldraw,
  createShapeId,
  AssetRecordType,
  type Editor,
  type TLEventInfo,
  type TLShapeId,
} from 'tldraw'
import 'tldraw/tldraw.css'
import './App.css'
import { AnimationCardShapeUtil } from './AnimationCardShape'
import { CanvasScrollbar } from './CanvasScrollbar'
import { ChatPanel, type ChatMessage } from './ChatPanel'
import { PdfPageShapeUtil } from './PdfPageShape' // 👈 引入懒加载 Shape
import { HistoryPanel, type HistoryItem } from './HistoryPanel'
import {
  disposeAgentPort,
  getAgentPort,
  type CapturedImage,
  type ClipChain,
  type ProgressEvent,
  type SelectedRect,
  type SelectionSubmission,
} from './agent'
import { captureSelection, resolveBookKey } from './agent/capture'
import { SelectionInputDialog } from './SelectionInputDialog'

import { loadDocument } from './pdfjs'
import { forgetPdf, loadUiState, savePdf, saveUiState, setPdfFromFile } from './persist'

// 👇 注册新 Shape
const shapeUtils = [AnimationCardShapeUtil, PdfPageShapeUtil]

/**
 * 注入到 tldraw 内部的前景 UI（只有在这里才能用 useEditor 拿到画布实例）。
 * 必须是模块级常量：内联对象每次渲染都换引用，会让 tldraw 整棵 UI 重挂。
 */
const uiComponents = { InFrontOfTheCanvas: CanvasScrollbar }

interface ScreenRect {
  x: number
  y: number
  w: number
  h: number
}

/** 动画卡片的固定尺寸与它与框选区域的间距。 */
const CARD_WIDTH = 400
const CARD_HEIGHT = 340
const CARD_GAP = 24

interface DialogState {
  selectedRect: SelectedRect
  anchor: { x: number; y: number }
}

/**
 * 生成一个本地唯一 id。
 *
 * 不能直接用 `crypto.randomUUID()`：它只在安全上下文（https 或 localhost）存在，
 * 用 `http://<局域网IP>:5173` 打开时是 undefined，会直接在对话流程里抛 TypeError。
 */
function uid(): string {
  const cryptoObj = globalThis.crypto
  if (cryptoObj && typeof cryptoObj.randomUUID === 'function') return cryptoObj.randomUUID()
  return `id-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`
}

/** 画布上是否还有属于这本书的 PDF 页（换书释放 URL 前的检查）。 */
function hasPagesOf(editor: Editor, bookKey: string): boolean {
  for (const page of editor.getPages()) {
    for (const shapeId of editor.getPageShapeIds(page.id)) {
      const shape = editor.getShape(shapeId)
      if (!shape || shape.type !== 'pdf-page') continue
      if ((shape.meta as { bookKey?: unknown } | undefined)?.bookKey === bookKey) return true
    }
  }
  return false
}

/** 书籍指纹：同一份文件重复导入时应复用同一个后端会话。 */
function bookFingerprint(file: File): string {
  return `${file.name}:${file.size}:${file.lastModified}`
}

/** tldraw 快照的键；改名等于丢掉所有历史画板。 */
const BOARD_PERSIST_KEY = 'nsfz-board'


function requirementPreview(userRequirement: string): string {
  const text = userRequirement.trim()
  return text.length > 0 ? text : '（未填写需求）'
}

export default function App() {
  const editorRef = useRef<Editor | null>(null)
  const fileInputRef = useRef<HTMLInputElement>(null)
  const selectingRef = useRef(false)
  const abortRef = useRef<AbortController | null>(null)
  const disposeTimerRef = useRef<number | null>(null)
  /** 当前这轮流式对话已累积的正文/思考（用于增量刷新对话卡片）。 */
  const assistantTextRef = useRef('')
  const assistantReasoningRef = useRef('')
  /** 当前对话属于哪本书；后端按书分会话，追问必须落回同一个。 */
  const activeBookKeyRef = useRef<string | null>(null)
  /** 上一次框选的位置：追问阶段如果又出动画，卡片就贴到那里。 */
  const lastRectRef = useRef<SelectedRect | null>(null)

  const [port, setPort] = useState(() => getAgentPort())
  const [selecting, setSelecting] = useState(false)
  const [ready, setReady] = useState(false)
  const [busy, setBusy] = useState(false)
  const [canCancel, setCanCancel] = useState(false)
  const [draft, setDraft] = useState<ScreenRect | null>(null)
  const [dialog, setDialog] = useState<DialogState | null>(null)
  const [history, setHistory] = useState<HistoryItem[]>([])
  const [status, setStatus] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [hint, setHint] = useState<string | null>(null)
  const [chatOpen, setChatOpen] = useState(false)
  const [chatMessages, setChatMessages] = useState<ChatMessage[]>([])

  /**
   * 刷新后恢复对话、历史与"当前书"。
   *
   * 三个 ref 各管一件事：
   * - uiRestoredRef：保存 effect 在恢复完成前不能写，否则会先用空数组覆盖掉存档；
   * - skipFirstUiSaveRef：恢复本身会触发一次 state 变化，那一轮没必要再存一遍
   *   （内容相同，但能省一次 JSON 序列化）；
   * - activeBookKeyRef：追问要靠它落回同一个后端会话，刷新后必须还原。
   *
   * 最后一条消息若停在 streaming，刷新后再也不会有人把它改完，这里直接收尾。
   */
  const uiRestoredRef = useRef(false)
  const skipFirstUiSaveRef = useRef(true)
  useEffect(() => {
    const saved = loadUiState()
    if (saved) {
      setChatMessages(
        (saved.chatMessages as ChatMessage[]).map((message) =>
          message.streaming ? { ...message, streaming: false } : message,
        ),
      )
      setHistory(saved.history as HistoryItem[])
      activeBookKeyRef.current = saved.activeBookKey
      // 恢复出对话却把面板关着，用户会以为记录丢了。有内容就展开。
      if (saved.chatMessages.length > 0) setChatOpen(true)
    }
    uiRestoredRef.current = true
  }, [])

  /** 本地缓存降级只提示一次，别每次保存都弹。 */
  const uiDegradedRef = useRef(false)
  const persistUiState = useCallback(() => {
    const outcome = saveUiState({
      chatMessages,
      history,
      activeBookKey: activeBookKeyRef.current,
    })
    if (outcome === 'ok' || uiDegradedRef.current) return
    uiDegradedRef.current = true
    setNotice(
      outcome === 'without-images'
        ? '本地缓存空间不足：对话里的框选缩略图不再保存（刷新后只保留文字）'
        : '本地缓存写入失败：刷新后对话与历史可能丢失',
    )
  }, [chatMessages, history])

  useEffect(() => {
    if (skipFirstUiSaveRef.current) {
      skipFirstUiSaveRef.current = false
      return
    }
    if (!uiRestoredRef.current) return
    const timer = window.setTimeout(() => persistUiState(), 300)
    return () => window.clearTimeout(timer)
  }, [persistUiState])

  // 防抖窗口里关页 / 切后台会丢掉最后一条。这两个事件里立刻补存一次。
  useEffect(() => {
    const flush = () => {
      if (!uiRestoredRef.current) return
      persistUiState()
    }
    const onVisibility = () => {
      if (document.visibilityState === 'hidden') flush()
    }
    window.addEventListener('pagehide', flush)
    document.addEventListener('visibilitychange', onVisibility)
    return () => {
      window.removeEventListener('pagehide', flush)
      document.removeEventListener('visibilitychange', onVisibility)
    }
  }, [persistUiState])

  useEffect(() => {
    // 上一次清理排队的释放若还没执行，说明这次是 StrictMode 的"假卸载后重挂"，
    // 必须取消，否则唯一的那份 port 会被永久释放。
    const pendingDispose = disposeTimerRef.current
    if (pendingDispose !== null) {
      window.clearTimeout(pendingDispose)
      disposeTimerRef.current = null
    }

    // 上一轮是真卸载（释放已执行）时，state 里那份 port 已经作废，必须换新的。
    // 放到微任务里做：同步 setState 会触发额外一轮渲染，且与下面的就绪检查撞车。
    const current = getAgentPort()
    if (current !== port) {
      queueMicrotask(() => setPort(current))
    }

    let cancelled = false
    void port.checkReady().then((result) => {
      if (cancelled) return
      if (!result.ok) setStatus(`后端未就绪：${result.detail}`)
      else if (result.warning) setNotice(`后端隐患：${result.warning}`)
    })
    return () => {
      cancelled = true
      abortRef.current?.abort()
      // App 本身不持有任何 blob URL（PDF 的 URL 归 persist.ts 的 bookKey 缓存管，
      // 换书时由 forgetPdf 释放）。这里只需要按上面的规则推迟释放 port 单例。
      // StrictMode 下 effect 会先清理再立刻重跑，直接 dispose 会把这份实例废掉，
      // 所以推迟到下一个宏任务；真卸载时没有重跑来取消它，释放照常发生。
      disposeTimerRef.current = window.setTimeout(() => {
        disposeTimerRef.current = null
        disposeAgentPort()
      }, 0)
    }
    // port 变化时重新检查就绪状态；其余依赖稳定
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [port])

  /**
   * 量一下 tldraw 左下角缩放条（.tlui-navigation-panel）的高度，写进 CSS 变量，
   * 供 .select-tools 定位到它的正上方。
   *
   * 为什么不写死底部偏移：小地图展开/收起会让这条的高度在 ~48px 与 ~200px 之间跳变，
   * 写死任何一个值都会在另一种状态下压住对方。tldraw 没有暴露这个尺寸的 API，
   * 只能按 DOM 量；类名属于 tldraw 内部实现，将来升级要改也只改这一处。
   */
  useEffect(() => {
    const root = document.documentElement
    let observer: ResizeObserver | null = null
    const measure = (panel: HTMLElement) => {
      const height = Math.round(panel.getBoundingClientRect().height)
      if (height > 0) root.style.setProperty('--board-nav-height', `${height}px`)
    }
    // tldraw 的 UI 在 onMount 之后才渲染出来，前几帧查不到这个节点
    let tries = 0
    const timer = window.setInterval(() => {
      const panel = document.querySelector<HTMLElement>('.tlui-navigation-panel')
      if (panel) {
        window.clearInterval(timer)
        measure(panel)
        observer = new ResizeObserver(() => measure(panel))
        observer.observe(panel)
        return
      }
      if (++tries > 40) window.clearInterval(timer)
    }, 100)
    return () => {
      window.clearInterval(timer)
      observer?.disconnect()
      root.style.removeProperty('--board-nav-height')
    }
  }, [])

  const setSelectMode = useCallback((next: boolean) => {
    selectingRef.current = next
    setSelecting(next)
    if (!next) setDraft(null)
  }, [])

  const handleMount = useCallback(
    (editor: Editor) => {
      editorRef.current = editor
      setReady(true)

      let origin: { x: number; y: number } | null = null

      const stopBlockingMoves = editor.sideEffects.registerBeforeChangeHandler(
        'shape',
        (prev, next, source) => {
          // 只拦"用户拖拽"：框选模式下不允许改动形状位置。
          // 放行其它来源——远端（另一个标签页）的变更必须照常应用，
          // 否则两个标签页的文档会分叉。
          if (source !== 'user') return next
          if (!selectingRef.current) return next
          return prev
        },
      )

      const onEvent = (event: TLEventInfo) => {
        if (!selectingRef.current || event.type !== 'pointer') return
        if (event.button !== 0) return

        if (event.name === 'pointer_down') {
          if (event.target !== 'canvas' && event.target !== 'shape') return
          origin = { x: event.point.x, y: event.point.y }
          setDraft(null)
          return
        }

        if (!origin) return

        if (event.name === 'pointer_move') {
          setDraft(screenRect(origin, event.point))
          return
        }

        if (event.name !== 'pointer_up') return
        const start = origin
        origin = null
        setDraft(null)
        if (editor.inputs.getIsPanning()) return

        const box = screenRect(start, event.point)
        if (box.w < 12 || box.h < 12) return

        const topLeft = editor.screenToPage({ x: box.x, y: box.y })
        const bottomRight = editor.screenToPage({ x: box.x + box.w, y: box.y + box.h })
        const selectedRect: SelectedRect = {
          x: topLeft.x,
          y: topLeft.y,
          w: Math.abs(bottomRight.x - topLeft.x),
          h: Math.abs(bottomRight.y - topLeft.y),
        }
        if (selectedRect.w < 1 || selectedRect.h < 1) return

        editor.setSelectedShapes([])
        setSelectMode(false)
        setStatus(null)
        setDialog({
          selectedRect,
          anchor: { x: box.x, y: box.y },
        })
      }

      editor.on('event', onEvent)
      return () => {
        editor.off('event', onEvent)
        stopBlockingMoves()
        editorRef.current = null
      }
    },
    [setSelectMode],
  )

  /**
   * 刷新后恢复"当前这本书"。
   *
   * 对话与历史里有 activeBookKey，但**首次导入后没聊过天**时 localStorage 里什么都没有，
   * 刷新后再追问就会落到临时会话上。所以这里从画布上的 pdf-page 反推：
   * 它们带了 `meta.bookKey`，是这本书唯一的本地凭据。
   *
   * 只读，不写 store——写 store 会和 tldraw 的跨标签页同步互相触发。
   * 快照是异步应用的，所以挂一个监听，等 shape 出现时再取一次。
   */
  useEffect(() => {
    const editor = editorRef.current
    if (!ready || !editor) return
    const sync = () => {
      let found: string | null = null
      for (const page of editor.getPages()) {
        for (const shapeId of editor.getPageShapeIds(page.id)) {
          const shape = editor.getShape(shapeId)
          if (!shape || shape.type !== 'pdf-page') continue
          const bookKey = (shape.meta as { bookKey?: unknown } | undefined)?.bookKey
          if (typeof bookKey === 'string' && bookKey) {
            found = bookKey
            break
          }
        }
        if (found) break
      }
      if (!found || activeBookKeyRef.current === found) return
      // 画布上现在就是这本书，以它为准。两个标签页打开同一块板时，另一个标签页
      // 换书会通过 tldraw 的文档同步传过来，但 activeBookKey 是本标签页自己的
      // ref —— 只在"为空时赋值"的话，之后在这里追问会打到旧书的会话。
      const previous = activeBookKeyRef.current
      activeBookKeyRef.current = found
      if (previous && !hasPagesOf(editor, previous)) {
        // 远端换书也走这里：旧书的页面已被同步删除，它在本标签页的 blob URL
        // 再没有使用者，不释放的话每个标签页每换一次书就多钉一份 PDF。
        forgetPdf(previous)
      }
    }
    sync()
    return editor.store.listen(sync, { scope: 'document', source: 'all' })
  }, [ready])

  const toggleSelectMode = () => {
    if (busy) return
    setDialog(null)
    setHint(null)
    const next = !selectingRef.current
    setSelectMode(next)
    setStatus(next ? '在白板上拖拽，画出要讲解的区域' : null)
  }

  const handleCancel = useCallback(() => {
    setDialog(null)
    setStatus(null)
  }, [])

  const appendChat = useCallback((message: ChatMessage) => {
    setChatMessages((current) => [...current, message])
  }, [])

  const patchChat = useCallback((id: string, patch: (message: ChatMessage) => ChatMessage) => {
    setChatMessages((current) => current.map((m) => (m.id === id ? patch(m) : m)))
  }, [])

  /** 把一条片段链放上白板，并记进历史面板。 */
  const placeCard = useCallback(
    (chain: ClipChain, rect: SelectedRect | null, sourceText: string, index = 0) => {
      const editor = editorRef.current
      if (!editor) return
      const viewport = editor.getViewportPageBounds()
      // 同一轮可能交付多张卡片（模型按知识点分段放）。按序号横向级联，
      // 否则它们坐标完全相同，后一张会把前一张整块盖住。
      const cascade = index * (CARD_WIDTH + CARD_GAP)
      // 有框选就贴右侧（不盖住原文）；追问阶段的动画没有框选，放视口中央
      const cardX = rect
        ? rect.x + rect.w + CARD_GAP + cascade
        : viewport.center.x - CARD_WIDTH / 2 + cascade
      const cardY = rect ? rect.y : viewport.center.y - CARD_HEIGHT / 2
      const shapeId = createShapeId()
      editor.createShape({
        id: shapeId,
        type: 'animation-card',
        x: cardX,
        y: cardY,
        props: {
          w: CARD_WIDTH,
          h: CARD_HEIGHT,
          animationUrl: chain.clipUrls[0] ?? '',
          clips: chain.clipUrls,
          explanation: chain.explanation,
          sourceText: requirementPreview(sourceText),
        },
      })
      setHistory((current) => [
        {
          id: uid(),
          clipUrls: chain.clipUrls,
          explanation: chain.explanation,
          shapeId,
        },
        ...current,
      ])
      const seconds = Math.round(chain.duration * 10) / 10
      setStatus(
        chain.clipUrls.length > 1
          ? `已生成 ${seconds} 秒动画（共 ${chain.clipUrls.length} 段），卡片已放到白板上`
          : `已生成 ${seconds} 秒动画，卡片已放到白板上`,
      )
    },
    [],
  )

  /**
   * 跑一轮对话。框选与追问共用这一条路径。
   *
   * 两段式交付：片段在 `kind:'clip'` 时就已经上板（用户不必等正文写完），
   * 正文在 Promise resolve 时定稿。只有"既没正文也没片段"才算失败 ——
   * 这是"Agent 只说话、不画动画"能成立的前提。
   */
  const runTurn = useCallback(
    async (input: { text: string; selection?: { rect: SelectedRect; images: CapturedImage[] } }) => {
      const controller = new AbortController()
      abortRef.current = controller
      setBusy(true)
      setCanCancel(true)
      setNotice(null)
      assistantTextRef.current = ''
      assistantReasoningRef.current = ''

      const assistantId = uid()
      let cardIndex = 0
      const rect = input.selection?.rect ?? lastRectRef.current
      appendChat({
        id: uid(),
        role: 'user',
        text: input.text,
        images: input.selection?.images.map((image) => image.dataUrl),
      })
      appendChat({ id: assistantId, role: 'assistant', text: '', streaming: true })

      // 正文是逐 token 推的：每个 delta 都 setState 会让 Markdown 反复重解析、
      // 长回答时会明显掉帧。这里按 ~80ms 节流，最后一次以 resolve 的全文为准。
      let lastFlush = 0
      const flush = (patch: (m: ChatMessage) => ChatMessage) => {
        const now = Date.now()
        if (now - lastFlush < 80) return
        lastFlush = now
        patchChat(assistantId, patch)
      }

      const onProgress = (event: ProgressEvent) => {
        switch (event.kind) {
          case 'status':
            setStatus(event.text)
            break
          case 'assistant':
            assistantTextRef.current += event.delta
            flush((m) => ({ ...m, text: assistantTextRef.current }))
            break
          case 'reasoning':
            assistantReasoningRef.current += event.delta
            flush((m) => ({ ...m, reasoning: assistantReasoningRef.current }))
            break
          case 'tool':
            patchChat(assistantId, (m) => ({
              ...m,
              tools: [
                ...(m.tools ?? []),
                { name: event.name, phase: event.phase, preview: event.preview },
              ],
            }))
            break
          case 'clip':
            // 片段到了就先上板：卡片不必等本轮结束
            placeCard(event.chain, rect ?? null, input.text, cardIndex++)
            break
          case 'truncated':
            patchChat(assistantId, (m) => ({ ...m, truncated: true }))
            setNotice(`输出被截断：${event.hint}`)
            break
          case 'error':
            setStatus(`出错：${event.message}`)
            break
        }
      }

      try {
        const result = await port.converse(
          { bookKey: activeBookKeyRef.current, text: input.text, selection: input.selection },
          onProgress,
          controller.signal,
        )
        const finalText = result.text || (result.clip ? result.clip.explanation : '')
        patchChat(assistantId, (m) => ({
          ...m,
          text: finalText || m.text,
          streaming: false,
          truncated: result.truncated || m.truncated,
        }))
        if (!result.clip) setStatus(null)
      } catch (error) {
        const message = controller.signal.aborted
          ? '已取消'
          : error instanceof Error
            ? error.message
            : '生成失败'
        // 节流可能跳过了最后一次刷新：把已收到的正文补上，别在取消/出错时丢一截
        patchChat(assistantId, (m) => ({
          ...m,
          text: assistantTextRef.current || m.text,
          streaming: false,
        }))
        appendChat({ id: uid(), role: 'notice', text: message })
        setStatus(message)
      } finally {
        if (abortRef.current === controller) abortRef.current = null
        setCanCancel(false)
        setBusy(false)
      }
    },
    [port, placeCard, appendChat, patchChat],
  )

  const handleChatSend = useCallback(
    (text: string) => {
      void runTurn({ text })
    },
    [runTurn],
  )

  const handleSubmit = useCallback(
    async (submission: SelectionSubmission) => {
      const editor = editorRef.current
      if (!editor || busy) return
      setDialog(null)
      lastRectRef.current = submission.selectedRect
      const bookKey = resolveBookKey(editor, submission.selectedRect)
      if (bookKey) activeBookKeyRef.current = bookKey
      setChatOpen(true)

      const controller = new AbortController()
      abortRef.current = controller
      setBusy(true)
      setCanCancel(true)

      try {
        setStatus('正在截取框选区域…')
        // 截图也要接 signal：多页光栅化可能几秒，不接的话点取消后仍会截完，
        // 随后的 setStatus 还会把「已取消」的提示覆盖掉。
        const images = await captureSelection(editor, submission.selectedRect, controller.signal)
        if (controller.signal.aborted) throw new Error('生成已取消')
        // 三种情况要区分：截到了 / 框在页面上但 PDF 本地已失效 / 根本没框到页面。
        // 不区分的话都会显示成"框选区域不含 PDF 页面"，排查时会往错误的方向找。
        setStatus(
          images.length > 0
            ? `已截取 ${images.length} 张图，正在调用 Agent…`
            : bookKey
              ? '这本书的 PDF 在本地已失效（可能清过站点数据或换过浏览器），本次只发文字需求，请重新导入 PDF'
              : '框选区域不含 PDF 页面，仅按文字需求生成…',
        )
        await runTurn({
          text: submission.userRequirement,
          selection: { rect: submission.selectedRect, images },
        })
      } catch (error) {
        const message = error instanceof Error ? error.message : '生成失败'
        setStatus(message)
      } finally {
        if (abortRef.current === controller) abortRef.current = null
        setCanCancel(false)
        setBusy(false)
      }
    },
    [busy, runTurn],
  )

  const handleAbort = useCallback(() => {
    abortRef.current?.abort()
    setStatus('已取消生成')
  }, [])

  const focusHistoryItem = useCallback((item: HistoryItem) => {
    const editor = editorRef.current
    if (!editor) return
    const shapeId = item.shapeId as TLShapeId
    const shape = editor.getShape(shapeId)
    if (!shape) {
      setHint('找不到这张卡片，可能已被彻底删除')
      return
    }

    if (shape.meta?.isHidden) {
      const viewport = editor.getViewportPageBounds()
      editor.updateShape({
        id: shapeId,
        type: 'animation-card',
        meta: { ...shape.meta, isHidden: false },
        x: viewport.center.x - 180,
        y: viewport.center.y - 160,
      })
    }

    setHint(null)
    zoomToShape(editor, shapeId)
  }, [])

  // ==========================================
  // 👇 核心修改：按需加载（懒加载）PDF 逻辑
  // ==========================================
  const handleFileUpload = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0]
    if (!file || !editorRef.current) return

    const editor = editorRef.current
    const viewport = editor.getViewportPageBounds()
    setBusy(true)
    setStatus('正在读取文件信息...')

    try {
      if (file.type === 'application/pdf') {
        // 只读取第一页的尺寸，用来生成占位框的比例，瞬间完成
        const arrayBuffer = await file.arrayBuffer()
        const loaded = await loadDocument({ data: arrayBuffer })
        let numPages: number
        let aspectRatio: number
        try {
          numPages = loaded.doc.numPages
          const firstPage = await loaded.doc.getPage(1)
          const firstViewport = firstPage.getViewport({ scale: 1 })
          aspectRatio = firstViewport.height / firstViewport.width
        } finally {
          // 尺寸已经拿到，这份临时文档连同它的 worker 立刻释放。
          // 放在 finally 里：getPage 抛错时也必须释放，否则 worker 永久泄漏。
          await loaded.destroy()
        }
        // 统一基础宽度
        const baseWidth = 800
        const baseHeight = baseWidth * aspectRatio

        // ⚠️ 必须在任何 await / 下一帧之前快照"当前书"。
        // 下面"以画布为准"的 sync effect 会在建好新页面后的下一帧就把
        // activeBookKeyRef 改成新书，而 ensureBookSession 是个长 await ——
        // 等到切书判定时再读 ref，previousKey 已经等于新书，forgetPdf 与
        // "换书即换对话"会被静默跳过。
        const previousBookKey = activeBookKeyRef.current

        // 换书：白板一次只放一本书，先把**所有**现有的 pdf-page 删掉，
        // 再按新书重建。必须遍历所有 tldraw 页——只删当前页会在其它页留下旧书的页。
        // （渲染地址由 persist.ts 按 bookKey 提供；旧书 URL 的释放在下面切书时做。）
        const stale: TLShapeId[] = []
        for (const page of editor.getPages()) {
          for (const shapeId of editor.getPageShapeIds(page.id)) {
            const shape = editor.getShape(shapeId)
            if (shape?.type === 'pdf-page') stale.push(shape.id)
          }
        }
        // 页面 shape 是 isLocked 的，而 deleteShapes 同样会跳过锁定形状
        // （Editor.mjs 里 _getUnlockedShapeIds），必须显式放行，否则换书会变成叠加。
        if (stale.length > 0) {
          editor.run(() => editor.deleteShapes(stale), { ignoreShapeLock: true })
        }

        const bookKey = bookFingerprint(file)
        // 立刻用内存里的文件建 URL：首屏不用等一次 IndexedDB 往返。
        setPdfFromFile(bookKey, file)

        // 另存一份原始数据：刷新后靠它重建。不 await —— 几十 MB 写入要几百毫秒，
        // 不该卡住首屏；失败也只影响"刷新后还能不能看"，不影响当前这轮。
        void savePdf(bookKey, file).catch((error) => {
          console.error('PDF 缓存写入失败', error)
          setNotice('PDF 已导入，但没能写入本地缓存；刷新后需要重新导入这本书')
        })

        const startX = viewport.center.x - baseWidth / 2
        let currentY = viewport.center.y - 400

        // 瞬间生成所有页面的灰色占位框
        for (let i = 1; i <= numPages; i++) {
          const shapeId = createShapeId()
          editor.createShape({
            id: shapeId,
            type: 'pdf-page', // 👈 使用我们懒加载的自定义类型
            x: startX,
            y: currentY,
            props: {
              w: baseWidth,
              h: baseHeight,
              pdfUrl: '',
              pageNumber: i,
            },
            // 👇 记住这一页属于哪本书，框选时据此找到后端会话
            meta: { bookKey },
            isLocked: true, // 锁死，防误触
          })
          editor.sendToBack([shapeId])

          currentY += baseHeight + 50
        }

        setTimeout(() => {
          editor.zoomToBounds(
            { x: startX, y: viewport.center.y - 400, w: baseWidth, h: baseHeight },
            { animation: { duration: 300 }, inset: 100 },
          )
        }, 300)

        // 页面已经可看了，再去后端准备会话（失败不阻塞本地查看）
        setStatus(`《${file.name}》已导入，正在准备后端会话…`)
        try {
          await port.ensureBookSession({ key: bookKey, title: file.name, file })
        } catch (error) {
          const message = error instanceof Error ? error.message : String(error)
          setNotice(`后端会话准备失败（${message}），PDF 仍可本地查看但无法生成动画`)
        }

        // 换书即换对话：不同书的后端会话不同，旧对话必须清掉 —— 否则追问会
        // 接到新书上，而界面上还显示着上一本书的问答，看起来像是"聊着聊着失忆"。
        const nextKey = bookKey
        const previousKey = previousBookKey
        if (previousKey !== null && previousKey !== nextKey) {
          // 旧书的页面刚被删掉，这个标签页里它的 blob URL 再没有使用者。
          // 不 revoke 的话，每换一本书就永久留住整份 PDF 的 Blob（几十 MB），
          // 直到关掉页面 —— setPdfFromFile 只会 revoke **同名** 的那一个。
          forgetPdf(previousKey)
          setChatMessages([])
          appendChat({ id: uid(), role: 'notice', text: `已切换到《${file.name}》，对话已重置` })
        }
        activeBookKeyRef.current = nextKey
        setChatOpen(true)
        setStatus(`导入成功，共 ${numPages} 页（按需加载）`)
      } else if (file.type.startsWith('image/')) {
        // 普通图片导入逻辑保持不变
        const reader = new FileReader()
        reader.onload = (event) => {
          const dataUrl = event.target?.result as string

          const img = new Image()
          img.onload = () => {
            const maxWidth = 600
            const scale = Math.min(maxWidth / img.width, 1)
            const finalWidth = img.width * scale
            const finalHeight = img.height * scale

            const assetId = AssetRecordType.createId()
            const asset = AssetRecordType.create({
              id: assetId,
              type: 'image',
              props: {
                name: file.name,
                src: dataUrl,
                w: finalWidth,
                h: finalHeight,
                mimeType: file.type,
                isAnimated: false,
              },
            })

            editor.createAssets([asset])

            const shapeId = createShapeId()
            editor.createShape({
              id: shapeId,
              type: 'image',
              x: viewport.center.x - finalWidth / 2,
              y: viewport.center.y - finalHeight / 2,
              props: {
                assetId,
                w: finalWidth,
                h: finalHeight,
              },
            })
            editor.sendToBack([shapeId])
            setStatus('图片已导入')
          }
          img.src = dataUrl
        }
        reader.readAsDataURL(file)
      }
    } catch (error) {
      console.error('文件处理失败', error)
      setStatus('失败原因：' + (error as Error).message)
    } finally {
      setBusy(false)
      if (fileInputRef.current) fileInputRef.current.value = ''
    }
  }

  return (
    <div className={selecting ? 'app is-selecting' : 'app'}>
      <Tldraw
        shapeUtils={shapeUtils}
        components={uiComponents}
        onMount={handleMount}
        // 把 store 增量同步进 IndexedDB：刷新后形状与位置都还在。
        // 注意这里**不能**存 blob URL（会跨标签页互相触发）；PDF 地址由
        // PdfPageShape 用 meta.bookKey 现取，见 persist.ts。
        persistenceKey={BOARD_PERSIST_KEY}
      />

      <div className="select-tools">
        <button
          className="select-btn"
          type="button"
          aria-pressed={selecting}
          disabled={!ready || busy}
          onClick={toggleSelectMode}
        >
          框选文字
        </button>

        <button
          className="select-btn"
          type="button"
          disabled={!ready || busy}
          onClick={() => fileInputRef.current?.click()}
          style={{ marginLeft: '0px' }} // 👈 加这里。如果是往上移就用 marginTop
        >
          导入书本(PDF)
        </button>
        <input
          type="file"
          ref={fileInputRef}
          style={{ display: 'none' }}
          accept="application/pdf,image/*"
          onChange={handleFileUpload}
        />

        <button
          className="select-btn select-btn-ghost"
          type="button"
          aria-pressed={chatOpen}
          onClick={() => setChatOpen((open) => !open)}
        >
          {chatOpen ? '收起对话' : '对话'}
        </button>

        {status ? <p className="select-status">{status}</p> : null}
        {notice ? <p className="select-notice">{notice}</p> : null}
        {busy && canCancel ? (
          <button className="select-btn select-btn-ghost" type="button" onClick={handleAbort}>
            取消生成
          </button>
        ) : null}
      </div>

      {draft ? (
        <div
          className="rubber-band"
          style={{ left: draft.x, top: draft.y, width: draft.w, height: draft.h }}
        />
      ) : null}
      {dialog ? (
        <SelectionInputDialog
          selectedRect={dialog.selectedRect}
          anchor={dialog.anchor}
          onSubmit={(payload) => {
            void handleSubmit(payload)
          }}
          onCancel={handleCancel}
        />
      ) : null}
      <HistoryPanel items={history} hint={hint} onSelect={focusHistoryItem} />

      {chatOpen ? (
        <ChatPanel
          messages={chatMessages}
          busy={busy}
          canCancel={canCancel}
          onSend={handleChatSend}
          onCancel={handleAbort}
          onClose={() => setChatOpen(false)}
        />
      ) : null}
    </div>
  )
}

function screenRect(
  start: { x: number; y: number },
  end: { x: number; y: number },
): ScreenRect {
  const x = Math.min(start.x, end.x)
  const y = Math.min(start.y, end.y)
  return {
    x,
    y,
    w: Math.abs(end.x - start.x),
    h: Math.abs(end.y - start.y),
  }
}

/**
 * 选中并聚焦到某个 shape。
 *
 * 以前是给 editor 实例猴补一个 zoomToShape 方法，并通过 `declare module
 * '@tldraw/editor'` 补类型 —— 那等于依赖一个非直接依赖的内部包。改成普通函数
 * 后既不需要模块增强，也不用改 tldraw 的实例。
 */
function zoomToShape(editor: Editor, shapeId: TLShapeId) {
  const bounds = editor.getShapePageBounds(shapeId)
  if (!bounds) return
  editor.setSelectedShapes([shapeId])
  editor.zoomToBounds(bounds, {
    animation: { duration: 450 },
    inset: 160,
  })
}
