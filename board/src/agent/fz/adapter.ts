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
  TurnRequest,
  TurnResult,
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
import type {
  BusEvent,
  HealthResponse,
  MessageBody,
  ModelInfo,
  PostMessageResponse,
} from './protocol'

/**
 * 单次生成的总超时。
 *
 * 必须**大于** kviz 的单次工具超时（原`register-kviz-mcp.mjs` 写的是
 * `tool_timeout: 900` 秒 = 15 分钟，现在此脚本已删，改为自注册逻辑）：模型渲染一段讲解动画可能连着调好几次
 * kviz 工具，任一次满超时都不该被前端提前掐断 —— 掐断了后端 run 还在继续跑
 * （fz 没有取消接口），用户既拿不到结果，下一轮提交还得先等后端空闲。
 * 60 分钟覆盖 4 次连续满超时的工具调用，足够一条 12 段链的最坏情况。
 *
 * 这只是兜底；用户随时可以点取消。
 */
const GENERATE_TIMEOUT_MS = 60 * 60 * 1000
/** 等待工具桥完成注册的上限。 */
const REGISTER_WAIT_MS = 8000
/** 判定"历史事件已回放完毕"的空闲窗口。 */
const DRAIN_IDLE_MS = 250
/** 等待 SSE 连接建立的上限（超过就不算排空成功）。 */
const DRAIN_CONNECT_MS = 2000
/** 单条片段链的段数上限，避免模型一次塞进过多片段把画布撑爆。 */
const MAX_CLIPS = 12

interface Pending {
  resolve: (result: TurnResult) => void
  reject: (error: Error) => void
  onProgress: (event: ProgressEvent) => void
  runId: string | null
  /**
   * 本轮开始前已知的最大事件 id。id 不大于它的事件一律属于历史回放，直接丢弃。
   * 用 id 而不是"是否已发出消息"来区分本轮与历史，才不会受 SSE 与 POST 两条
   * 连接到达顺序的影响。
   */
  baseline: number
  /** 本轮是否已被上游截断（输出预算耗尽）。 */
  truncated: boolean
  settled: boolean
  /** 本轮的 run.done 是否已经到达（用于收尾时判断尾事件是否读完）。 */
  runDone: boolean
  /** 注册 run.done 到达的回调；已到达时立即同步调用。 */
  onRunDone: (listener: () => void) => void
  /**
   * 已累积的正文。先用 message.delta 拼，message.completed 到达时用全文覆盖。
   *
   * 两条都要：`message.completed` 只在"模型不再调用工具"的终止步发出；
   * 撞上 max_agent_steps 上限时后端只发 error（agent.py:138），正文就只剩增量。
   */
  text: string
  /** 本轮交付的片段链；放置工具回调到达时写入，可早于本轮结束。 */
  chain: ClipChain | null
}

/** 上一轮结束后等待尾事件补齐的上限。 */
const TAIL_WAIT_MS = 3000
/** 轮询后端是否仍在运行的间隔。 */
const RUNNING_POLL_MS = 400
/**
 * 等待上一轮后端 run 结束的上限。
 *
 * 后端最坏要跑 `max_agent_steps`(16) × `tool_timeout`(900s) ≈ 4 小时，
 * 任何固定上限都可能比它短 —— 上限设短了，用户取消后紧接着再提交必然失败，
 * 且没有任何重试路径。所以这里只做"进度反馈 + 可取消"，不做硬性放弃：
 * 真的跑这么久时用户可以自己点取消。
 */
const RUNNING_WAIT_MS = 4 * 60 * 60 * 1000
/** 等待后端空闲时每隔多久重申一次进度（避免用户以为界面卡死）。 */
const RUNNING_NOTICE_MS = 15_000

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error)
}

/**
 * 校验 Agent 回传的片段链。
 *
 * URL 规则由 prompt 约定，这里做"能播且同源"的兜底校验；
 * 不合规时把原因回给 Agent，让它自己纠正后重试。
 *
 * ⚠️ 必须拒绝跨源地址：片段地址来自模型输出，而模型可以被 PDF 正文里的文字诱导
 * （提示注入）。放行跨源地址等于让用户的浏览器去加载任意远程媒体。
 */
function validateChain(args: Record<string, unknown>, sessionId: string): ClipChain {
  // 多标签页打开同一本书时，模型可能调错那一个名字相近的工具。
  // 参数里的 session_id 是第二道闸：不对就回错误让模型自纠，
  // 而不是把片段投到别的页面，或让本轮空等到超时。
  const sessionArg = args.session_id
  if (sessionArg !== sessionId) {
    throw new Error(
      `session_id 必须是 ${sessionId}（当前收到 ${String(sessionArg)}）。` +
        '你可能调用了另一个标签页注册的工具，请改用本页面那个工具重试。',
    )
  }

  const rawUrls = args.clip_urls
  if (!Array.isArray(rawUrls) || rawUrls.length === 0) {
    throw new Error('clip_urls 必须是非空字符串数组')
  }
  if (rawUrls.length > MAX_CLIPS) {
    throw new Error(`clip_urls 最多 ${MAX_CLIPS} 段，当前 ${rawUrls.length} 段`)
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
    if (url.origin !== window.location.origin) {
      throw new Error(`clip_urls 只接受同源地址（${CLIP_PREFIX}/…），不接受外部地址：${raw}`)
    }
    if (!url.pathname.startsWith(`${CLIP_PREFIX}/`)) {
      throw new Error(
        `片段地址必须位于 ${CLIP_PREFIX}/ 之下（/api/assets 下的预览图不是可播放片段）：${raw}`,
      )
    }
    // kviz 渲染产物必然是 .webm；其它扩展名多半是把预览图当成了片段
    if (!url.pathname.toLowerCase().endsWith('.webm')) {
      throw new Error(`片段地址必须以 .webm 结尾（kviz 渲染产物），当前：${raw}`)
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

function buildPrompt(request: TurnRequest): string {
  // 追问：用户说的话原样进历史，不加脚手架 —— 上一轮的框选内容与截图已经在
  // 同一个会话的历史里，模型看得见；再包一层"系统消息"只会污染上下文。
  if (!request.selection) return request.text

  const { rect, images } = request.selection
  const lines = [
    `系统消息：用户在白板上框选了一处内容${images.length > 0 ? '（见附图）' : ''}，请围绕这一知识点搭配动画进行讲解和引导教学。`,
    `框选区域（白板页面坐标）：x=${Math.round(rect.x)}, y=${Math.round(rect.y)}, ` +
      `宽=${Math.round(rect.w)}, 高=${Math.round(rect.h)}`,
  ]
  images.forEach((image, index) => {
    lines.push(`附图 ${index + 1}：${image.label}`)
  })
  if (images.length === 0) {
    // 框到了页面但截不出图（PDF 在本地已失效）。不说明的话，模型会以为自己
    // 应该"看到"这块内容，只能靠坐标瞎猜。
    lines.push(
      '注意：本次没有附图 —— 这本书的 PDF 在用户本地已失效，请基于上面的坐标与文字需求回答，需要原文时用 read_book 查。',
    )
  }
  lines.push('', `用户消息：${request.text}`, '')
  lines.push('如果这一点适合用动画讲清楚：渲染片段后调用白板放置工具把片段交给用户。')
  lines.push('如果用户只是在提问、或这段内容不适合动画：直接用文字回答即可，不必调用放置工具。')
  return lines.join('\n')
}

export class FzAgentAdapter implements AgentPort {
  private readonly bridges = new Map<string, FrontendToolBridge>()
  private readonly pending = new Map<string, Pending>()
  private readonly lastEventId = new Map<string, number>()
  private readonly sessionIds = new Map<string, string>()
  /** 每个会话本轮的 run.done 标记器，供 consumeTail 判断尾事件是否读完。 */
  private readonly runDoneMarkers = new Map<string, () => void>()
  private disposed = false

  async checkReady(): Promise<{ ok: boolean; detail: string; warning?: string }> {
    try {
      const health = await getJson<HealthResponse>('/health')
      if (health.models === 0) {
        return { ok: false, detail: '后端尚未配置模型，请先在 fz-ctx-manager 里配置 .env 或 POST /api/models' }
      }
      const detail = `后端就绪：${health.models} 个模型，${health.sessions} 个会话`
      // 思考模式的推理过程计入输出预算，预算太小会直接截断成空回复。
      // `thinking: null` 表示"不传、由服务端默认决定"，多数端点默认开启思考，
      // 所以 null 也必须纳入检查 —— 只判 true 会漏掉最常见的那种配置。
      const models = await getJson<ModelInfo[]>('/models').catch(() => [] as ModelInfo[])
      // fz 是 demo，接口形状可能变：非数组时跳过告警，而不是让整次检查失败
      // （否则会在 /health 正常的情况下误报"后端未就绪"）
      const risky = Array.isArray(models)
        ? models.filter(
            (model) => model.thinking !== false && model.max_output_tokens < 8000,
          )
        : []
      if (risky.length > 0) {
        const names = risky.map((model) => `${model.name}(${model.max_output_tokens})`).join('、')
        return {
          ok: true,
          detail,
          warning: `思考模式模型的输出预算偏小（${names}），推理过程会挤占预算导致回复被截断，建议调到 8000 以上`,
        }
      }
      return { ok: true, detail }
    } catch (error) {
      return { ok: false, detail: errorMessage(error) }
    }
  }

  async ensureBookSession(book: BookUpload): Promise<void> {
    const onStatus = (text: string) => this.emitGlobalStatus(text)
    const { sessionId } = await ensureSessionForBook(book, onStatus)
    // 换书：释放上一本书的工具桥。否则每换一本书就多一条常驻 WS 连接和一个
    // 工具描述，模型看到的工具表不断膨胀、越来越容易选错。
    for (const [key, bound] of this.sessionIds) {
      // 只保留当前会话那一份。原来的条件是 `key === book.key || bound !== sessionId`，
      // 而"别的书"恰好满足 bound !== sessionId —— 于是全部被 continue 跳过，
      // 桥永远不释放，旧会话的放置工具一直留在全局工具表里。
      if (bound === sessionId) continue
      this.bridges.get(bound)?.dispose()
      this.bridges.delete(bound)
      this.sessionIds.delete(key)
      this.lastEventId.delete(bound)
      this.runDoneMarkers.delete(bound)
      onStatus(`已释放旧会话 ${bound} 的工具桥`)
    }
    this.sessionIds.set(book.key, sessionId)
    this.ensureBridge(sessionId)
    // 导入书籍时注册不上不算失败：PDF 仍可本地查看，只是无法生成动画。
    await this.waitForRegistration(sessionId, onStatus).catch((error: unknown) => {
      onStatus(`白板工具注册失败（${errorMessage(error)}），生成动画可能不可用`)
    })
  }

  async converse(
    request: TurnRequest,
    onProgress: (event: ProgressEvent) => void,
    signal?: AbortSignal,
  ): Promise<TurnResult> {
    if (this.disposed) throw new Error('适配层已释放')
    // 前置阶段（解析会话、等注册、等后端空闲、排空历史）都可能耗时数秒到数十秒，
    // 必须从一开始就响应取消 —— 否则用户点了"取消"之后 UI 会假死到超时。
    const throwIfAborted = () => {
      if (signal?.aborted) throw new Error('生成已取消')
    }
    throwIfAborted()

    const sessionId = await this.resolveSessionId(request.bookKey, onProgress, signal)
    throwIfAborted()
    this.ensureBridge(sessionId)
    try {
      await this.waitForRegistration(sessionId, (text) =>
        onProgress({ kind: 'status', text }),
      signal,
      )
    } catch (error) {
      // 注册不上只意味着"交付不了动画"，文字回答仍然可用 —— 追问场景不能因为
      // 工具桥没连上就整轮失败。取消除外，它必须原样抛出去。
      if (signal?.aborted) throw error
      onProgress({
        kind: 'status',
        text: `白板工具未就绪（${errorMessage(error)}），本轮只能文字回答`,
      })
    }
    throwIfAborted()

    if (this.pending.has(sessionId)) {
      throw new Error('上一轮生成尚未结束，请等待完成后再提交')
    }

    // 上一次 generate 可能被取消/超时，但后端的 run 还在跑（fz 没有取消接口）。
    // 此时直接发消息会吃 409，必须先等后端真正空闲。
    await this.waitForBackendIdle(sessionId, onProgress, signal)
    throwIfAborted()

    // 每轮都重新排空历史、确立基线。只在首轮排空是不够的：上一轮在工具回调
    // 到达时就 settle 并关闭了事件流，它的 tool.result / run.done 尾事件往往还没被
    // 消费。基线偏低会让这些旧事件被当成本轮事件，run.done 直接把本轮判为"未交付"。
    const drained = await this.drainHistory(sessionId)
    if (!drained) {
      throw new Error('无法订阅后端事件流（会话事件基线未确立），请确认 fz-ctx-manager 正在运行后重试')
    }
    throwIfAborted()
    const baseline = this.lastEventId.get(sessionId) ?? 0

    const controller = new AbortController()
    const abort = () => controller.abort()
    signal?.addEventListener('abort', abort)
    // 超时与用户取消走同一个 controller，但错误信息要能区分：超时说明后端还在
    // 继续跑（下一轮提交会先等它空闲），取消则是用户主动放弃。
    let timedOut = false
    const timeout = window.setTimeout(() => {
      timedOut = true
      controller.abort()
    }, GENERATE_TIMEOUT_MS)

    let settle: (() => void) | undefined
    const runDoneListeners: Array<() => void> = []
    const chainPromise = new Promise<TurnResult>((resolve, reject) => {
      this.pending.set(sessionId, {
        resolve,
        reject,
        onProgress,
        runId: null,
        baseline,
        truncated: false,
        settled: false,
        runDone: false,
        text: '',
        chain: null,
        onRunDone: (listener) => {
          if (!runDoneListeners.includes(listener)) runDoneListeners.push(listener)
        },
      })
      // run.done 到达时通知收尾方（consumeTail），不必等满兜底超时
      this.runDoneMarkers.set(sessionId, () => {
        const current = this.pending.get(sessionId)
        if (!current || current.runDone) return
        current.runDone = true
        for (const listener of runDoneListeners.splice(0)) listener()
      })
      settle = () => {
        const entry = this.pending.get(sessionId)
        if (entry && !entry.settled) {
          entry.settled = true
          entry.reject(
            new Error(
              timedOut
                ? '生成超时：后端仍在继续渲染这一轮，请稍后再提交（会先等它空闲）。'
                : '生成已取消',
            ),
          )
        }
      }
      controller.signal.addEventListener('abort', settle)
    })
    // postJson 抛错时 chainPromise 会被 reject 但没人 await 它，补一个兜底避免
    // unhandledrejection；真正的错误仍会从下面的 try/catch 抛出。
    void chainPromise.catch(() => {})

    // 先订阅再发消息：fz 的事件总线支持 after_id 回放，但顺序订阅更简单可靠
    const streamPromise = streamSessionEvents({
      sessionId,
      afterId: baseline,
      signal: controller.signal,
      onEvent: (event) => this.handleBusEvent(sessionId, event),
    }).then(() => {
      // 流"正常结束"（服务端关闭、代理按空闲掐断）不会走 catch。不在这里结算，
      // 本轮会一直挂到 60 分钟总超时，界面停在"处理中"。
      const entry = this.pending.get(sessionId)
      if (entry && !entry.settled) {
        entry.settled = true
        entry.reject(new Error('事件流已断开（后端关闭了连接），本轮结果未知'))
      }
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
      for (const image of request.selection?.images ?? []) {
        parts.push({ type: 'image_url', image_url: { url: image.dataUrl } })
      }
      const body: MessageBody = { content: parts, context_blocks: [] }
      await postJson<PostMessageResponse>(
        `/sessions/${encodeURIComponent(sessionId)}/messages`,
        body,
        controller.signal,
      )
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
      // 结算后不能立刻断开：后端还会补发 tool.result / message.completed / run.done。
      // 不读完就断开，lastEventId 会停在半截，下一轮的基线随之偏低（B1 的根因）。
      await this.consumeTail(sessionId, streamPromise, controller)
      this.pending.delete(sessionId)
      this.runDoneMarkers.delete(sessionId)
    }
  }

  /** 旧路径：只关心片段链的调用方。语义等价于 converse，且本轮必须有片段。 */
  async generate(
    request: GenerateRequest,
    onProgress: (event: ProgressEvent) => void,
    signal?: AbortSignal,
  ): Promise<ClipChain> {
    const result = await this.converse(
      {
        bookKey: request.bookKey,
        text: request.userRequirement,
        selection: { rect: request.selectedRect, images: request.images },
      },
      onProgress,
      signal,
    )
    if (!result.clip) throw new Error('本轮没有交付动画片段')
    return result.clip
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
    signal?: AbortSignal,
  ): Promise<string> {
    const key = bookKey ?? SCRATCH_BOOK_KEY
    const known = this.sessionIds.get(key)
    if (known) return known

    if (key === SCRATCH_BOOK_KEY) {
      const sessionId = await ensureScratchSession(
        (text) => onProgress({ kind: 'status', text }),
        signal,
      )
      this.sessionIds.set(key, sessionId)
      return sessionId
    }

    // 页面刷新后本地已没有 PDF 文件，只能靠 localStorage 里的映射恢复
    const restored = await lookupSessionId(key, signal)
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
        if (entry.settled) {
          // 本轮已被取消/超时结算：不能谎报成功，否则模型以为片段已经放到白板上了
          return { ok: false, error: '本轮已取消，片段未放到白板' }
        }
        try {
          const chain = validateChain(args, sessionId)
          // 交付即上报：卡片可以立刻出现，但本轮**不在这里结束** ——
          // 后端在工具回调之后还会补发正文与 run.done（见 converse 的两段式结算）。
          entry.chain = chain
          entry.onProgress({ kind: 'clip', chain })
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
    signal?: AbortSignal,
  ): Promise<void> {
    const bridge = this.bridges.get(sessionId)
    if (!bridge) throw new Error('工具桥未创建')
    if (bridge.isRegistered) return

    const deadline = Date.now() + REGISTER_WAIT_MS
    while (Date.now() < deadline) {
      if (signal?.aborted) throw new Error('生成已取消')
      if (this.disposed) throw new Error('适配层已释放')
      if (bridge.isRegistered) return
      await new Promise<void>((resolve) => window.setTimeout(resolve, 100))
    }
    // 注册不上就意味着 Agent 看不到放置工具，本轮必然以"未交付"失败。
    // 直接抛出比让用户等满 10 分钟超时更诚实。
    onStatus('白板工具注册超时')
    throw new Error('白板工具注册超时，Agent 无法把片段放回白板。请确认 fz-ctx-manager 的 /ws/frontend 可达后重试')
  }

  /**
   * 等后端这个会话真正空闲。
   *
   * fz 没有取消 run 的接口：前端取消或超时后，后端的 run 仍会跑完。此时直接发
   * 消息会吃 409，而且上一轮的尾事件还会污染下一轮的基线。
   */
  private async waitForBackendIdle(
    sessionId: string,
    onProgress: (event: ProgressEvent) => void,
    signal?: AbortSignal,
  ): Promise<void> {
    const deadline = Date.now() + RUNNING_WAIT_MS
    const startedAt = Date.now()
    let lastNoticeAt = 0
    for (;;) {
      if (signal?.aborted) throw new Error('生成已取消')
      if (this.disposed) throw new Error('适配层已释放')
      let running = false
      try {
        const detail = await getJson<{ running?: boolean }>(
          `/sessions/${encodeURIComponent(sessionId)}`,
          signal,
        )
        running = detail.running === true
      } catch (error) {
        // ⚠️ 取消必须原样抛出：吞掉 AbortError 会让"已取消"的 UI 继续跑下去。
        if (signal?.aborted) throw new Error('生成已取消')
        // 其它错误（网络抖动等）不能当作"空闲"放行 —— 后端 run 可能还在跑，
        // 放行会吃 409 并让上一轮的尾事件污染本轮基线。
        throw error instanceof Error ? error : new Error(String(error))
      }
      if (!running) return
      const now = Date.now()
      if (now - lastNoticeAt >= RUNNING_NOTICE_MS) {
        lastNoticeAt = now
        const waited = Math.round((now - startedAt) / 1000)
        onProgress({
          kind: 'status',
          text: `上一轮生成仍在后端收尾，已等待 ${waited}s（后端无法中途取消，可点"取消生成"放弃）`,
        })
      }
      if (now >= deadline) {
        throw new Error('上一轮生成长时间未结束，请稍后重试')
      }
      await new Promise<void>((resolve) => window.setTimeout(resolve, RUNNING_POLL_MS))
    }
  }

  /**
   * 结算后把本轮剩余的尾事件读完，再断开事件流。
   *
   * 工具回调到达即代表用户已经拿到片段，但后端还会补发 tool.result /
   * message.completed / run.done。不读完就 abort，lastEventId 会停在半截，
   * 下一轮按 after_id 回放时这些旧事件会被当成本轮事件。
   *
   * 收尾条件是「本轮 run.done 已到」或「空闲 DRAIN_IDLE_MS」—— 后端 SSE 永不
   * 自行结束（靠 is_disconnected），所以不能干等 streamPromise；固定等满
   * TAIL_WAIT_MS 会让每一轮都白等几秒，而 run.done 通常赶不上那个窗口。
   */
  private async consumeTail(
    sessionId: string,
    streamPromise: Promise<unknown>,
    controller: AbortController,
  ): Promise<void> {
    const entry = this.pending.get(sessionId)
    const finished = new Promise<void>((resolve) => {
      if (entry?.runDone) {
        resolve()
        return
      }
      const timer = window.setTimeout(resolve, TAIL_WAIT_MS)
      entry?.onRunDone(() => {
        window.clearTimeout(timer)
        resolve()
      })
    })
    await Promise.race([finished, streamPromise])
    controller.abort()
  }

  /**
   * 把会话的历史事件回放一遍并记录最大 id，返回是否成功确立了基线。
   * fz 的 replay 是同步快照，会一次性到达；空闲一段时间即可认为已追平。
   */
  private async drainHistory(sessionId: string): Promise<boolean> {
    const controller = new AbortController()
    let opened = false
    let idleTimer = window.setTimeout(() => controller.abort(), DRAIN_CONNECT_MS)
    const bump = () => {
      window.clearTimeout(idleTimer)
      idleTimer = window.setTimeout(() => controller.abort(), DRAIN_IDLE_MS)
    }

    const known = this.lastEventId.get(sessionId) ?? 0
    let sawEvent = false
    try {
      await streamSessionEvents({
        sessionId,
        afterId: known,
        signal: controller.signal,
        onOpen: () => {
          opened = true
          bump()
        },
        onEvent: (event) => {
          bump()
          sawEvent = true
          const current = this.lastEventId.get(sessionId) ?? 0
          if (event.id > current) this.lastEventId.set(sessionId, event.id)
        },
      })
    } catch {
      /* 连接失败：opened 仍为 false，调用方会拒绝本轮 */
    } finally {
      window.clearTimeout(idleTimer)
    }

    // fz 的事件 id 是 `itertools.count(1)`，**不落盘**，而且 `Session.from_dict`
    // 不会恢复 `bus`（见 sessions.py:24/36-43，`to_dict` 不含 bus）—— 重启后
    // 事件总线是全新的空 EventBus，seq 从 1 重新开始。board 记着的 lastEventId
    // 还是旧的高值，按 after_id 订阅会被后端全部丢弃（id <= after_id），本轮
    // 静默挂到超时。所以"排空时一条事件都没收到"要再确认一次后端是否重启过。
    if (opened && known > 0 && !sawEvent) {
      const reset = await this.probeRestart(sessionId)
      if (reset) return this.drainHistory(sessionId)
    }

    return opened
  }

  /**
   * 探测后端是否重启过（事件 id 空间重置）。
   *
   * 从 after_id=0 重新回放一次，比较回放里的**最大** id 与已知值：
   *   - 后端没重启：回放包含本会话全部历史，maxId >= known（已知值正是从历史
   *     里读到的），因此不会误判。
   *   - 后端重启过：总线是全新的，历史要么为空（maxId = 0），要么只含重启后
   *     新发的少量事件（maxId 远小于 known），两者都满足 maxId < known。
   *
   * ⚠️ 不能用 minId 做判据 —— 只要会话有 ≥2 条历史事件，minId（通常就是 1）
   * 就必然小于 known，会让**每一轮**都误判为重启并全量重排。
   *
   * 返回 true 表示调用方应重置基线后重试。
   */
  private async probeRestart(sessionId: string): Promise<boolean> {
    const known = this.lastEventId.get(sessionId) ?? 0
    if (known === 0) return false
    const controller = new AbortController()
    let idleTimer = window.setTimeout(() => controller.abort(), DRAIN_CONNECT_MS)
    const bump = () => {
      window.clearTimeout(idleTimer)
      idleTimer = window.setTimeout(() => controller.abort(), DRAIN_IDLE_MS)
    }
    let maxId = 0
    try {
      await streamSessionEvents({
        sessionId,
        afterId: 0,
        signal: controller.signal,
        onOpen: bump,
        onEvent: (event) => {
          bump()
          if (event.id > maxId) maxId = event.id
        },
      })
    } catch {
      return false
    } finally {
      window.clearTimeout(idleTimer)
    }
    // 回放追不平已知值 → 后端 seq 重置过（历史为空时 maxId 保持 0）
    if (maxId < known) {
      this.lastEventId.set(sessionId, 0)
      return true
    }
    return false
  }

  private handleBusEvent(sessionId: string, event: BusEvent): void {
    const current = this.lastEventId.get(sessionId) ?? 0
    if (event.id > current) this.lastEventId.set(sessionId, event.id)

    const entry = this.pending.get(sessionId)
    if (!entry) return

    // 历史回放：id 不大于本轮基线的事件一律丢弃。
    if (event.id <= entry.baseline) return

    const data = event.data ?? {}
    const runId = typeof data.run_id === 'string' ? data.run_id : null

    // 本轮 run.done 必须被看见 —— 即使本轮已经结算（工具回调到达），
    // 收尾仍要等它才能确认尾事件读完。所以这个判断放在 settled 检查之前。
    if (event.type === 'run.done' && entry.runId !== null && runId === entry.runId) {
      this.runDoneMarkers.get(sessionId)?.()
    }
    // run.started 同样要放在 settled 之前：工具回调（WS 通道）可能先于本轮
    // run.started 的 SSE 帧到达，此时 entry 已 settle，若不在这里记录 runId，
    // 上面的 run.done 判断永远不成立，consumeTail 会退回兜底超时。
    if (event.type === 'run.started' && entry.runId === null) {
      entry.runId = runId
    }

    if (entry.settled) return

    if (event.type === 'run.started') {
      entry.onProgress({ kind: 'status', text: 'Agent 已开始处理…' })
      return
    }

    // 本轮 run.started 到达之前，任何终止事件都不属于本轮：
    // 上一轮被取消/超时后，后端仍会把它的 run.done 补发出来；排空窗口没追上时
    // 这些事件 id 会大于本轮基线。只有认准本轮 run_id 才不会把上一轮判成本轮失败。
    if (entry.runId === null) return
    if (runId !== null && runId !== entry.runId) return

    switch (event.type) {
      case 'message.delta': {
        const text = typeof data.text === 'string' ? data.text : ''
        if (text) {
          // 累积正文：message.completed 可能根本不发（例如撞上 max_agent_steps）
          entry.text += text
          entry.onProgress({ kind: 'assistant', delta: text })
        }
        break
      }
      case 'reasoning.delta': {
        const text = typeof data.text === 'string' ? data.text : ''
        if (text) entry.onProgress({ kind: 'reasoning', delta: text })
        break
      }
      case 'message.truncated': {
        // 输出预算耗尽：本轮不算正常完成，最终 run.done 的报错要能指出原因
        entry.truncated = true
        const hint =
          typeof data.hint === 'string' && data.hint
            ? data.hint
            : '输出达到上限被截断'
        const preview =
          typeof data.content_preview === 'string' ? data.content_preview : undefined
        entry.onProgress({ kind: 'truncated', hint, preview })
        break
      }
      case 'message.completed': {
        const content = typeof data.content === 'string' ? data.content : ''
        // 以服务端最终全文为准（覆盖增量拼接可能产生的重复/缺漏）
        if (content) entry.text = content
        if (data.truncated === true && !entry.truncated) {
          // 兜底：某些实现只带 completed.truncated 而不发独立事件
          entry.truncated = true
          entry.onProgress({
            kind: 'truncated',
            hint: '输出达到上限被截断',
            preview: content.slice(0, 200),
          })
        }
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
        entry.onProgress({ kind: 'error', message })
        entry.settled = true
        // 端口契约：只有"既没正文也没片段"才算失败。走到 error 的路径包括
        // max_agent_steps 上限、运行被取消、后端异常 —— 前两种通常已经交付了
        // 片段或半段正文，直接 reject 会让用户看着白板上的卡片却被提示"失败"。
        if (entry.chain || entry.text.trim()) {
          entry.resolve({
            text: entry.text.trim(),
            clip: entry.chain ?? undefined,
            truncated: entry.truncated,
          })
          break
        }
        entry.reject(new Error(message))
        break
      }
      case 'run.done': {
        if (!entry.settled) {
          entry.settled = true
          const text = entry.text.trim()
          if (!text && !entry.chain) {
            // 既没说话也没交付片段，才算失败
            entry.reject(
              new Error(
                entry.truncated
                  ? '本轮输出被截断（输出预算耗尽），Agent 既没有回答也没有交付动画。请调大后端模型的 max_output_tokens 后重试'
                  : '本轮对话已结束，但没有收到任何回答（可能渲染失败或模型空回复）',
              ),
            )
            break
          }
          entry.resolve({
            text,
            clip: entry.chain ?? undefined,
            truncated: entry.truncated,
          })
        }
        break
      }
      default:
        break
    }
  }
}
