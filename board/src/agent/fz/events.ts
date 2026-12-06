/**
 * fz 的 SSE 事件流读取器。
 *
 * 用 fetch + ReadableStream 而不是 EventSource，原因有三：
 * 1. EventSource 无法携带 AbortSignal，只能靠 close()，与 generate() 的取消语义不好对齐；
 * 2. fz 用 `?after_id=` 断点续传，而 EventSource 自动重连时发的是 `Last-Event-ID` 头，
 *    fz 不读这个头，重连会从头回放；
 * 3. 需要自己管理"收到 run.done 就收尾"的时机。
 */
import { API_BASE } from './protocol'
import type { BusEvent } from './protocol'

interface RawFrame {
  id: number
  event: string
  data: string
}

function parseFrame(block: string): RawFrame | null {
  let id = -1
  let event = 'message'
  const dataLines: string[] = []
  for (const line of block.split('\n')) {
    if (!line || line.startsWith(':')) continue
    const colon = line.indexOf(':')
    if (colon < 0) continue
    const field = line.slice(0, colon)
    // SSE 规定冒号后若紧跟空格要去掉一个空格
    const value = line.slice(colon + 1).replace(/^ /, '')
    if (field === 'id') id = Number.parseInt(value, 10)
    else if (field === 'event') event = value
    else if (field === 'data') dataLines.push(value)
  }
  if (dataLines.length === 0) return null
  return { id, event, data: dataLines.join('\n') }
}

export interface EventStreamOptions {
  sessionId: string
  /** 只接收 id 大于该值的事件（断点续传）。 */
  afterId: number
  signal: AbortSignal
  onEvent: (event: BusEvent) => void
  /** 连接已建立（HTTP 200 且开始读 body）时回调一次。 */
  onOpen?: () => void
}

/**
 * 订阅一个会话的事件流，直到 signal 中止或连接结束。
 * 返回最后收到的事件 id，供下次续传使用。
 */
export async function streamSessionEvents(options: EventStreamOptions): Promise<number> {
  const { sessionId, afterId, signal, onEvent, onOpen } = options
  let lastId = afterId

  const response = await fetch(
    `${API_BASE}/sessions/${encodeURIComponent(sessionId)}/events?after_id=${afterId}`,
    { method: 'GET', headers: { Accept: 'text/event-stream' }, signal },
  )
  if (!response.ok || !response.body) {
    throw new Error(`事件流订阅失败：HTTP ${response.status}`)
  }
  onOpen?.()

  const reader = response.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''

  try {
    for (;;) {
      const { done, value } = await reader.read()
      if (done) break
      buffer += decoder.decode(value, { stream: true })

      let boundary = buffer.indexOf('\n\n')
      while (boundary >= 0) {
        const block = buffer.slice(0, boundary)
        buffer = buffer.slice(boundary + 2)
        const frame = parseFrame(block)
        if (frame) {
          let parsed: BusEvent | null = null
          try {
            parsed = JSON.parse(frame.data) as BusEvent
          } catch {
            parsed = null
          }
          if (parsed && typeof parsed.id === 'number') {
            // 服务端已按 id 单调去重；这里再挡一层，防止代理重放
            if (parsed.id > lastId) {
              lastId = parsed.id
              onEvent(parsed)
            }
          } else if (frame.id > lastId) {
            lastId = frame.id
          }
        }
        boundary = buffer.indexOf('\n\n')
      }
    }
  } catch (error) {
    // 主动 abort 是正常收尾，不算错误
    if (signal.aborted) return lastId
    throw error
  } finally {
    try {
      await reader.cancel()
    } catch {
      /* 已关闭 */
    }
  }

  return lastId
}
