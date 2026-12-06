/**
 * Agent 端口的装配点。
 *
 * 通过 `VITE_AGENT_BACKEND` 选择实现：
 * - `fz`（默认）：连接 fz-ctx-manager + kviz 的真实链路
 * - `mock`：离线演示，不依赖任何后端
 *
 * 之所以做成工厂而不是在 App.tsx 里 import 某个具体实现，是为了让
 * "换后端"这件事只影响这一个文件。
 */
import type { AgentPort } from './port'
import { MockAgentAdapter } from './mockAdapter'
import { FzAgentAdapter } from './fz/adapter'

export type AgentBackend = 'fz' | 'mock'

function readBackend(): AgentBackend {
  const raw = import.meta.env.VITE_AGENT_BACKEND
  return raw === 'mock' ? 'mock' : 'fz'
}

export function createAgentPort(backend: AgentBackend = readBackend()): AgentPort {
  return backend === 'mock' ? new MockAgentAdapter() : new FzAgentAdapter()
}

let singleton: AgentPort | null = null

/**
 * 全应用共享的那一份端口。
 *
 * React 19 的 StrictMode 会把 `useState` 初始化器调用两次，若每次都新建适配层，
 * 会多出一份永远没人用的实例（它也会开 WS / SSE 连接）。这里用模块级单例兜住。
 */
export function getAgentPort(): AgentPort {
  singleton ??= createAgentPort()
  return singleton
}

/**
 * 释放并丢弃单例。
 *
 * 适配层一旦 dispose 就不可复用（`disposed` 会让它对后续调用直接抛错）。
 * 不清空单例的话，HMR 或组件重挂会拿到一个已作废的实例，整个应用永久不可用。
 */
export function disposeAgentPort(): void {
  singleton?.dispose()
  singleton = null
}

export type {
  AgentPort,
  BookUpload,
  CapturedImage,
  ClipChain,
  GenerateRequest,
  ProgressEvent,
  SelectedRect,
  SelectionSubmission,
} from './port'
