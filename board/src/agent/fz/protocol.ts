/**
 * fz-ctx-manager 的协议常量与原始 DTO。
 *
 * ⚠️ 这是 board 里**唯一**知道 fz 接口形状的文件。fz 目前是 demo，
 * 接口一旦变化，只需要改这个文件 + `adapter.ts`，其余代码不受影响。
 *
 * 约定：所有路径都是相对路径，由 Vite dev proxy 转发到 fz（见 vite.config.ts），
 * 生产环境需要一个等价的网关。
 */

/** REST 前缀。 */
export const API_BASE = '/api'

/** 前端工具桥的 WebSocket 路径。 */
export const WS_PATH = '/ws/frontend'

/** 片段静态资源前缀，由 Vite proxy 转发到 `kviz serve`。 */
export const CLIP_PREFIX = '/kviz'

// ---------------------------------------------------------------------------
// 请求体
// ---------------------------------------------------------------------------

export interface CreateSessionBody {
  title: string
  model_id?: string | null
}

export interface MessageBody {
  content: string | Array<Record<string, unknown>>
  context_blocks?: Array<Record<string, unknown>>
  model_id?: string | null
}

// ---------------------------------------------------------------------------
// 响应体（只声明 board 实际读取的字段；未知字段一律忽略）
// ---------------------------------------------------------------------------

export interface HealthResponse {
  ok: boolean
  models: number
  sessions: number
  tools: string[]
  frontend: { connections: number; tools: string[] }
}

export interface SessionMeta {
  id: string
  title: string
  created_at: number
  book_id: string | null
  model_id: string | null
  message_count: number
  has_summary: boolean
}

/** `GET /api/models` 的单项（只声明 board 实际读取的字段）。 */
export interface ModelInfo {
  id: string
  name: string
  max_output_tokens: number
  /** 思考模式开关；null 表示不传、由服务端默认决定。 */
  thinking: boolean | null
  reasoning_effort?: string | null
}

export interface PostMessageResponse {
  accepted: boolean
  model_id: string
  events_url: string
}

/** SSE 帧的 data 部分。 */
export interface BusEvent {
  id: number
  type: string
  ts: number
  data: Record<string, unknown>
}

// ---------------------------------------------------------------------------
// 前端工具桥（WS）消息
// ---------------------------------------------------------------------------

/** 前端 → 后端：注册工具。 */
export interface RegisterToolsMessage {
  type: 'register_tools'
  tools: Array<{
    name: string
    description: string
    parameters: Record<string, unknown>
  }>
}

/** 前端 → 后端：回填工具结果。 */
export interface ToolResultMessage {
  type: 'tool_result'
  call_id: string
  result?: unknown
  error?: string
}

/** 后端 → 前端：Agent 发起反向调用。 */
export interface ToolCallMessage {
  type: 'tool_call'
  call_id: string
  name: string
  arguments: Record<string, unknown>
}

/** 后端 → 前端：注册结果 / 错误。 */
export interface BridgeAckMessage {
  type: 'registered' | 'error'
  names?: string[]
  message?: string
}

export type BridgeInbound = ToolCallMessage | BridgeAckMessage

// ---------------------------------------------------------------------------
// board 注册给 Agent 的工具契约
// ---------------------------------------------------------------------------

/**
 * 工具基名。实际注册名是 `place_animation_clip_<session_id>_<tabId>`。
 *
 * fz 的工具注册表是**全局单例**（按名字覆盖，反向调用只投递给第一个持有该名字的连接），
 * 所以必须按会话命名，否则多本书会互相串。
 *
 * 再加上每标签页的随机后缀：两个标签页打开同一本书时 session_id 相同，
 * 只按会话命名仍会撞名 —— 后注册的页拿不到回调，正确的那页会一直等到超时。
 *
 * ⚠️ 后缀只是"不撞名"，模型仍可能选错：同一本书在两个标签页里会同时存在两个
 * 名字极相似的工具，描述里又没说要调哪个。所以工具描述会显式写出本连接的全名，
 * 并要求参数带 session_id 由前端二次校验 —— 选错时前端会回错误让模型自纠，
 * 而不是把片段投到别的标签页或让本轮空等到超时。
 */
export const PLACE_TOOL_BASE = 'place_animation_clip'

/** 每个页面加载时生成一次，用于区分同一本书在多个标签页里的注册。 */
const TAB_ID = Math.random().toString(36).slice(2, 8)

export function placeToolName(sessionId: string): string {
  return `${PLACE_TOOL_BASE}_${sessionId}_${TAB_ID}`
}

/** fz 会给未带前缀的工具名加 `frontend_`，描述里要写模型实际看到的全名。 */
export function placeToolFullName(sessionId: string): string {
  const name = placeToolName(sessionId)
  return name.startsWith('frontend_') ? name : `frontend_${name}`
}

/**
 * 工具描述。这里的 URL 规则是 board 与 kviz 之间**唯一**的耦合点，
 * 且它以 prompt 形式存在而非代码常量 —— kviz 改端口/换存储时 board 无需改动。
 */
export function placeToolDescription(sessionId: string): string {
  const fullName = placeToolFullName(sessionId)
  return [
    '把已经渲染完成的动画片段放到用户白板上。必须在片段渲染完成之后调用，且每个知识点只调用一次。',
    '',
    `⚠️ 只调用名为 \`${fullName}\` 的这一个工具。工具名里带有会话与页面标识，`,
    '同名书在多个标签页里会各有一个名字相近的工具，调错会把片段投到别的页面。',
    `调用时必须把 session_id 填成 \`${sessionId}\`，否则会被拒绝。`,
    '',
    `clip_urls 必须是 ${CLIP_PREFIX}/<kviz会话名>/clips/<四位片段号>/clip.webm 形式的相对路径，`,
    '按播放顺序排列（片段之间首末帧相接，直接顺序播放即可，不要交叉淡化）。',
    '这些地址由 kviz 渲染工具返回的会话名与片段号拼出，不要凭空编造。',
    '',
    '⚠️ 绝对不要把 /api/assets/ 下的地址当作片段：那是 kviz_preview 抽出的单帧预览图（.png），',
    '不是可播放的动画片段，传入会被拒绝。片段地址只可能来自 kviz 的渲染产物，且必然以 .webm 结尾。',
    '',
    'explanation 是配合动画的讲解文字，建议用字幕替代explanation的功能（必要时仍可用explanation说明）。',
    'duration 是整条链的总时长（秒），等于各片段时长之和。',
  ].join('\n')
}

export function placeToolParameters(sessionId: string): Record<string, unknown> {
  return {
    type: 'object',
    properties: {
      session_id: {
        type: 'string',
        const: sessionId,
        description: `固定填 ${sessionId}，用于确认调用的是当前白板页面`,
      },
      clip_urls: {
        type: 'array',
        items: { type: 'string' },
        minItems: 1,
        maxItems: 12,
        description: `按播放顺序排列的片段地址，形如 ${CLIP_PREFIX}/demo/clips/0001/clip.webm`,
      },
      explanation: { type: 'string', description: '配合动画的中文讲解文字' },
      duration: { type: 'number', description: '整条链总时长（秒）' },
      title: { type: 'string', description: '可选标题' },
    },
    required: ['session_id', 'clip_urls', 'explanation', 'duration'],
    additionalProperties: false,
  }
}
