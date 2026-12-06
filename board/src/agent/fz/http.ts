/**
 * fz REST 调用的薄封装。错误统一转成带后端 detail 的 Error。
 */
import { API_BASE } from './protocol'

/** 后端 4xx/5xx 时抛出的错误，携带状态码。 */
export class FzHttpError extends Error {
  readonly status: number

  constructor(status: number, message: string) {
    super(message)
    this.name = 'FzHttpError'
    this.status = status
  }
}

async function readErrorDetail(response: Response): Promise<string> {
  try {
    const text = await response.text()
    if (!text) return response.statusText || `HTTP ${response.status}`
    try {
      const parsed: unknown = JSON.parse(text)
      if (parsed && typeof parsed === 'object' && 'detail' in parsed) {
        const detail = (parsed as { detail: unknown }).detail
        if (typeof detail === 'string') return detail
        return JSON.stringify(detail)
      }
    } catch {
      /* 非 JSON 响应，原样返回文本 */
    }
    return text.slice(0, 400)
  } catch {
    return response.statusText || `HTTP ${response.status}`
  }
}

/**
 * 普通 REST 请求的兜底超时。
 *
 * 后端 accept 连接但不响应时（fz 是 demo，可能卡在同步 IO 上），没有超时会让
 * 「导入书籍」和「生成」永久挂在 busy=true，而界面上没有取消入口。
 */
const REQUEST_TIMEOUT_MS = 60_000

/**
 * 上传书籍的超时。
 *
 * `POST /book` 不只是传输：后端会逐页 extract_text 并抽取全部图片
 * （books.py），图片多的 PDF 可能跑几分钟。用普通 REST 的 60s 会误报
 * "后端响应超时…请确认 fz 仍在运行"，而会话其实已经建好、书也传完了。
 */
const UPLOAD_TIMEOUT_MS = 10 * 60_000

/** 组合调用方 signal 与兜底超时；老浏览器没有 AbortSignal.any 时退回单一 signal。 */
function withTimeout(signal: AbortSignal | null | undefined, ms: number): AbortSignal {
  const fallback = AbortSignal.timeout(ms)
  if (!signal) return fallback
  // AbortSignal.any 需要 Chrome 116+ / Safari 17.4+，超出 Vite 默认 target
  if (typeof AbortSignal.any === 'function') return AbortSignal.any([signal, fallback])
  return signal
}

async function request<T>(path: string, init: RequestInit, timeoutMs = REQUEST_TIMEOUT_MS): Promise<T> {
  const callerSignal = init.signal
  const signal = withTimeout(callerSignal, timeoutMs)

  let response: Response
  try {
    response = await fetch(`${API_BASE}${path}`, { ...init, signal })
  } catch (error) {
    // 用户主动取消优先：不能报成"无法连接后端"，否则界面会误导用户去查后端
    if (callerSignal?.aborted) {
      throw new FzHttpError(0, '请求已取消')
    }
    if (signal.aborted) {
      throw new FzHttpError(
        0,
        `后端响应超时（${Math.round(timeoutMs / 1000)}s 未返回）。请确认 fz-ctx-manager 仍在运行。`,
      )
    }
    const reason = error instanceof Error ? error.message : String(error)
    throw new FzHttpError(0, `无法连接后端服务（${reason}）。请确认 fz-ctx-manager 已在运行。`)
  }
  if (!response.ok) {
    throw new FzHttpError(response.status, await readErrorDetail(response))
  }
  if (response.status === 204) return undefined as T
  return (await response.json()) as T
}

export function getJson<T>(path: string, signal?: AbortSignal): Promise<T> {
  return request<T>(path, { method: 'GET', signal })
}

export function postJson<T>(path: string, body: unknown, signal?: AbortSignal): Promise<T> {
  return request<T>(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
    signal,
  })
}

export function postForm<T>(path: string, form: FormData, signal?: AbortSignal): Promise<T> {
  return request<T>(path, { method: 'POST', body: form, signal }, UPLOAD_TIMEOUT_MS)
}
