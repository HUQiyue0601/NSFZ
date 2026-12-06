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
  TurnRequest,
  TurnResult,
} from './port'

/** public/demo.webm（MDN 的 CC0 示例视频）。 */
export const DEMO_ANIMATION_URL = '/demo.webm'

const DEMO_DURATION = 5

/** 可取消的延时：signal 中止时立即 reject。 */
function cancelableSleep(ms: number, signal?: AbortSignal): Promise<void> {
  return new Promise<void>((resolve, reject) => {
    if (signal?.aborted) {
      reject(new Error('生成已取消'))
      return
    }
    const onAbort = () => {
      window.clearTimeout(timer)
      reject(new Error('生成已取消'))
    }
    const timer = window.setTimeout(() => {
      signal?.removeEventListener('abort', onAbort)
      resolve()
    }, ms)
    signal?.addEventListener('abort', onAbort, { once: true })
  })
}

function demoClip(): ClipChain {
  return {
    clipUrls: [DEMO_ANIMATION_URL],
    explanation: '这是根据你的需求生成的讲解文字（离线演示数据）',
    duration: DEMO_DURATION,
  }
}

export class MockAgentAdapter implements AgentPort {
  async checkReady(): Promise<{ ok: boolean; detail: string; warning?: string }> {
    return { ok: true, detail: '离线演示模式（未连接后端）' }
  }

  async ensureBookSession(_book: BookUpload): Promise<void> {
    // 离线模式不需要会话
  }

  async converse(
    request: TurnRequest,
    onProgress: (event: ProgressEvent) => void,
    signal?: AbortSignal,
  ): Promise<TurnResult> {
    if (request.selection) {
      const { rect } = request.selection
      if (
        !Number.isFinite(rect.x) ||
        !Number.isFinite(rect.y) ||
        !Number.isFinite(rect.w) ||
        !Number.isFinite(rect.h) ||
        rect.w <= 0 ||
        rect.h <= 0
      ) {
        throw new Error('框选区域无效')
      }
    }

    onProgress({ kind: 'status', text: '离线演示：假装在调用 Agent…' })
    await cancelableSleep(1200, signal)

    // 仿真"先出片段、再补正文"的两段式交付，方便前端联调
    const clip = request.selection ? demoClip() : undefined
    if (clip) {
      onProgress({ kind: 'clip', chain: clip })
      await cancelableSleep(400, signal)
    }

    const text = request.selection
      ? '离线演示：我收到了一块框选内容和你的需求。这里本来应该是一段针对性的讲解，接上真实后端后就会由模型生成。'
      : `离线演示：收到追问「${request.text}」。离线模式不走真实上下文，接上后端后才会真正延续对话。`

    onProgress({ kind: 'assistant', delta: text })
    return { text, clip, truncated: false }
  }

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
    if (!result.clip) throw new Error('离线演示没有返回片段')
    return result.clip
  }

  dispose(): void {
    /* 无连接需要释放 */
  }
}