/**
 * 结构化日志：单行、字段化、可 grep；stdio 与可选文件双写。
 *
 * 为什么不引第三方库：网关是「node ops/gateway.mjs 直接跑」的零依赖脚本，
 * 引 pino/winston 会让 ops/ 变成必须先 npm install 才能启动的目录。这里的取舍是：
 *
 * - 一行一条：`时间 级别 [tag] 消息 k=v ...`，grep/awk 直接可用，也不会像
 *   console.log(obj) 那样展开成多行、把时序搅乱；
 * - info/debug → stdout，warn/error → stderr：启动器/服务管理器能分开收；
 * - 文件写失败只报一次然后降级为 stdio：日志是观测手段，不能反过来把网关打挂。
 *
 * 级别过滤在 emit 里做，调用方可以放心地传高性能敏感字段（如每请求日志），
 * 低于 level 时只多一次函数调用。
 */
import { appendFileSync, createWriteStream, mkdirSync } from 'node:fs'
import path from 'node:path'

const LEVELS = Object.freeze({ debug: 10, info: 20, warn: 30, error: 40 })
const LEVEL_NAMES = Object.keys(LEVELS)
/** 文件写入积压上限：磁盘卡住时不把日志行无限吃进内存（宁可丢旧行）。 */
const MAX_PENDING_LINES = 4096

function normalizeLevel(value) {
  const name = String(value ?? '').trim().toLowerCase()
  return LEVEL_NAMES.includes(name) ? name : null
}

const pad2 = (n) => String(n).padStart(2, '0')

/** 本地时区，毫秒补足 3 位：日志要能和用户看到的系统时间直接对上。 */
function localTimestamp() {
  const now = new Date()
  return (
    `${now.getFullYear()}-${pad2(now.getMonth() + 1)}-${pad2(now.getDate())} ` +
    `${pad2(now.getHours())}:${pad2(now.getMinutes())}:${pad2(now.getSeconds())}.` +
    String(now.getMilliseconds()).padStart(3, '0')
  )
}

function asText(value) {
  if (value instanceof Error) return value.message || value.name
  if (typeof value === 'string') return value
  if (typeof value === 'number' || typeof value === 'boolean' || typeof value === 'bigint') {
    return String(value)
  }
  if (value === null) return 'null'
  try {
    return JSON.stringify(value) ?? String(value)
  } catch {
    return String(value)
  }
}

/**
 * 全局脱敏钩子：由入口设置一次（网关传 redactPath），之后所有 logger 共用。
 * 放在模块级而不是每个 logger 各存一份——同一进程里日志格式应当一致。
 */
let redactor = null
export function setLogRedactor(fn) {
  redactor = typeof fn === 'function' ? fn : null
}

function redactText(text) {
  if (!redactor || typeof text !== 'string' || text === '') return text
  try {
    return redactor(text)
  } catch {
    return text
  }
}

/**
 * 字段值里有空白/引号/等号时才加引号：`ua="Mozilla/5.0 ..."` 仍能被
 * `grep 'ua='` 命中，而不会把一条日志拆成好几列。
 */
function formatFieldValue(value) {
  const text = redactText(asText(value)).replace(/[\r\n]+/g, ' ')
  if (text === '') return '""'
  return /[\s"=]/.test(text) ? JSON.stringify(text) : text
}

function formatFields(extra) {
  if (!extra || typeof extra !== 'object' || Array.isArray(extra)) return ''
  const parts = []
  for (const [key, value] of Object.entries(extra)) {
    if (value === undefined) continue
    parts.push(`${key}=${formatFieldValue(value)}`)
  }
  return parts.length > 0 ? ` ${parts.join(' ')}` : ''
}

/** tag 里不能有空格/方括号，否则 `[gateway]` 这层结构会被破坏。 */
function sanitizeTag(tag) {
  const text = String(tag ?? '').trim().replace(/[\s[\]]+/g, '-')
  return text || 'app'
}

/**
 * 把 query string 换成 `?…`：URL 里可能带 token/密码，原样落盘等于泄露。
 * 路径本身保留，排障时仍能看出打的是哪个接口。
 */
export function sanitizeUrl(pathAndQuery) {
  if (typeof pathAndQuery !== 'string' || pathAndQuery === '') return ''
  const cut = pathAndQuery.indexOf('?')
  return cut < 0 ? pathAndQuery : `${pathAndQuery.slice(0, cut)}?…`
}

let stdioGuarded = false
/**
 * stdout/stderr 的下游（管道、终端）关掉后，再 write 会触发异步 `error`，
 * 没有监听器就是未捕获异常 —— 日志把网关带走。这里一次挂空监听器兜住。
 */
function guardStdio() {
  if (stdioGuarded) return
  stdioGuarded = true
  for (const sink of [process.stdout, process.stderr]) {
    try {
      sink.on('error', () => {
        /* 输出端已经没了，日志只能放弃这一条 */
      })
    } catch {
      /* 某些嵌入环境没有可用的 stdio */
    }
  }
}

const flushOnExit = new Set()
let exitHookInstalled = false
/** 所有 logger 共用一个 exit 钩子，避免多实例/测试时监听器堆积。 */
function registerForExit(flush) {
  flushOnExit.add(flush)
  if (exitHookInstalled) return
  exitHookInstalled = true
  process.once('exit', () => {
    for (const item of flushOnExit) {
      try {
        item()
      } catch {
        /* 退出阶段不再抛 */
      }
    }
    flushOnExit.clear()
  })
}

/**
 * @param {object} [options]
 * @param {'debug'|'info'|'warn'|'error'} [options.level='info'] 低于此级别丢弃
 * @param {string|null} [options.file=null] 追加写入的文件；不设则只走 stdio
 * @param {string} [options.tag='app'] 行首 `[tag]`，也可用 child() 换
 */
export function createLogger(options = {}) {
  const levelName = normalizeLevel(options.level) ?? 'info'
  const minLevel = LEVELS[levelName]
  const file = options.file ? path.resolve(String(options.file)) : null
  const rootTag = sanitizeTag(options.tag ?? 'app')

  let stream = null
  let fileBroken = false
  let closing = null
  let nextLineId = 1
  /**
   * 已交给 WriteStream、但回调还没确认落盘的行。
   * 进程可能在写完成前退出，退出钩子用 appendFileSync 同步补写这些行 ——
   * 极端情况下会与已在途的异步写重复，可以接受；日志丢行不可接受。
   */
  const pending = []

  guardStdio()

  /** 文件故障只报一次，之后静默降级为只写 stdio，绝不能抛回调用方。 */
  function reportFileProblem(error) {
    if (fileBroken) return
    fileBroken = true
    pending.length = 0
    const reason = error instanceof Error ? error.message : String(error ?? '未知错误')
    try {
      process.stderr.write(`[log] 日志文件不可写，已降级为只输出到 stdio：${file}（${reason}）\n`)
    } catch {
      /* stderr 也坏了就彻底放弃 */
    }
    const broken = stream
    stream = null
    try {
      broken?.destroy()
    } catch {
      /* 已经出错的流，忽略销毁失败 */
    }
  }

  if (file) {
    try {
      // 目录不存在时 createWriteStream 会让整个进程启动失败，先建好
      mkdirSync(path.dirname(file), { recursive: true })
      const created = createWriteStream(file, { flags: 'a', encoding: 'utf8' })
      created.on('error', reportFileProblem)
      stream = created
    } catch (error) {
      reportFileProblem(error)
    }
  }

  function writeToFile(line) {
    if (!stream || fileBroken) return
    const entry = { id: nextLineId++, line }
    pending.push(entry)
    if (pending.length > MAX_PENDING_LINES) pending.shift()
    try {
      stream.write(`${line}\n`, (error) => {
        if (error) {
          reportFileProblem(error)
          return
        }
        const index = pending.findIndex((item) => item.id === entry.id)
        if (index >= 0) pending.splice(index, 1)
      })
    } catch (error) {
      reportFileProblem(error)
    }
  }

  /** 退出钩子：同步补写未确认的行，再尽力结束流（不等异步完成）。 */
  function flushSync() {
    if (!stream) return
    const tail = pending.map((entry) => entry.line)
    pending.length = 0
    try {
      if (tail.length > 0) appendFileSync(file, `${tail.join('\n')}\n`, 'utf8')
    } catch {
      /* 退出阶段不再报，也绝不能抛 */
    }
    try {
      stream.end()
    } catch {
      /* 同上 */
    }
    stream = null
  }

  /** 正常关闭用：等文件流真正 finish，避免最后几条日志丢在缓冲区。 */
  function close() {
    if (closing) return closing
    if (!stream) {
      pending.length = 0
      return Promise.resolve()
    }
    const target = stream
    stream = null
    closing = new Promise((resolve) => {
      let done = false
      let timer = null
      const finish = () => {
        if (done) return
        done = true
        if (timer) clearTimeout(timer)
        pending.length = 0
        resolve()
      }
      // 磁盘挂死/网络盘掉线时，不能让"关闭日志"把网关的关闭流程卡住
      timer = setTimeout(finish, 1000)
      target.once('error', finish)
      target.once('finish', finish)
      try {
        target.end(finish)
      } catch {
        finish()
      }
    })
    return closing
  }

  function emit(level, tag, message, extra) {
    if (LEVELS[level] < minLevel) return
    const text = redactText(message instanceof Error ? asText(message) : String(message ?? '')).replace(
      /[\r\n]+/g,
      ' ⏎ ',
    )
    const line = `${localTimestamp()} ${level.toUpperCase().padEnd(5)} [${tag}] ${text}${formatFields(extra)}`
    const sink = LEVELS[level] >= LEVELS.warn ? process.stderr : process.stdout
    try {
      sink.write(`${line}\n`)
    } catch {
      /* 输出流已关闭 */
    }
    writeToFile(line)
  }

  function make(tag) {
    const logger = {
      level: levelName,
      file,
      sanitizeUrl,
      close,
    }
    for (const name of LEVEL_NAMES) {
      logger[name] = (message, extra) => emit(name, tag, message, extra)
    }
    logger.child = (childTag) => make(sanitizeTag(childTag))
    return logger
  }

  registerForExit(flushSync)
  return make(rootTag)
}
