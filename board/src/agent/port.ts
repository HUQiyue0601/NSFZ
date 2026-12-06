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

/** 生成过程中的进度事件，用于驱动状态栏、对话区与画布。 */
export type ProgressEvent =
  | { kind: 'status'; text: string }
  | { kind: 'assistant'; delta: string }
  /** 模型的思考过程增量（思考模式模型才会产生）。 */
  | { kind: 'reasoning'; delta: string }
  | { kind: 'tool'; name: string; phase: 'call' | 'result'; preview?: string }
  /**
   * 本轮交付了一条动画片段链。
   *
   * 它**不**代表本轮结束：后端在工具回调之后还会继续说话（正文、run.done）。
   * 调用方应当在这里就把卡片放上白板，而不是等 converse() resolve。
   */
  | { kind: 'clip'; chain: ClipChain }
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
 * 一轮对话的请求。
 *
 * 与 `GenerateRequest` 的区别：框选是**可选**的。
 * - 带 `selection`：用户框选了新内容，要求讲解（可能出动画，也可能只出文字）。
 * - 不带 `selection`：追问。不上传新截图 —— 上一轮的图还在会话历史里，
 *   重新发一遍既费 token 又会让历史里堆满重复帧。
 */
export interface TurnRequest {
  /** 当前对话属于哪本书；没有书时为 null（临时会话）。 */
  bookKey: string | null
  /** 用户这次说的话。 */
  text: string
  /** 仅"新框选"时提供。 */
  selection?: {
    rect: SelectedRect
    images: CapturedImage[]
  }
}

/** 一轮对话的最终结果。 */
export interface TurnResult {
  /** Agent 正文（完整）。 */
  text: string
  /** 本轮若同时交付了动画片段链。 */
  clip?: ClipChain
  /** 输出被截断（输出预算耗尽）。 */
  truncated: boolean
}

/**
 * 讲解对话端口。
 *
 * 生命周期：`ensureBookSession` 在导入书籍时调用；`converse` 每次框选提交或追问调用；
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
   * 发起一轮对话。
   *
   * 与 `generate` 的关键差别：
   * - **两侧都可交付**：本轮可能只给文字（追问、或内容不适合动画），也可能顺带交付片段；
   *   片段在 `onProgress({kind:'clip'})` 时就已经可以放上白板，不必等 resolve。
   * - **只有"既没有正文也没有片段"才算失败**。
   *
   * 同一本书同一时刻只允许一轮；上一轮未结束时再次调用会 reject。
   */
  converse(
    request: TurnRequest,
    onProgress: (event: ProgressEvent) => void,
    signal?: AbortSignal,
  ): Promise<TurnResult>

  /**
   * 发起一次"必须交付动画"的生成（旧路径，保留给只关心片段的调用方）。
   * Promise 在 Agent 交付片段链时 resolve；本轮结束仍未交付则 reject。
   */
  generate(
    request: GenerateRequest,
    onProgress: (event: ProgressEvent) => void,
    signal?: AbortSignal,
  ): Promise<ClipChain>

  /** 释放连接（WS / SSE）。 */
  dispose(): void
}
