/**
 * Agent 端口（Port）—— board 前端与"讲解动画生成后端"之间唯一的契约。
 *
 * 这里刻意不出现任何**具体后端**的专有名词：没有 fz 的 URL、DTO、事件名或协议。
 * 领域动作本身（会话、进度、工具调用）属于契约的一部分，换后端时保持不变。
 * fz-ctx-manager 的协议全部封装在 `./fz/` 目录内；换后端只需要再写一个实现，
 * App.tsx 一行都不用改。
 */

/** 白板页面坐标系下的矩形（tldraw page space）。 */
export interface SelectedRect {
  x: number
  y: number
  w: number
  h: number
}

/** 框选区域截得的一张图，作为多模态内容随需求一起发给 Agent。 */
export interface CapturedImage {
  /** data URL（image/jpeg）。 */
  dataUrl: string
  /** 人类可读的来源说明，例如 "第 3 页 局部"。 */
  label: string
}

/** 弹窗提交的内容：框选区域 + 用户需求。 */
export interface SelectionSubmission {
  /** 框选区域，页面坐标。 */
  selectedRect: SelectedRect
  /** 用户在弹窗里写的需求。 */
  userRequirement: string
}

/** 一次"框选 → 生成讲解动画"的完整请求。 */
export interface GenerateRequest extends SelectionSubmission {
  /** 这段框选属于哪本书（导入时生成的稳定指纹）。没有书时为 null。 */
  bookKey: string | null
  /** 框选区域的截图；框选不含 PDF 页时为空数组。 */
  images: CapturedImage[]
}

/** 生成过程中的进度事件，用于驱动状态栏与日志。 */
export type ProgressEvent =
  | { kind: 'status'; text: string }
  | { kind: 'assistant'; delta: string }
  /** 模型的思考过程增量（思考模式模型才会产生）。 */
  | { kind: 'reasoning'; delta: string }
  | { kind: 'tool'; name: string; phase: 'call' | 'result'; preview?: string }
  /** 本轮输出被上游截断（通常是输出预算耗尽），不是正常完成。 */
  | { kind: 'truncated'; hint: string; preview?: string }
  | { kind: 'error'; message: string }

/** 一条可播放的片段链：按顺序连续播放，首末帧相接。 */
export interface ClipChain {
  /** 按播放顺序排列的片段地址（相对或绝对 URL）。 */
  clipUrls: string[]
  /** 讲解文字。 */
  explanation: string
  /** 整条链的总时长（秒）。 */
  duration: number
  /** 可选标题。 */
  title?: string
}

/** 导入一本书时需要提供给后端的信息。 */
export interface BookUpload {
  /** 稳定指纹：由文件名/大小/修改时间算出。 */
  key: string
  title: string
  file: File
}

/**
 * 讲解动画生成端口。
 *
 * 生命周期：`ensureBookSession` 在导入书籍时调用；`generate` 每次框选提交调用；
 * `dispose` 在应用卸载时调用。
 */
export interface AgentPort {
  /**
   * 后端是否已就绪（模型已配置、服务可达）。
   * `ok` 为 false 表示不可用；`warning` 非空表示可用但存在已知隐患（例如输出预算过小）。
   */
  checkReady(): Promise<{ ok: boolean; detail: string; warning?: string }>

  /**
   * 为一本书准备好后端会话（幂等）。同一本书重复导入应复用已有会话。
   * 失败时抛出异常，调用方决定是否继续（board 仍可离线使用）。
   */
  ensureBookSession(book: BookUpload): Promise<void>

  /**
   * 发起一次生成。Promise 在 Agent 交付片段链时 resolve；
   * 若本轮对话结束仍未交付、或后端报错，则 reject。
   */
  generate(
    request: GenerateRequest,
    onProgress: (event: ProgressEvent) => void,
    signal?: AbortSignal,
  ): Promise<ClipChain>

  /** 释放连接（WS / SSE）。 */
  dispose(): void
}
