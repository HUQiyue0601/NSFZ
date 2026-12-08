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
/**
 * 已经确认"本地没有这本书"的指纹（负缓存），值是记录时间。
 *
 * 不缓存的话，恢复一块 300 页、但 PDF 已被浏览器驱逐的板子时，每一页 mount 都会
 * 打开一次 IndexedDB 再关掉 —— 滚动一遍就是 300 次 open/get/close。
 * 必须带 TTL：另一个标签页重新导入同一本书时本标签页收不到通知，只有等过期后
 * 再问一次才可能恢复；没有 TTL 就会一直显示"请重新导入"直到刷新。
 */
const MISSING_TTL_MS = 60_000
const missing = new Map<string, number>()
/**
 * 每本书的"代数"：forgetPdf / setPdfFromFile 会 +1。
 *
 * 用来处理"读 IndexedDB 读到一半换书了"的竞态：续体拿到结果时若代数已变，
 * 说明这个 URL 已经没人要，必须当场 revoke，否则那份 Blob 会永远留在内存里。
 */
const generations = new Map<string, number>()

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
function isQuotaError(error: unknown): boolean {
  return (
    error instanceof DOMException &&
    (error.name === 'QuotaExceededError' || error.name === 'NS_ERROR_DOM_QUOTA_REACHED')
  )
}

/** 只保留 keepKey 这一本，其余 PDF 记录全删（配额告急时的救援）。 */
async function clearOtherPdfs(keepKey: string): Promise<void> {
  const deleted: string[] = []
  const db = await openDb()
  try {
    await new Promise<void>((resolve, reject) => {
      const tx = db.transaction(PDF_STORE, 'readwrite')
      const store = tx.objectStore(PDF_STORE)
      const request = store.openKeyCursor()
      request.onsuccess = () => {
        const cursor = request.result
        if (!cursor) return
        if (String(cursor.key) !== keepKey) {
          deleted.push(String(cursor.key))
          store.delete(cursor.key)
        }
        cursor.continue()
      }
      request.onerror = () => reject(request.error ?? new Error('清理 PDF 缓存失败'))
      tx.onabort = () => reject(tx.error ?? new Error('清理 PDF 缓存被中止'))
      tx.oncomplete = () => resolve()
    })
    // 被删掉的书在本标签页里之后要重新导入；另一个标签页若正用着它，刷新后也一样。
    console.warn('[persist] 配额不足，已删除这些书的本地 PDF 缓存：', deleted)
  } finally {
    db.close()
  }
}

async function putPdf(db: IDBDatabase, bookKey: string, file: File): Promise<void> {
  await new Promise<void>((resolve, reject) => {
    const tx = db.transaction(PDF_STORE, 'readwrite')
    const request = tx.objectStore(PDF_STORE).put(file, bookKey)
    request.onerror = () => reject(request.error ?? new Error('写入 PDF 缓存失败'))
    tx.onabort = () => reject(tx.error ?? new Error('写入 PDF 缓存被中止'))
    tx.oncomplete = () => resolve()
  })
}

export async function savePdf(bookKey: string, file: File): Promise<void> {
  missing.delete(bookKey)
  const db = await openDb()
  try {
    try {
      await putPdf(db, bookKey, file)
    } catch (error) {
      if (!isQuotaError(error)) throw error
      // 配额耗尽：这个 origin 里的 PDF 缓存只进不出，十几本扫描件就能撞满。
      // 先清掉其它书的原始字节再重试一次 —— 否则不但这本书存不下，tldraw 自己
      // 的文档写入也会跟着失败（它会 alert + reload，变成"编辑→重载"循环）。
      console.warn('[persist] 本地存储配额不足，清理其它书的 PDF 缓存后重试')
      await clearOtherPdfs(bookKey).catch(() => {})
      await putPdf(db, bookKey, file)
    }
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
  const missingAt = missing.get(bookKey)
  if (missingAt !== undefined && Date.now() - missingAt < MISSING_TTL_MS) {
    return Promise.resolve(null)
  }
  const inFlight = pending.get(bookKey)
  if (inFlight) return inFlight

  // 读 IDB 期间若发生换书（forgetPdf / setPdfFromFile），这个 URL 就作废了 ——
  // 用代数判断，避免把一份已经没人要的 Blob 永远钉在内存里。
  const generation = generations.get(bookKey) ?? 0

  const task = (async () => {
    let blob: Blob | null = null
    let readFailed = false
    try {
      blob = await loadPdfBlob(bookKey)
    } catch (error) {
      // IndexedDB 不可用（隐私模式 / 被站点策略禁用）：按"本地没有"处理，
      // 让调用方显示"请重新导入"，而不是看起来像 PDF 坏了。
      readFailed = true
      console.warn('[persist] 读取本地 PDF 缓存失败', error)
    }
    if (!blob) {
      // 只有"确实没有这条记录"才写负缓存。读取异常不写，否则一次瞬时故障会让
      // 这本书在 TTL 内一直被判定为缺失。
      if (!readFailed) missing.set(bookKey, Date.now())
      return null
    }
    const url = URL.createObjectURL(blob)
    if ((generations.get(bookKey) ?? 0) !== generation) {
      URL.revokeObjectURL(url)
      return urlCache.get(bookKey) ?? null
    }
    missing.delete(bookKey)
    urlCache.set(bookKey, url)
    return url
  })()
  pending.set(bookKey, task)
  return task.finally(() => pending.delete(bookKey))
}

/** 导入时立刻用内存里的 File 建 URL，免得首屏还要等一次 IndexedDB 读。 */
export function setPdfFromFile(bookKey: string, file: File): string {
  missing.delete(bookKey)
  generations.set(bookKey, (generations.get(bookKey) ?? 0) + 1)
  const previous = urlCache.get(bookKey)
  if (previous) URL.revokeObjectURL(previous)
  const url = URL.createObjectURL(file)
  urlCache.set(bookKey, url)
  return url
}

/** 丢弃某本书的本地 URL 缓存（换书时调用）。 */
export function forgetPdf(bookKey: string): void {
  generations.set(bookKey, (generations.get(bookKey) ?? 0) + 1)
  const url = urlCache.get(bookKey)
  if (url) URL.revokeObjectURL(url)
  urlCache.delete(bookKey)
  missing.delete(bookKey)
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
/** 保存结果：`without-images` 表示配额不足、已降级为不带缩略图的版本。 */
export type UiSaveOutcome = 'ok' | 'without-images' | 'failed'

export function saveUiState(state: PersistedUi): UiSaveOutcome {
  const trimmed: PersistedUi = {
    // chatMessages 是追加（末尾最新）→ 取尾；history 是新纪录**前插**（开头最新）→ 取头。
    // 两边都用 slice(-200) 会把最旧的 200 条历史留下、把新的丢掉。
    chatMessages: state.chatMessages.slice(-200),
    history: state.history.slice(0, 200),
    activeBookKey: state.activeBookKey,
  }
  try {
    window.localStorage.setItem(UI_KEY, JSON.stringify(trimmed))
    return 'ok'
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
    return 'without-images'
  } catch {
    /* 放弃，交给调用方提示 */
    return 'failed'
  }
}
