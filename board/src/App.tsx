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
import { PdfPageShapeUtil } from './PdfPageShape' // 👈 引入懒加载 Shape
import { HistoryPanel, type HistoryItem } from './HistoryPanel'
import {
  createAgentPort,
  type ProgressEvent,
  type SelectedRect,
  type SelectionSubmission,
} from './agent'
import { DEMO_ANIMATION_URL } from './agent/mockAdapter'
import { captureSelection, resolveBookKey } from './agent/capture'
import { SelectionInputDialog } from './SelectionInputDialog'

import { openDocument } from './pdfjs'

// 👇 注册新 Shape
const shapeUtils = [AnimationCardShapeUtil, PdfPageShapeUtil]

const INITIAL_HISTORY: HistoryItem[] = [
  {
    id: 'mock-plate-motion',
    clipUrls: [DEMO_ANIMATION_URL],
    explanation: '示例：板块边界相对运动的讲解。这条还没有对应卡片。',
    shapeId: null,
  },
]

interface ScreenRect {
  x: number
  y: number
  w: number
  h: number
}

interface DialogState {
  selectedRect: SelectedRect
  anchor: { x: number; y: number }
}

/** 书籍指纹：同一份文件重复导入时应复用同一个后端会话。 */
function bookFingerprint(file: File): string {
  return `${file.name}:${file.size}:${file.lastModified}`
}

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
  const assistantRef = useRef('')

  const [port] = useState(() => createAgentPort())
  const [selecting, setSelecting] = useState(false)
  const [ready, setReady] = useState(false)
  const [busy, setBusy] = useState(false)
  const [canCancel, setCanCancel] = useState(false)
  const [draft, setDraft] = useState<ScreenRect | null>(null)
  const [dialog, setDialog] = useState<DialogState | null>(null)
  const [history, setHistory] = useState<HistoryItem[]>(INITIAL_HISTORY)
  const [status, setStatus] = useState<string | null>(null)
  const [hint, setHint] = useState<string | null>(null)

  useEffect(() => {
    // 上一次清理排队的释放若还没执行，说明这次是 StrictMode 的"假卸载后重挂"，
    // 必须取消，否则唯一的那份 port 会被永久释放。
    if (disposeTimerRef.current !== null) {
      window.clearTimeout(disposeTimerRef.current)
      disposeTimerRef.current = null
    }

    let cancelled = false
    void port.checkReady().then((result) => {
      if (cancelled) return
      if (!result.ok) setStatus(`后端未就绪：${result.detail}`)
    })
    return () => {
      cancelled = true
      abortRef.current?.abort()
      // port 由 useState 初始化器创建，整个应用生命周期只有一份。
      // StrictMode 下 effect 会先清理再立刻重跑，直接 dispose 会把这份实例废掉，
      // 所以推迟到下一个宏任务；真卸载时没有重跑来取消它，释放照常发生。
      disposeTimerRef.current = window.setTimeout(() => {
        disposeTimerRef.current = null
        port.dispose()
      }, 0)
    }
  }, [port])

  const setSelectMode = useCallback((next: boolean) => {
    selectingRef.current = next
    setSelecting(next)
    if (!next) setDraft(null)
  }, [])

  const handleMount = useCallback(
    (editor: Editor) => {
      editorRef.current = editor
      attachZoomToShape(editor)
      setReady(true)

      let origin: { x: number; y: number } | null = null

      const stopBlockingMoves = editor.sideEffects.registerBeforeChangeHandler(
        'shape',
        (prev, next) => {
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

  const handleProgress = useCallback((event: ProgressEvent) => {
    switch (event.kind) {
      case 'status':
        setStatus(event.text)
        break
      case 'assistant':
        assistantRef.current += event.delta
        // 只显示尾部，避免状态栏被整段回复撑爆
        setStatus(`Agent：…${assistantRef.current.slice(-90)}`)
        break
      case 'tool':
        setStatus(
          event.phase === 'call'
            ? `Agent 调用工具 ${event.name}`
            : `工具 ${event.name} 已返回${
                event.preview ? `：${event.preview.slice(0, 60)}` : ''
              }`,
        )
        break
      case 'error':
        setStatus(`出错：${event.message}`)
        break
    }
  }, [])

  const handleSubmit = useCallback(
    async (submission: SelectionSubmission) => {
      const editor = editorRef.current
      if (!editor || busy) return
      setDialog(null)
      setBusy(true)
      assistantRef.current = ''

      const controller = new AbortController()
      abortRef.current = controller
      setCanCancel(true)

      try {
        setStatus('正在截取框选区域…')
        const bookKey = resolveBookKey(editor, submission.selectedRect)
        const images = await captureSelection(editor, submission.selectedRect)
        setStatus(
          images.length > 0
            ? `已截取 ${images.length} 张图，正在调用 Agent…`
            : '框选区域不含 PDF 页面，仅按文字需求生成…',
        )

        const chain = await port.generate(
          {
            bookKey,
            selectedRect: submission.selectedRect,
            userRequirement: submission.userRequirement,
            images,
          },
          handleProgress,
          controller.signal,
        )

        const shapeId = createShapeId()
        editor.createShape({
          id: shapeId,
          type: 'animation-card',
          x: submission.selectedRect.x,
          y: submission.selectedRect.y,
          props: {
            w: 400,
            h: 340,
            animationUrl: chain.clipUrls[0] ?? '',
            clips: chain.clipUrls,
            explanation: chain.explanation,
            sourceText: requirementPreview(submission.userRequirement),
          },
        })
        setHistory((current) => [
          {
            id: crypto.randomUUID(),
            clipUrls: chain.clipUrls,
            explanation: chain.explanation,
            shapeId,
          },
          ...current,
        ])
        const seconds = Math.round(chain.duration * 10) / 10
        setStatus(
          chain.clipUrls.length > 1
            ? `已生成 ${seconds} 秒动画（共 ${chain.clipUrls.length} 段），卡片已放到框选位置`
            : `已生成 ${seconds} 秒动画，卡片已放到框选位置`,
        )
      } catch (error) {
        const message = error instanceof Error ? error.message : '生成失败'
        setStatus(message)
      } finally {
        abortRef.current = null
        setCanCancel(false)
        setBusy(false)
      }
    },
    [busy, handleProgress, port],
  )

  const handleAbort = useCallback(() => {
    abortRef.current?.abort()
    setStatus('已取消生成')
  }, [])

  const focusHistoryItem = useCallback((item: HistoryItem) => {
    const editor = editorRef.current
    if (!editor || !item.shapeId) {
      setHint('这是示例记录，画布上还没有对应卡片')
      return
    }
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
    editor.zoomToShape(shapeId)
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
        const pdf = await openDocument({ data: arrayBuffer })
        const numPages = pdf.numPages
        const firstPage = await pdf.getPage(1)

        // 统一基础宽度
        const baseWidth = 800
        const firstViewport = firstPage.getViewport({ scale: 1 })
        const aspectRatio = firstViewport.height / firstViewport.width
        const baseHeight = baseWidth * aspectRatio

        // 把 PDF 本身存成 Blob URL，让组件按需去读取渲染
        const pdfBlobUrl = URL.createObjectURL(file)

        // 👇 先在后端为这本书准备好会话（失败不阻塞本地查看）
        const bookKey = bookFingerprint(file)
        try {
          await port.ensureBookSession({ key: bookKey, title: file.name, file })
          setStatus(`《${file.name}》已导入后端，正在生成页面…`)
        } catch (error) {
          const message = error instanceof Error ? error.message : String(error)
          setStatus(`后端会话准备失败（${message}），PDF 仍可本地查看但无法生成动画`)
        }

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
              pdfUrl: pdfBlobUrl,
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
      <Tldraw shapeUtils={shapeUtils} onMount={handleMount} />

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

        {status ? <p className="select-status">{status}</p> : null}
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

function attachZoomToShape(editor: Editor) {
  editor.zoomToShape = (shapeId) => {
    const bounds = editor.getShapePageBounds(shapeId)
    if (!bounds) return
    editor.setSelectedShapes([shapeId])
    editor.zoomToBounds(bounds, {
      animation: { duration: 450 },
      inset: 160,
    })
  }
}
