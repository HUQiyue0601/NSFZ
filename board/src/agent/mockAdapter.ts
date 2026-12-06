/**
 * AgentPort 的离线实现：不连任何后端，直接返回项目自带的演示视频。
 *
 * 保留它的两个理由：
 * 1. 后端没起来时 board 依然可用（框选 → 卡片 的交互可以独立演示/调试）；
 * 2. 它是端口接口的参考实现 —— 换后端时照着这个写就行。
 */
import type {
  AgentPort,
  BookUpload,
  ClipChain,
  GenerateRequest,
  ProgressEvent,
} from './port'

/** public/demo.webm（MDN 的 CC0 示例视频）。 */
export const DEMO_ANIMATION_URL = '/demo.webm'

const DEMO_DURATION = 5

export class MockAgentAdapter implements AgentPort {
  async checkReady(): Promise<{ ok: boolean; detail: string; warning?: string }> {
    return { ok: true, detail: '离线演示模式（未连接后端）' }
  }

  async ensureBookSession(_book: BookUpload): Promise<void> {
    // 离线模式不需要会话
  }

  async generate(
    request: GenerateRequest,
    onProgress: (event: ProgressEvent) => void,
    signal?: AbortSignal,
  ): Promise<ClipChain> {
    const { selectedRect } = request
    if (
      !Number.isFinite(selectedRect.x) ||
      !Number.isFinite(selectedRect.y) ||
      !Number.isFinite(selectedRect.w) ||
      !Number.isFinite(selectedRect.h) ||
      selectedRect.w <= 0 ||
      selectedRect.h <= 0
    ) {
      throw new Error('框选区域无效')
    }

    onProgress({ kind: 'status', text: '离线演示：假装在调用 Agent…' })
    await new Promise<void>((resolve, reject) => {
      const timer = window.setTimeout(resolve, 1500)
      signal?.addEventListener('abort', () => {
        window.clearTimeout(timer)
        reject(new Error('生成已取消'))
      })
    })

    return {
      clipUrls: [DEMO_ANIMATION_URL],
      explanation: '这是根据你的需求生成的讲解文字（离线演示数据）',
      duration: DEMO_DURATION,
    }
  }

  dispose(): void {
    /* 无连接需要释放 */
  }
}
