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
