/**
 * 刷新后保留白板状态。
 *
 * 三层，各解决一段失效链：
 *
 * 1. **画板快照**（PDF 页、动画卡片、位置）—— 交给 tldraw 的 `persistenceKey`，
 *    它把 store 增量同步进 IndexedDB，并跨标签页广播。
 * 2. **PDF 原始字节** —— 快照会恢复 shape，但 shape 里存不下可用的图片地址：
 *    `blob:` URL 刷新即失效，而把 blob URL 写进 shape **会跨标签页互相触发**——
 *    A 页写入自己的 URL，B 页收到远端变更、发现不是自己的 URL 又写回，无限循环。
 *    所以 shape 里只留 `meta.bookKey`，URL 放在本标签页的模块级缓存里，按需生成。
 * 3. **对话 / 历史 / 当前书** —— 纯前端状态，存 localStorage。
 *
 * 为什么 PDF 字节要另存：shape 只带书籍指纹，渲染时没法和磁盘上的文件对应起来。
 * 键用 `书名:字节数:lastModified`，同一份文件重复导入会命中同一条记录。
 */

const DB_NAME = 'nsfz-board'
const DB_VERSION = 1
const PDF_STORE = 'pdfs'
const UI_KEY = 'nsfz-board-ui'

/** 本标签页内 书籍指纹 → 可用的 blob URL。不写进 store，避免跨标签页打架。 */
const urlCache = new Map<string, string>()
/** 正在从 IndexedDB 读取的书，避免同一本书被并发读多次。 */
const pending = new Map<string, Promise<string | null>>()

export interface PersistedUi {
  chatMessages: unknown[]
  history: unknown[]
  /** 刷新前正在聊的那本书；追问要靠它落回同一个后端会话。 */
  activeBookKey: string | null
}

function openDb(): Promise<IDBDatabase> {
  return new Promise((resolve, reject) => {
    if (typeof indexedDB === 'undefined') {
      reject(new Error('当前浏览器不支持 IndexedDB'))
      return
    }
    const request = indexedDB.open(DB_NAME, DB_VERSION)
    request.onupgradeneeded = () => {
      const db = request.result
      if (!db.objectStoreNames.contains(PDF_STORE)) db.createObjectStore(PDF_STORE)
    }
    request.onsuccess = () => resolve(request.result)
    request.onerror = () => reject(request.error ?? new Error('打开 IndexedDB 失败'))
    request.onblocked = () => reject(new Error('IndexedDB 升级被其它标签页阻塞'))
  })
}

/**
 * 把一份 PDF 的原始数据按书籍指纹存起来（覆盖写）。
 *
 * 直接存 File：结构化克隆会保留它，读回来是 Blob/File，`URL.createObjectURL` 可以直接用；
 * 相比 `arrayBuffer()` 再存副本，省一次几十 MB 的读取与复制。
 */
export async function savePdf(bookKey: string, file: File): Promise<void> {
  const db = await openDb()
  try {
    await new Promise<void>((resolve, reject) => {
      const tx = db.transaction(PDF_STORE, 'readwrite')
      const request = tx.objectStore(PDF_STORE).put(file, bookKey)
      request.onerror = () => reject(request.error ?? new Error('写入 PDF 缓存失败'))
      tx.onabort = () => reject(tx.error ?? new Error('写入 PDF 缓存被中止'))
      tx.oncomplete = () => resolve()
    })
  } finally {
    db.close()
  }
}

/** 读回某本书的原始数据；没有就返回 null（换过浏览器 / 清过站点数据 / 被浏览器驱逐）。 */
async function loadPdfBlob(bookKey: string): Promise<Blob | null> {
  const db = await openDb()
  try {
    const value = await new Promise<unknown>((resolve, reject) => {
      const tx = db.transaction(PDF_STORE, 'readonly')
      const request = tx.objectStore(PDF_STORE).get(bookKey)
      request.onsuccess = () => resolve(request.result)
      request.onerror = () => reject(request.error ?? new Error('读取 PDF 缓存失败'))
      // 事务被中止（配额、版本变更）时 request 不一定报错，必须单独兜住，否则 Promise 永不 settle
      tx.onabort = () => reject(tx.error ?? new Error('读取 PDF 缓存被中止'))
    })
    return value instanceof Blob ? value : null
  } finally {
    db.close()
  }
}

/**
 * 取得某本书可用的 blob URL：本标签页缓存优先，其次从 IndexedDB 重建。
 * 返回 null 表示这份 PDF 不在本地了（需要用户重新导入）。
 */
export function getPdfUrl(bookKey: string): Promise<string | null> {
  if (!bookKey) return Promise.resolve(null)
  const cached = urlCache.get(bookKey)
  if (cached) return Promise.resolve(cached)
  const inFlight = pending.get(bookKey)
  if (inFlight) return inFlight

  const task = (async () => {
    const blob = await loadPdfBlob(bookKey)
    if (!blob) return null
    const url = URL.createObjectURL(blob)
    urlCache.set(bookKey, url)
    return url
  })()
  pending.set(bookKey, task)
  return task.finally(() => pending.delete(bookKey))
}

/** 导入时立刻用内存里的 File 建 URL，免得首屏还要等一次 IndexedDB 读。 */
export function setPdfFromFile(bookKey: string, file: File): string {
  const previous = urlCache.get(bookKey)
  if (previous) URL.revokeObjectURL(previous)
  const url = URL.createObjectURL(file)
  urlCache.set(bookKey, url)
  return url
}

/** 丢弃某本书的本地 URL 缓存（换书时调用）。 */
export function forgetPdf(bookKey: string): void {
  const url = urlCache.get(bookKey)
  if (url) URL.revokeObjectURL(url)
  urlCache.delete(bookKey)
}

export function loadUiState(): PersistedUi | null {
  try {
    const raw = window.localStorage.getItem(UI_KEY)
    if (!raw) return null
    const parsed = JSON.parse(raw) as Partial<PersistedUi>
    if (!parsed || !Array.isArray(parsed.chatMessages) || !Array.isArray(parsed.history)) return null
    return {
      chatMessages: parsed.chatMessages,
      history: parsed.history,
      activeBookKey: typeof parsed.activeBookKey === 'string' ? parsed.activeBookKey : null,
    }
  } catch {
    return null
  }
}

/**
 * 存 UI 状态。
 *
 * 对话里的框选缩略图是 data URL，一多就会撞上 5MB 配额；撞了先丢掉缩略图再试一次，
 * 还不成就放弃——缓存失败不该影响正在用的页面。
 */
export function saveUiState(state: PersistedUi): void {
  const trimmed: PersistedUi = {
    chatMessages: state.chatMessages.slice(-200),
    history: state.history.slice(-200),
    activeBookKey: state.activeBookKey,
  }
  try {
    window.localStorage.setItem(UI_KEY, JSON.stringify(trimmed))
    return
  } catch {
    /* 配额不足，降到无图版本再试 */
  }
  try {
    const slim = {
      ...trimmed,
      chatMessages: trimmed.chatMessages.map((message) => {
        if (!message || typeof message !== 'object') return message
        const { images, ...rest } = message as { images?: unknown }
        void images
        return rest
      }),
    }
    window.localStorage.setItem(UI_KEY, JSON.stringify(slim))
  } catch {
    /* 放弃，不打扰用户 */
  }
}
