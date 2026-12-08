/**
 * fz REST 调用的薄封装。错误统一转成带后端 detail 的 Error。
 *
 * ⚠️ 这里**不设任何兜底超时**。`POST /book` 不只是传输：后端会逐页
 * `extract_text` 并抽取全部图片（books.py），图片多的大 PDF 可能跑很久。
 * 任何写死的上限都会把"后端还在正常处理"误报成"后端没响应"。
 *
 * 请求的终止只由调用方的 `signal` 决定（见 App.tsx 的取消按钮）。后端挂死
 * 时由用户主动取消，而不是由这里替用户判断"等够了"。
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
 * "工作区尚未初始化"是网关给**还没有设备 cookie** 的请求的固定回答：
 * 它顺手种下 cookie 但不创建设备（避免扫描器 ping 一下就拉起一套进程）。
 * 浏览器收到后应当立刻重试一次——重试就带着 cookie 了。
 * 不重试的话，首次访问会停在"后端未就绪：工作区尚未初始化，请刷新页面"，必须手动刷新。
 */
const RETRY_DETAIL = '工作区尚未初始化'
const RETRY_DELAY_MS = 120

async function request<T>(path: string, init: RequestInit): Promise<T> {
  const callerSignal = init.signal

  const send = async (): Promise<Response> => {
    try {
      return await fetch(`${API_BASE}${path}`, { ...init })
    } catch (error) {
      // 用户主动取消优先：不能报成"无法连接后端"，否则界面会误导用户去查后端
      if (callerSignal?.aborted) {
        throw new FzHttpError(0, '请求已取消')
      }
      const reason = error instanceof Error ? error.message : String(error)
      throw new FzHttpError(0, `无法连接后端服务（${reason}）。请确认 fz-ctx-manager 已在运行。`)
    }
  }

  let response = await send()
  if (response.status === 401) {
    // 用 clone() 读 detail，原始 response 的 body 还没被消费，可以丢弃重试
    const detail = await readErrorDetail(response.clone())
    if (detail.includes(RETRY_DETAIL)) {
      await new Promise((resolve) => window.setTimeout(resolve, RETRY_DELAY_MS))
      response = await send()
    }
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
  return request<T>(path, { method: 'POST', body: form, signal })
}
