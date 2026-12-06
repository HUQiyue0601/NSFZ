/**
 * AgentPort 的 fz-ctx-manager 实现。
 *
 * 三条通道各司其职：
 * - REST：建会话 / 传书 / 发消息
 * - SSE ：订阅本轮对话事件（进度、错误、run.done）
 * - WS  ：注册 `place_animation_clip_<sid>`，Agent 渲染完主动回调前端交付片段链
 *
 * ⚠️ 除本目录（`src/agent/fz/`）外，board 的任何代码都不应出现 fz 的接口细节。
 */
import type {
  AgentPort,
  BookUpload,
  ClipChain,
  GenerateRequest,
  ProgressEvent,
} from '../port'
import { FrontendToolBridge } from './bridge'
import {
  ensureScratchSession,
  ensureSessionForBook,
  lookupSessionId,
  SCRATCH_BOOK_KEY,
} from './bookSessions'
import { streamSessionEvents } from './events'
import { getJson, postJson } from './http'
import { CLIP_PREFIX } from './protocol'
import type { BusEvent, HealthResponse, MessageBody, PostMessageResponse } from './protocol'

/** 单次生成的总超时（manim 渲染可能很慢）。 */
const GENERATE_TIMEOUT_MS = 10 * 60 * 1000
/** 等待工具桥完成注册的上限。 */
const REGISTER_WAIT_MS = 8000
/** 判定"历史事件已回放完毕"的空闲窗口。 */
const DRAIN_IDLE_MS = 250
/** 等待 SSE 连接建立的上限（超过就不算排空成功）。 */
const DRAIN_CONNECT_MS = 2000

interface Pending {
  resolve: (chain: ClipChain) => void
  reject: (error: Error) => void
  onProgress: (event: ProgressEvent) => void
  runId: string | null
  /** 消息发出之后才接受 run.started，防止历史回放里的旧轮次被当成本轮。 */
  acceptRunStart: boolean
  settled: boolean
}

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error)
}

/**
 * 校验 Agent 回传的片段链。
 *
 * URL 规则由 prompt 约定，这里只做"能播且同源"的兜底校验；
 * 不合规时把原因回给 Agent，让它自己纠正后重试。
 */
function validateChain(args: Record<string, unknown>): ClipChain {
  const rawUrls = args.clip_urls
  if (!Array.isArray(rawUrls) || rawUrls.length === 0) {
    throw new Error('clip_urls 必须是非空字符串数组')
  }

  const clipUrls: string[] = []
  for (const raw of rawUrls) {
    if (typeof raw !== 'string' || raw.trim() === '') {
      throw new Error('clip_urls 的每一项都必须是非空字符串')
    }
    let url: URL
    try {
      url = new URL(raw.trim(), window.location.origin)
    } catch {
      throw new Error(`clip_urls 中的地址无法解析：${raw}`)
    }
    if (url.protocol !== 'http:' && url.protocol !== 'https:') {
      throw new Error(`clip_urls 必须是 http(s) 地址或 ${CLIP_PREFIX}/ 开头的相对路径：${raw}`)
    }
    if (url.origin === window.location.origin && !url.pathname.startsWith(`${CLIP_PREFIX}/`)) {
      throw new Error(`同源地址必须位于 ${CLIP_PREFIX}/ 之下：${raw}`)
    }
    clipUrls.push(url.toString())
  }

  const explanation = args.explanation
  if (typeof explanation !== 'string' || explanation.trim() === '') {
    throw new Error('explanation 必须是非空字符串')
  }

  const duration = typeof args.duration === 'number' ? args.duration : Number(args.duration)
  if (!Number.isFinite(duration) || duration <= 0) {
    throw new Error('duration 必须是正数（各片段时长之和）')
  }

  const title = typeof args.title === 'string' ? args.title : undefined
  return { clipUrls, explanation: explanation.trim(), duration, title }
}

function buildPrompt(request: GenerateRequest): string {
  const { selectedRect, userRequirement, images } = request
  const lines = [
    `用户在白板上框选了一处内容${images.length > 0 ? '（见附图）' : ''}，希望生成一段讲解动画。`,
    `框选区域（白板页面坐标）：x=${Math.round(selectedRect.x)}, y=${Math.round(selectedRect.y)}, ` +
      `宽=${Math.round(selectedRect.w)}, 高=${Math.round(selectedRect.h)}`,
  ]
  images.forEach((image, index) => {
    lines.push(`附图 ${index + 1}：${image.label}`)
  })
  lines.push('', `用户需求：${userRequirement}`, '')
  lines.push('生成动画片段后，请调用白板放置工具把片段交给用户。')
  return lines.join('\n')
}

export class FzAgentAdapter implements AgentPort {
  private readonly bridges = new Map<string, FrontendToolBridge>()
  private readonly pending = new Map<string, Pending>()
  private readonly lastEventId = new Map<string, number>()
  private readonly drained = new Set<string>()
  private readonly sessionIds = new Map<string, string>()
  private disposed = false

  async checkReady(): Promise<{ ok: boolean; detail: string }> {
    try {
      const health = await getJson<HealthResponse>('/health')
      if (health.models === 0) {
        return { ok: false, detail: '后端尚未配置模型，请先在 fz-ctx-manager 里配置 .env 或 POST /api/models' }
      }
      return { ok: true, detail: `后端就绪：${health.models} 个模型，${health.sessions} 个会话` }
    } catch (error) {
      return { ok: false, detail: errorMessage(error) }
    }
  }

  async ensureBookSession(book: BookUpload): Promise<void> {
    const onStatus = (text: string) => this.emitGlobalStatus(text)
    const { sessionId } = await ensureSessionForBook(book, onStatus)
    this.sessionIds.set(book.key, sessionId)
    this.ensureBridge(sessionId)
    await this.waitForRegistration(sessionId, onStatus)
  }

  async generate(
    request: GenerateRequest,
    onProgress: (event: ProgressEvent) => void,
    signal?: AbortSignal,
  ): Promise<ClipChain> {
    if (this.disposed) throw new Error('适配层已释放')

    const sessionId = await this.resolveSessionId(request.bookKey, onProgress)
    this.ensureBridge(sessionId)
    await this.waitForRegistration(sessionId, (text) =>
      onProgress({ kind: 'status', text }),
    )

    if (this.pending.has(sessionId)) {
      throw new Error('上一轮生成尚未结束，请等待完成后再提交')
    }

    // 首次使用该会话时先把历史事件回放干净，避免上一轮的 run.done 干扰本轮判定
    await this.drainHistory(sessionId)

    const controller = new AbortController()
    const abort = () => controller.abort()
    signal?.addEventListener('abort', abort)
    const timeout = window.setTimeout(abort, GENERATE_TIMEOUT_MS)

    let settle: (() => void) | undefined
    const chainPromise = new Promise<ClipChain>((resolve, reject) => {
      this.pending.set(sessionId, {
        resolve,
        reject,
        onProgress,
        runId: null,
        acceptRunStart: false,
        settled: false,
      })
      settle = () => {
        const entry = this.pending.get(sessionId)
        if (entry && !entry.settled) {
          entry.settled = true
          entry.reject(new Error('生成已取消'))
        }
      }
      controller.signal.addEventListener('abort', settle)
    })

    // 先订阅再发消息：fz 的事件总线支持 after_id 回放，但顺序订阅更简单可靠
    const streamPromise = streamSessionEvents({
      sessionId,
      afterId: this.lastEventId.get(sessionId) ?? 0,
      signal: controller.signal,
      onEvent: (event) => this.handleBusEvent(sessionId, event),
    }).catch((error: unknown) => {
      const entry = this.pending.get(sessionId)
      if (entry && !entry.settled) {
        entry.settled = true
        entry.reject(new Error(`事件流中断：${errorMessage(error)}`))
      }
    })

    try {
      const parts: Array<Record<string, unknown>> = [
        { type: 'text', text: buildPrompt(request) },
      ]
      for (const image of request.images) {
        parts.push({ type: 'image_url', image_url: { url: image.dataUrl } })
      }
      const body: MessageBody = { content: parts, context_blocks: [] }
      await postJson<PostMessageResponse>(
        `/sessions/${encodeURIComponent(sessionId)}/messages`,
        body,
        controller.signal,
      )
      const submitted = this.pending.get(sessionId)
      if (submitted) submitted.acceptRunStart = true
      onProgress({ kind: 'status', text: '已提交给 Agent，等待生成…' })
      return await chainPromise
    } catch (error) {
      const entry = this.pending.get(sessionId)
      if (entry && !entry.settled) {
        entry.settled = true
        entry.reject(error instanceof Error ? error : new Error(String(error)))
      }
      throw error
    } finally {
      window.clearTimeout(timeout)
      signal?.removeEventListener('abort', abort)
      controller.abort()
      this.pending.delete(sessionId)
      void streamPromise
    }
  }

  dispose(): void {
    this.disposed = true
    for (const bridge of this.bridges.values()) bridge.dispose()
    this.bridges.clear()
    for (const entry of this.pending.values()) {
      if (!entry.settled) {
        entry.settled = true
        entry.reject(new Error('适配层已释放'))
      }
    }
    this.pending.clear()
  }

  // -------------------------------------------------------------------------
  // 内部
  // -------------------------------------------------------------------------

  private emitGlobalStatus(text: string): void {
    // 会话准备阶段的进度没有绑定具体请求，直接打到控制台，便于排查
    console.info('[agent]', text)
  }

  private async resolveSessionId(
    bookKey: string | null,
    onProgress: (event: ProgressEvent) => void,
  ): Promise<string> {
    const key = bookKey ?? SCRATCH_BOOK_KEY
    const known = this.sessionIds.get(key)
    if (known) return known

    if (key === SCRATCH_BOOK_KEY) {
      const sessionId = await ensureScratchSession((text) =>
        onProgress({ kind: 'status', text }),
      )
      this.sessionIds.set(key, sessionId)
      return sessionId
    }

    // 页面刷新后本地已没有 PDF 文件，只能靠 localStorage 里的映射恢复
    const restored = await lookupSessionId(key)
    if (!restored) {
      throw new Error('这本书的后端会话已失效，请重新导入该 PDF 以继续生成动画')
    }
    this.sessionIds.set(key, restored)
    return restored
  }

  private ensureBridge(sessionId: string): FrontendToolBridge {
    const existing = this.bridges.get(sessionId)
    if (existing) return existing
    const bridge = new FrontendToolBridge({
      sessionId,
      onToolCall: async (args) => {
        const entry = this.pending.get(sessionId)
        if (!entry) {
          return { ok: false, error: '当前没有等待中的生成请求，请重新框选后再试' }
        }
        try {
          const chain = validateChain(args)
          if (!entry.settled) {
            entry.settled = true
            entry.resolve(chain)
          }
          // 返回值会原样进入 Agent 上下文，保持简短
          return { ok: true, value: { ok: true, clips: chain.clipUrls.length } }
        } catch (error) {
          return { ok: false, error: errorMessage(error) }
        }
      },
      onStatus: (text) => this.emitGlobalStatus(text),
    })
    this.bridges.set(sessionId, bridge)
    return bridge
  }

  private async waitForRegistration(
    sessionId: string,
    onStatus: (text: string) => void,
  ): Promise<void> {
    const bridge = this.bridges.get(sessionId)
    if (!bridge) throw new Error('工具桥未创建')
    if (bridge.isRegistered) return

    const deadline = Date.now() + REGISTER_WAIT_MS
    while (Date.now() < deadline) {
      if (bridge.isRegistered) return
      await new Promise<void>((resolve) => window.setTimeout(resolve, 100))
    }
    onStatus('白板工具注册超时，Agent 可能无法把片段放回白板')
  }

  /**
   * 把会话的历史事件回放一遍并记录最大 id。
   * fz 的 replay 是同步快照，会一次性到达；空闲一段时间即可认为已追平。
   * 连接没建立起来时不算排空成功，下次仍会重试。
   */
  private async drainHistory(sessionId: string): Promise<void> {
    if (this.drained.has(sessionId)) return

    const controller = new AbortController()
    let opened = false
    let idleTimer = window.setTimeout(() => controller.abort(), DRAIN_CONNECT_MS)
    const bump = () => {
      window.clearTimeout(idleTimer)
      idleTimer = window.setTimeout(() => controller.abort(), DRAIN_IDLE_MS)
    }

    try {
      await streamSessionEvents({
        sessionId,
        afterId: this.lastEventId.get(sessionId) ?? 0,
        signal: controller.signal,
        onOpen: () => {
          opened = true
          bump()
        },
        onEvent: (event) => {
          bump()
          const current = this.lastEventId.get(sessionId) ?? 0
          if (event.id > current) this.lastEventId.set(sessionId, event.id)
        },
      })
    } catch {
      /* 排空失败不致命，后续还有 run_id 过滤兜底 */
    } finally {
      window.clearTimeout(idleTimer)
    }

    if (opened) this.drained.add(sessionId)
  }

  private handleBusEvent(sessionId: string, event: BusEvent): void {
    const current = this.lastEventId.get(sessionId) ?? 0
    if (event.id > current) this.lastEventId.set(sessionId, event.id)

    const entry = this.pending.get(sessionId)
    if (!entry || entry.settled) return

    const data = event.data ?? {}
    const runId = typeof data.run_id === 'string' ? data.run_id : null

    if (event.type === 'run.started') {
      // 只认本轮：消息发出之前到达的 run.started 一律来自历史回放
      if (entry.runId === null && entry.acceptRunStart) {
        entry.runId = runId
        entry.onProgress({ kind: 'status', text: 'Agent 已开始处理…' })
      }
      return
    }

    // 其余事件必须属于本轮，避免历史事件误判
    if (entry.runId !== null && runId !== null && runId !== entry.runId) return

    switch (event.type) {
      case 'message.delta': {
        const text = typeof data.text === 'string' ? data.text : ''
        if (text) entry.onProgress({ kind: 'assistant', delta: text })
        break
      }
      case 'message.completed': {
        const content = typeof data.content === 'string' ? data.content : ''
        if (content.trim()) {
          entry.onProgress({ kind: 'status', text: `Agent 回复：${content.slice(0, 120)}` })
        }
        break
      }
      case 'tool.call': {
        const name = typeof data.name === 'string' ? data.name : '未知工具'
        entry.onProgress({ kind: 'tool', name, phase: 'call' })
        break
      }
      case 'tool.result': {
        const name = typeof data.name === 'string' ? data.name : '未知工具'
        const preview = typeof data.result_preview === 'string' ? data.result_preview : undefined
        entry.onProgress({ kind: 'tool', name, phase: 'result', preview })
        break
      }
      case 'error': {
        const message = typeof data.message === 'string' ? data.message : '后端运行出错'
        entry.settled = true
        entry.reject(new Error(message))
        break
      }
      case 'run.done': {
        if (!entry.settled) {
          entry.settled = true
          entry.reject(
            new Error('本轮对话已结束，但 Agent 没有把动画片段交付到白板（可能渲染失败或未调用放置工具）'),
          )
        }
        break
      }
      default:
        break
    }
  }
}
