/**
 * 书籍 → fz 会话的绑定。
 *
 * fz 的模型是"一本书 = 一个会话"，所以 board 在导入 PDF 时创建/复用一个会话，
 * 并把 `文件指纹 → session_id` 记在 localStorage 里，刷新页面后仍能续上同一段对话。
 */
import { getJson, postForm, postJson, FzHttpError } from './http'
import type { CreateSessionBody, SessionMeta } from './protocol'
import type { BookUpload } from '../port'

const STORAGE_KEY = 'board.fz.bookSessions.v1'

interface Entry {
  sessionId: string
  title: string
  createdAt: number
}

type Registry = Record<string, Entry>

/** localStorage 不可用时（隐私模式等）退回内存，避免整个流程崩掉。 */
let memoryFallback: Registry = {}

function readRegistry(): Registry {
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY)
    if (!raw) return { ...memoryFallback }
    const parsed: unknown = JSON.parse(raw)
    if (parsed && typeof parsed === 'object') {
      memoryFallback = parsed as Registry
      return { ...memoryFallback }
    }
  } catch {
    /* 读不到就用内存里的 */
  }
  return { ...memoryFallback }
}

function writeRegistry(registry: Registry): void {
  memoryFallback = registry
  try {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(registry))
  } catch {
    /* 写不进去就只保留内存态 */
  }
}

/** 没有书时（框选的是空白画布/图片）使用的临时会话键。 */
export const SCRATCH_BOOK_KEY = '__scratch__'

export interface EnsureSessionResult {
  sessionId: string
  /** 复用了已有会话（未重新上传书籍）。 */
  reused: boolean
}

interface SessionDetail extends SessionMeta {
  book: { id: string; title: string; format: string } | null
  running: boolean
}

async function createSession(title: string, signal?: AbortSignal): Promise<string> {
  const body: CreateSessionBody = { title }
  const created = await postJson<SessionMeta>('/sessions', body, signal)
  return created.id
}

async function uploadBook(sessionId: string, file: File, signal?: AbortSignal): Promise<void> {
  const form = new FormData()
  form.append('file', file, file.name)
  await postForm(`/sessions/${encodeURIComponent(sessionId)}/book`, form, signal)
}

/**
 * 确保某本书有一个可用的后端会话，并保证书籍已上传。
 * 幂等：同一指纹重复调用不会重复建会话。
 */
export async function ensureSessionForBook(
  book: BookUpload,
  onStatus?: (text: string) => void,
): Promise<EnsureSessionResult> {
  const registry = readRegistry()
  const existing = registry[book.key]

  if (existing) {
    try {
      const detail = await getJson<SessionDetail>(
        `/sessions/${encodeURIComponent(existing.sessionId)}`,
      )
      if (detail.book) {
        onStatus?.(`已复用会话 ${detail.id}（${detail.book.title}）`)
        return { sessionId: detail.id, reused: true }
      }
      // 会话还在但书没了（后端数据被清理过）：补传一次
      onStatus?.(`会话 ${detail.id} 缺少书籍，重新上传`)
      await uploadBook(detail.id, book.file)
      return { sessionId: detail.id, reused: false }
    } catch (error) {
      if (!(error instanceof FzHttpError) || error.status !== 404) throw error
      // 会话已被后端删除：丢弃映射后重建
      delete registry[book.key]
      writeRegistry(registry)
    }
  }

  onStatus?.(`正在为《${book.title}》创建后端会话…`)
  const sessionId = await createSession(book.title)
  await uploadBook(sessionId, book.file)

  registry[book.key] = { sessionId, title: book.title, createdAt: Date.now() }
  writeRegistry(registry)
  onStatus?.(`会话 ${sessionId} 已创建并导入书籍`)
  return { sessionId, reused: false }
}

/** 为没有书的框选准备一个空会话（不上传任何文件）。 */
export async function ensureScratchSession(
  onStatus?: (text: string) => void,
  signal?: AbortSignal,
): Promise<string> {
  const registry = readRegistry()
  const existing = registry[SCRATCH_BOOK_KEY]
  if (existing) {
    try {
      const detail = await getJson<SessionDetail>(
        `/sessions/${encodeURIComponent(existing.sessionId)}`,
        signal,
      )
      return detail.id
    } catch (error) {
      if (!(error instanceof FzHttpError) || error.status !== 404) throw error
      delete registry[SCRATCH_BOOK_KEY]
      writeRegistry(registry)
    }
  }
  const sessionId = await createSession('白板临时会话', signal)
  registry[SCRATCH_BOOK_KEY] = {
    sessionId,
    title: '白板临时会话',
    createdAt: Date.now(),
  }
  writeRegistry(registry)
  onStatus?.(`临时会话 ${sessionId} 已创建`)
  return sessionId
}

/**
 * 只查映射，不上传任何东西。
 * 用于页面刷新后恢复会话绑定 —— 此时本地已经没有 PDF 文件可传。
 * 映射失效（后端会话被删）时返回 null。
 */
export async function lookupSessionId(
  key: string,
  signal?: AbortSignal,
): Promise<string | null> {
  const entry = readRegistry()[key]
  if (!entry) return null
  try {
    const detail = await getJson<SessionDetail>(
      `/sessions/${encodeURIComponent(entry.sessionId)}`,
      signal,
    )
    return detail.id
  } catch (error) {
    if (error instanceof FzHttpError && error.status === 404) {
      const registry = readRegistry()
      delete registry[key]
      writeRegistry(registry)
      return null
    }
    throw error
  }
}
