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

async function request<T>(path: string, init: RequestInit): Promise<T> {
  let response: Response
  try {
    response = await fetch(`${API_BASE}${path}`, init)
  } catch (error) {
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
  return request<T>(path, { method: 'POST', body: form, signal })
}
