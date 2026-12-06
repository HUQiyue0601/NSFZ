/**
 * fz 前端工具桥（WebSocket）。
 *
 * 每个后端会话一条连接，各自注册 `place_animation_clip_<session_id>`。
 * 之所以不共用一条连接：fz 的工具注册表是全局单例，同名工具会被后连接的覆盖，
 * 反向调用也只投递给第一个持有该名字的连接 —— 按会话命名才能避免串页。
 */
import {
  WS_PATH,
  placeToolDescription,
  placeToolFullName,
  placeToolName,
  placeToolParameters,
} from './protocol'
import type { BridgeInbound, ToolCallMessage } from './protocol'

export type ToolCallHandler = (
  args: Record<string, unknown>,
) => Promise<{ ok: true; value: unknown } | { ok: false; error: string }>

export interface BridgeOptions {
  sessionId: string
  onToolCall: ToolCallHandler
  onStatus?: (text: string) => void
}

function socketUrl(): string {
  const scheme = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
  return `${scheme}//${window.location.host}${WS_PATH}`
}

export class FrontendToolBridge {
  private readonly sessionId: string
  private readonly fullName: string
  private readonly onToolCall: ToolCallHandler
  private readonly onStatus: (text: string) => void

  private socket: WebSocket | null = null
  private disposed = false
  private attempt = 0
  private retryTimer: number | null = null
  private registered = false

  constructor(options: BridgeOptions) {
    this.sessionId = options.sessionId
    this.fullName = placeToolFullName(options.sessionId)
    this.onToolCall = options.onToolCall
    this.onStatus = options.onStatus ?? (() => {})
    this.connect()
  }

  /** 工具是否已成功注册到后端（Agent 此时才能看到并调用它）。 */
  get isRegistered(): boolean {
    return this.registered
  }

  private connect(): void {
    if (this.disposed) return
    const socket = new WebSocket(socketUrl())
    this.socket = socket

    socket.onopen = () => {
      this.attempt = 0
      socket.send(
        JSON.stringify({
          type: 'register_tools',
          tools: [
            {
              name: placeToolName(this.sessionId),
              description: placeToolDescription(this.sessionId),
              parameters: placeToolParameters(this.sessionId),
            },
          ],
        }),
      )
    }

    socket.onmessage = (event) => {
      let message: BridgeInbound
      try {
        message = JSON.parse(String(event.data)) as BridgeInbound
      } catch {
        return
      }
      if (message.type === 'registered') {
        this.registered = (message.names ?? []).includes(this.fullName)
        this.onStatus(
          this.registered
            ? `已注册白板工具 ${this.fullName}`
            : `白板工具注册失败（后端未确认 ${this.fullName}）`,
        )
        return
      }
      if (message.type === 'error') {
        this.onStatus(`工具桥错误：${message.message ?? '未知错误'}`)
        return
      }
      if (message.type === 'tool_call') {
        void this.handleToolCall(message)
      }
    }

    socket.onclose = () => {
      this.registered = false
      this.socket = null
      if (this.disposed) return
      // 断连后 fz 会立即把未完成的反向调用判为失败，这里重连并重新注册
      this.attempt += 1
      const delay = Math.min(1000 * 2 ** (this.attempt - 1), 8000)
      this.onStatus(`工具桥断开，${Math.round(delay / 100) / 10}s 后重连`)
      this.retryTimer = window.setTimeout(() => this.connect(), delay)
    }

    socket.onerror = () => {
      // onclose 会紧随其后，这里不重复处理
    }
  }

  private async handleToolCall(message: ToolCallMessage): Promise<void> {
    if (message.name !== this.fullName) {
      // 不属于本会话的工具，交给持有它的连接；这里明确回错误避免 Agent 干等
      this.reply(message.call_id, undefined, `工具 ${message.name} 不属于本连接`)
      return
    }
    try {
      const outcome = await this.onToolCall(message.arguments ?? {})
      if (outcome.ok) this.reply(message.call_id, outcome.value, undefined)
      else this.reply(message.call_id, undefined, outcome.error)
    } catch (error) {
      this.reply(
        message.call_id,
        undefined,
        error instanceof Error ? error.message : String(error),
      )
    }
  }

  private reply(callId: string, result: unknown, error: string | undefined): void {
    const socket = this.socket
    if (!socket || socket.readyState !== WebSocket.OPEN) {
      // 连接已断：后端会在 _cleanup 里立即把这次调用判为失败，不会干等到超时。
      // 但主动断开与后端感知之间有窗口，明确记一笔便于排查。
      this.onStatus(`工具结果未能回传（连接已断开，call_id=${callId}）`)
      return
    }
    socket.send(
      JSON.stringify(
        error === undefined
          ? { type: 'tool_result', call_id: callId, result: result ?? { ok: true } }
          : { type: 'tool_result', call_id: callId, error },
      ),
    )
  }

  dispose(): void {
    this.disposed = true
    this.registered = false
    if (this.retryTimer !== null) {
      window.clearTimeout(this.retryTimer)
      this.retryTimer = null
    }
    const socket = this.socket
    this.socket = null
    if (socket) {
      socket.onclose = null
      socket.onmessage = null
      socket.onerror = null
      socket.onopen = null
      try {
        socket.close()
      } catch {
        /* 已关闭 */
      }
    }
  }
}
