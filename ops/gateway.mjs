/**
 * 本地多设备演示网关。
 *
 * 唯一入口：静态托管 board/dist + 按设备 cookie 路由到各自的 fz / kviz 实例。
 *
 *   node ops/gateway.mjs                 # 只监听 127.0.0.1:8090（配合 frpc 用）
 *   node ops/gateway.mjs --host 0.0.0.0  # 局域网直接访问
 *
 * 为什么需要它：fz 没有"用户"概念，所有会话/书/图都在一个进程的全局状态里。
 * 隔离的唯一低成本做法是"一设备一实例"，而"把请求分给哪个实例"必须发生在
 * 浏览器和后端之间 —— 就是这一层。
 *
 * ⚠️ 它同时是安全边界：frp-TCP 把公网端口直通到这台机器，所以 /api/mcp
 * （可 spawn 任意命令）必须在这里挡死，这不是可选项。
 *
 * ⚠️ 路径判定一律用**解码 + 规范化后**的路径：Node 的 url.pathname 不解码，
 * uvicorn 却会解码，直接用原始串比较会被 /api/%6dcp 这类写法绕过（= RCE）。
 */
import { createHmac, randomBytes, timingSafeEqual } from 'node:crypto'
import {
  createReadStream,
  existsSync,
  mkdirSync,
  readFileSync,
  renameSync,
  rmSync,
  statSync,
  writeFileSync,
} from 'node:fs'
import http from 'node:http'
import net from 'node:net'
import os from 'node:os'
import path from 'node:path'

import { assertPrerequisites, config, paths, redactJsonBody, redactPath } from './paths.mjs'
import { InstanceManager, reapRecordedPorts, reapStaleChildren } from './instances.mjs'
import { createLogger, setLogRedactor } from './log.mjs'

const COOKIE = 'nsfz_did'
const COOKIE_MAX_AGE = 365 * 24 * 60 * 60
const KV_PREFIX = '/kviz'
/** 允许测试时用环境变量压小上限，验证流式检测（生产用 config 值）。 */
const MAX_BODY = Number(process.env.NSFZ_MAX_BODY_BYTES ?? config.limits.maxBodyBytes)

const MIME = {
  '.html': 'text/html; charset=utf-8',
  '.js': 'text/javascript; charset=utf-8',
  '.mjs': 'text/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.svg': 'image/svg+xml',
  '.png': 'image/png',
  '.jpg': 'image/jpeg',
  '.jpeg': 'image/jpeg',
  '.gif': 'image/gif',
  '.webp': 'image/webp',
  '.ico': 'image/x-icon',
  '.webm': 'video/webm',
  '.mp4': 'video/mp4',
  '.woff': 'font/woff',
  '.woff2': 'font/woff2',
  '.ttf': 'font/ttf',
  '.pfb': 'application/x-font-type1',
  '.bcmap': 'application/octet-stream',
  '.wasm': 'application/wasm',
  '.map': 'application/json; charset=utf-8',
}

/** 逐跳头：不能原样转发（RFC 7230 §6.1）。 */
const HOP_BY_HOP = new Set([
  'connection',
  'keep-alive',
  'proxy-connection',
  'proxy-authenticate',
  'proxy-authorization',
  'te',
  'trailer',
  'transfer-encoding',
  'upgrade',
])

// ── 日志 ──────────────────────────────────────────────────────────────────

const argv = process.argv.slice(2)

/** 取 CLI 选项值：`--flag value` 与 `--flag=value` 都认；缺值返回 null。 */
function cliOption(name) {
  const prefix = `${name}=`
  const inline = argv.find((arg) => arg.startsWith(prefix))
  if (inline) return inline.slice(prefix.length)
  const at = argv.indexOf(name)
  if (at >= 0 && argv[at + 1] && !argv[at + 1].startsWith('--')) return argv[at + 1]
  return null
}

const LOG_LEVELS = new Set(['debug', 'info', 'warn', 'error'])
/** CLI 优先于环境变量：临时排障时不想改启动脚本。 */
const logLevelArg = cliOption('--log-level') ?? process.env.NSFZ_LOG_LEVEL ?? 'info'
const logFileArg = cliOption('--log-file') ?? process.env.NSFZ_LOG_FILE ?? null

// 唯一日志入口：业务代码不再直接 console.*，级别/文件/字段格式统一在 log.mjs
const log = createLogger({ level: logLevelArg, file: logFileArg, tag: 'gateway' })
// 所有日志里的绝对路径（启动摘要、错误栈、子进程输出）都改写成 /NSFZ/... 或 ~/...
setLogRedactor(redactPath)
const instancesLog = log.child('instances')
if (!LOG_LEVELS.has(String(logLevelArg).trim().toLowerCase())) {
  log.warn('未知日志级别，按 info 处理', { level: logLevelArg, expect: 'debug|info|warn|error' })
}

// ── 单实例锁 ──────────────────────────────────────────────────────────────

// 前置条件先查：缺文件时连锁都别建
assertPrerequisites()

mkdirSync(paths.usersDir, { recursive: true })
/**
 * 锁按「端口池」而不是按 users/ 建。
 *
 * 同一份 users/ 的第二个网关会被挡住；但如果是另一份 checkout（users/ 不同），
 * 它同样会占用 8301–8959 —— 两个网关会互相蚕食端口、互相驱逐实例。
 * 放到系统临时目录、用端口段命名，才能覆盖"同机多份 checkout"。
 */
const lockFile = path.join(os.tmpdir(), `nsfz-gateway-${config.ports.fzStart}-${config.ports.kgEnd}.lock`)
function processAlive(pid) {
  try {
    process.kill(pid, 0)
    return true
  } catch {
    return false
  }
}
if (existsSync(lockFile)) {
  const pid = Number(readFileSync(lockFile, 'utf8').trim())
  if (Number.isInteger(pid) && pid > 0 && processAlive(pid)) {
    log.error('网关已在运行，拒绝启动', { pid, lockFile })
    log.error('同一份 users/ 只能被一个网关管理，否则第二个启动会把第一个的实例当"遗留"杀掉')
    process.exit(1)
  }
}
writeFileSync(lockFile, String(process.pid), 'utf8')

// ── 设备表与签名 ───────────────────────────────────────────────────────────

const secret = (() => {
  if (existsSync(paths.secretFile)) {
    return Buffer.from(readFileSync(paths.secretFile, 'utf8').trim(), 'hex')
  }
  const generated = randomBytes(32)
  writeFileSync(paths.secretFile, generated.toString('hex'), { encoding: 'utf8', mode: 0o600 })
  return generated
})()

const devices = (() => {
  if (!existsSync(paths.devicesFile)) return {}
  try {
    // 剥 BOM：手工用 PowerShell 编辑过会带 \uFEFF，JSON.parse 会直接抛错
    return JSON.parse(readFileSync(paths.devicesFile, 'utf8').replace(/^\uFEFF/, ''))
  } catch (error) {
    // 不要静默吞：设备表解析失败意味着所有人都会变成新设备
    log.error('设备表解析失败，本次按空表启动；原文件未改动', { file: paths.devicesFile, error })
    return {}
  }
})()

let dirty = false
function flushDevices() {
  if (!dirty) return
  dirty = false
  const tmp = `${paths.devicesFile}.tmp`
  try {
    writeFileSync(tmp, JSON.stringify(devices, null, 1), 'utf8')
    renameSync(tmp, paths.devicesFile)
  } catch (error) {
    // Windows 上杀毒/OneDrive 短暂占用会让 rename 报 EPERM；
    // 定时器里抛出去会直接打挂进程，这里只告警并等下次。
    dirty = true
    log.warn('写设备表失败，下次重试', { file: paths.devicesFile, error })
  }
}
setInterval(flushDevices, 5000).unref()

function sign(id) {
  return createHmac('sha256', secret).update(id).digest('hex').slice(0, 32)
}

function verifyCookie(raw) {
  if (typeof raw !== 'string') return null
  const dot = raw.lastIndexOf('.')
  if (dot <= 0) return null
  const id = raw.slice(0, dot)
  const sig = raw.slice(dot + 1)
  const expected = sign(id)
  if (sig.length !== expected.length) return null
  try {
    if (!timingSafeEqual(Buffer.from(sig, 'utf8'), Buffer.from(expected, 'utf8'))) return null
  } catch {
    return null
  }
  return id
}

/** 新设备创建限速：扫描器循环 GET / 可以把 4 个槽位刷到不停冷启动。 */
const recentDevices = []
function allowNewDevice() {
  const now = Date.now()
  while (recentDevices.length > 0 && now - recentDevices[0] > 60000) recentDevices.shift()
  if (recentDevices.length >= 12) return false
  recentDevices.push(now)
  return true
}

/** 请求来源：日志里只放定位问题够用的部分，UA 截断避免一行被撑爆。 */
function clientInfo(req) {
  return {
    ip: req.socket?.remoteAddress ?? '-',
    ua: String(req.headers['user-agent'] ?? '').slice(0, 80),
  }
}

/** deviceId → 上次打 debug 的时间戳；命中已有设备最多每分钟一条。 */
const recentDeviceHits = new Map()

function touchDevice(id, req) {
  const now = Math.floor(Date.now() / 1000)
  const nowMs = Date.now()
  const short = id.slice(0, 8)
  const { ip, ua } = clientInfo(req)
  if (!devices[id]) {
    devices[id] = { created: now, lastSeen: now }
    log.info(`新设备 ${short}`, { ip, ua: ua || '-' })
  } else {
    devices[id].lastSeen = now
    // 每个请求都记一行会刷屏：同一设备最多每分钟一条 debug，仍能看到"谁在活动"
    if (nowMs - (recentDeviceHits.get(id) ?? 0) >= 60000) {
      recentDeviceHits.set(id, nowMs)
      log.debug(`命中已有设备 ${short}`, { ip, ua: ua || '-' })
    }
  }
  // 设备表会随使用增长，这个限流表也不能无限涨
  if (recentDeviceHits.size > 4096) {
    for (const [key, at] of recentDeviceHits) if (nowMs - at > 120000) recentDeviceHits.delete(key)
    if (recentDeviceHits.size > 4096) recentDeviceHits.clear()
  }
  dirty = true
}

function readCookie(req) {
  const header = req.headers.cookie ?? ''
  return header
    .split(';')
    .map((part) => part.trim())
    .find((part) => part.startsWith(`${COOKIE}=`))
    ?.slice(COOKIE.length + 1)
}

/**
 * 是否给 cookie 加 Secure。
 *
 * 默认 "auto"：仅当请求来自**本机回环**（frpc / 同机反代）且带了
 * `X-Forwarded-Proto: https` 时才加。不信任任意来源的这个头——否则直连 8090 的人
 * 自己带一个 `X-Forwarded-Proto: https`，浏览器就会丢弃 Secure cookie，
 * 表现为"每次都是新设备、/api 永远 401"，等于用一行请求把别人（或自己）的会话打坏。
 * 显式 true/false 可覆盖。
 */
function wantsSecureCookie(req) {
  const setting = String(config.gateway.cookieSecure) === 'true' ? true : config.gateway.cookieSecure
  if (setting === true) return true
  if (setting === false) return false
  const remote = req.socket?.remoteAddress ?? ''
  const fromLoopback =
    remote === '127.0.0.1' || remote === '::1' || remote === '::ffff:127.0.0.1' || remote === ''
  if (!fromLoopback) return false
  const proto = String(req.headers['x-forwarded-proto'] ?? '').split(',')[0].trim().toLowerCase()
  return proto === 'https'
}

function cookieHeaderFor(id, secure) {
  const flag = secure ? '; Secure' : ''
  return `${COOKIE}=${id}.${sign(id)}; Path=/; Max-Age=${COOKIE_MAX_AGE}; HttpOnly; SameSite=Lax${flag}`
}

// ── 路径解析 ──────────────────────────────────────────────────────────────

/**
 * 把请求目标解析成「解码并规范化之后」的路径，同时给出**重新编码**的上游路径。
 *
 * 为什么必须重新编码：转发解码后的路径等于让上游再解码一次。`/api/%256dcp` 经我们
 * 解码得到 `/api/%6dcp`（不命中拦截），但 uvicorn 再解码一次就变成 `/api/mcp` —— RCE。
 * 转发 `encodeURIComponent` 过的段落后，上游解码一次恰好得到我们检查过的那个路径。
 *
 * 不用 Host 拼 base：`Host: a:b` 会让 new URL 抛错，而这个函数在请求处理器里。
 * 拒绝编码的分隔符（%2f / %5c）与解码后出现的 `?`/`#`（会把路径截成不同的上游路径）。
 */
function parseTarget(rawUrl) {
  if (typeof rawUrl !== 'string' || !rawUrl.startsWith('/')) return null
  if (rawUrl.startsWith('//')) return null // 协议相对形式，不是本站路径
  if (/%(2f|5c)/i.test(rawUrl.split('?')[0])) return null

  let url
  try {
    url = new URL(rawUrl, 'http://localhost')
  } catch {
    return null
  }
  let decoded
  try {
    decoded = decodeURIComponent(url.pathname)
  } catch {
    return null
  }
  // 解码后才出现的分隔符/控制字符：上游会按它们的语义再切一次，两边理解不一致
  if (/[?#\\\u0000]/.test(decoded)) return null

  const segments = []
  for (const segment of decoded.split('/')) {
    if (!segment || segment === '.') continue
    if (segment === '..') {
      segments.pop()
      continue
    }
    segments.push(segment)
  }
  return {
    path: `/${segments.join('/')}`,
    segments,
    query: url.search,
  }
}

/** 按段重新编码，保证上游只解码一次就得到 parseTarget 检查过的路径。 */
function encodePath(segments) {
  return `/${segments.map((segment) => encodeURIComponent(segment)).join('/')}`
}

/** 再解一次码，用于挡住“双重编码”的写法；解码失败返回 null。 */
function decodeAgain(value) {
  try {
    return decodeURIComponent(value)
  } catch {
    return null
  }
}

/** 必须挡死的路径：RCE 与配置覆盖。比较用解码后的小写路径。 */
function blocked(normalizedPath, method) {
  const p = normalizedPath.toLowerCase()
  if (p === '/api/mcp' || p.startsWith('/api/mcp/')) {
    return '管理接口 /api/mcp 不对外开放（可 spawn 任意命令）'
  }
  if (p === '/api/models' && method !== 'GET') {
    return '模型配置只能在本机直接改（POST /api/models 会覆盖密钥）'
  }
  if (p.startsWith('/api/models/') && method !== 'GET') {
    return '模型配置只能在本机直接改'
  }
  return null
}

function wantsNoStore(normalizedPath) {
  return normalizedPath.startsWith(`${KV_PREFIX}/`) || normalizedPath.startsWith('/api/assets/')
}

function sendJson(res, status, body, extra = {}) {
  // 发回浏览器的错误详情也可能带路径（上游异常、Node 的 ENOENT 等），统一脱敏
  const safe =
    body && typeof body === 'object' && typeof body.detail === 'string'
      ? { ...body, detail: redactPath(body.detail) }
      : body
  const text = JSON.stringify(safe)
  res.writeHead(status, {
    'Content-Type': 'application/json; charset=utf-8',
    'Content-Length': Buffer.byteLength(text),
    'Cache-Control': 'no-store',
    ...extra,
  })
  res.end(text)
}

// ── 请求日志 ──────────────────────────────────────────────────────────────

function shortDevice(req) {
  return req?._nsfzDevice ? String(req._nsfzDevice).slice(0, 8) : '-'
}

function errorFields(error) {
  if (!error) return { error: '未知错误' }
  return {
    error: error.message ?? String(error),
    // 单行格式：堆栈压成一行，截断到够定位的深度
    stack: String(error.stack ?? '').replace(/\s+/g, ' ').slice(0, 600),
  }
}

/**
 * 每个请求一行：正常请求 debug，4xx warn，5xx error。
 * 4xx 也记 warn 是因为它们通常是客户端在撞墙（路径错、cookie 丢、限速），
 * 恰恰是排障时想看的；5xx 才是"网关/实例出问题"。
 */
function logRequest(req, res, startedAt) {
  const fields = {
    method: req.method ?? '?',
    path: log.sanitizeUrl(req.url ?? '/'),
    status: res.statusCode,
    durationMs: Date.now() - startedAt,
    device: shortDevice(req),
  }
  if (res._nsfzHandshake) {
    // 首次访问的 401 是设计好的握手（顺手种 cookie，浏览器随即重试），不是故障
    log.debug('首次访问，已下发身份，等待浏览器重试', fields)
  } else if (res.statusCode >= 500) log.error('请求失败', fields)
  else if (res.statusCode >= 400) log.warn('请求失败', fields)
  else log.debug('请求完成', fields)
}

// ── 反向代理 ──────────────────────────────────────────────────────────────

function forwardHeaders(req, port) {
  const headers = {}
  for (const [key, value] of Object.entries(req.headers)) {
    const lower = key.toLowerCase()
    if (HOP_BY_HOP.has(lower)) continue
    // 客户端伪造的身份头一律丢弃，避免将来加鉴权时被绕过
    if (lower.startsWith('x-forwarded-') || lower.startsWith('x-real-')) continue
    headers[key] = value
  }
  headers.host = `127.0.0.1:${port}`
  return headers
}

/** 同域名下不同设备的 /kviz 片段可能同名不同内容，任何缓存都会串号。 */
function applyNoStore(outHeaders) {
  outHeaders['cache-control'] = 'private, no-store, max-age=0'
  const upstreamVary = outHeaders.vary ?? ''
  outHeaders.vary = upstreamVary ? `${upstreamVary}, Cookie` : 'Cookie'
}

function proxyHttp(req, res, port, upstreamPath, noStore) {
  const declared = Number(req.headers['content-length'] ?? 0)
  if (declared > MAX_BODY) {
    sendJson(res, 413, { detail: `请求体超过上限 ${MAX_BODY} 字节` })
    return
  }

  const upstream = http.request(
    { host: '127.0.0.1', port, method: req.method, path: upstreamPath, headers: forwardHeaders(req, port) },
    (upstreamRes) => {
      const status = upstreamRes.statusCode ?? 502
      const outHeaders = { ...upstreamRes.headers }
      if (noStore) applyNoStore(outHeaders)

      // 错误响应通常很小。缓冲下来把里面的绝对路径脱敏再发（fz/kviz 的异常信息
      // 可能带磁盘路径）；2xx 一律保持流式，SSE/大文件不受影响。
      const contentType = String(upstreamRes.headers['content-type'] ?? '')
      const bufferError = status >= 400 && contentType.includes('application/json')
      if (bufferError) {
        const chunks = []
        let size = 0
        upstreamRes.on('data', (chunk) => {
          size += chunk.length
          if (size <= 256 * 1024) chunks.push(chunk)
        })
        upstreamRes.on('end', () => {
          let text = Buffer.concat(chunks).toString('utf8')
          if (size <= 256 * 1024) text = redactJsonBody(text)
          const body = Buffer.from(text, 'utf8')
          outHeaders['content-length'] = String(body.length)
          delete outHeaders['transfer-encoding']
          res.writeHead(status, outHeaders)
          res.end(body)
        })
        upstreamRes.on('error', () => res.destroy())
        return
      }

      res.writeHead(status, outHeaders)
      upstreamRes.pipe(res)
    },
  )

  // 客户端提前断开时，别让上游继续跑（fz 只在下一个事件才检查 is_disconnected，
  // 否则一次关页面可能让一次 LLM 调用/渲染白跑到底）
  res.on('close', () => {
    if (!res.writableEnded) upstream.destroy()
  })

  // 只宣称 Content-Length 是不够的：chunked 上传可以绕过上限把内存打满
  let received = 0
  let aborted = false
  req.on('data', (chunk) => {
    if (aborted) return
    received += chunk.length
    if (received > MAX_BODY) {
      aborted = true
      req.unpipe(upstream)
      upstream.destroy()
      if (!res.headersSent) {
        sendJson(res, 413, { detail: `请求体超过上限 ${MAX_BODY} 字节（流式检测）` })
      }
      req.resume()
    }
  })

  upstream.on('error', (error) => {
    if (!res.headersSent) {
      sendJson(res, 502, { detail: `后端实例不可达：${error.message}` })
    } else {
      res.destroy()
    }
  })

  req.pipe(upstream)
}

function proxyUpgrade(req, socket, head, port, meta = {}) {
  const headerLines = [`${req.method} ${req.url} HTTP/1.1`]
  // ⚠️ 不能用 forwardHeaders：它按 RFC 过滤逐跳头，而 WS 握手**必须**带
  // Connection: Upgrade / Upgrade: websocket。过滤掉之后上游只收到一个普通 GET，
  // FastAPI 的 WebSocket 路由不匹配，回 404（实测）。
  const headers = {}
  for (const [key, value] of Object.entries(req.headers)) {
    const lower = key.toLowerCase()
    if (lower.startsWith('x-forwarded-') || lower.startsWith('x-real-')) continue
    headers[key] = value
  }
  headers.host = `127.0.0.1:${port}`
  headers.connection = 'Upgrade'
  headers.upgrade = 'websocket'
  for (const [key, value] of Object.entries(headers)) {
    if (Array.isArray(value)) {
      for (const v of value) headerLines.push(`${key}: ${v}`)
    } else if (value !== undefined) {
      headerLines.push(`${key}: ${value}`)
    }
  }

  const upstream = net.connect(port, '127.0.0.1', () => {
    upstream.write(headerLines.join('\r\n') + '\r\n\r\n')
    if (head?.length) upstream.write(head)
    upstream.pipe(socket)
    socket.pipe(upstream)
  })
  const destroy = () => {
    upstream.destroy()
    socket.destroy()
  }
  upstream.on('error', (error) => {
    log.warn('WS 上游连接错误', { ...meta, port, error: error.message })
    destroy()
  })
  socket.on('error', (error) => {
    // 客户端关页面/断网很常见，不算网关故障
    log.debug('WS 客户端连接错误', { ...meta, port, error: error.message })
    destroy()
  })
  socket.on('close', () => upstream.destroy())
}

// ── 静态文件 ──────────────────────────────────────────────────────────────

function serveStatic(req, res, normalizedPath) {
  // 静态资源只认读方法。之前对 POST/PUT/DELETE 也照样吐文件（实测 DELETE /favicon.svg 返回 200），
  // 既不安全也不符合语义——扫描器/中间层可能据此判断"这个路径可写"。
  const method = req.method ?? 'GET'
  if (method !== 'GET' && method !== 'HEAD') {
    res.writeHead(405, {
      Allow: 'GET, HEAD',
      'Content-Type': 'text/plain; charset=utf-8',
      'Cache-Control': 'no-store',
    })
    res.end('Method Not Allowed')
    return
  }

  const root = paths.boardDist
  let file = path.resolve(root, `.${normalizedPath}`)

  // 不能用 startsWith(root)：board/dist 与 board/dist-evil 都能通过前缀判断
  const rel = path.relative(root, file)
  if (rel.startsWith('..') || path.isAbsolute(rel)) {
    sendJson(res, 403, { detail: '越界路径' })
    return
  }

  let stat = existsSync(file) ? statSync(file) : null
  if (!stat || stat.isDirectory()) {
    if (path.extname(normalizedPath) === '') {
      file = path.join(root, 'index.html')
      stat = existsSync(file) ? statSync(file) : null
    }
  }

  if (!stat || !stat.isFile()) {
    sendJson(res, 404, { detail: '未找到' })
    return
  }

  const ext = path.extname(file).toLowerCase()
  const hashed = normalizedPath.startsWith('/assets/')
  res.writeHead(200, {
    'Content-Type': MIME[ext] ?? 'application/octet-stream',
    'Content-Length': stat.size,
    'Cache-Control': hashed ? 'public, max-age=31536000, immutable' : 'no-cache',
  })
  if (req.method === 'HEAD') {
    res.end()
    return
  }
  const stream = createReadStream(file)
  stream.on('error', () => {
    if (!res.headersSent) sendJson(res, 500, { detail: '读取文件失败' })
    else res.destroy()
  })
  stream.pipe(res)
}

// ── 主服务 ────────────────────────────────────────────────────────────────

const host = cliOption('--host') ?? config.gateway.host
const port = Number(process.env.NSFZ_GATEWAY_PORT ?? config.gateway.port)

// 上次若是被硬杀（关窗口/任务管理器/崩溃），SIGINT 处理器不会执行，子进程会留下来。
// 先按「记录的端口」收（兜住 launcher 先退出、真实 python 变孤儿），再按 PID 收并清空记录。
reapRecordedPorts(instancesLog)
reapStaleChildren(instancesLog)

const instances = new InstanceManager(instancesLog)
instances.startSweeper()

async function handle(req, res) {
  const target = parseTarget(req.url ?? '/')
  if (!target) {
    sendJson(res, 400, { detail: '非法路径' })
    return
  }
  const { path: pathname, query } = target

  const deny =
    blocked(pathname, req.method ?? 'GET') ??
    blocked(decodeAgain(pathname) ?? '', req.method ?? 'GET')
  if (deny) {
    sendJson(res, 403, { detail: deny })
    return
  }

  const isApi = pathname === '/api' || pathname.startsWith('/api/')
  const isKviz = pathname === KV_PREFIX || pathname.startsWith(`${KV_PREFIX}/`)

  // 设备身份：**只有带 cookie 的请求才算一个设备**。
  let deviceId = verifyCookie(readCookie(req))
  if (!deviceId && (isApi || isKviz)) {
    // 没有身份不给工作区：顺手种一个 cookie 让浏览器重试，但**不记录设备、不拉起实例**，
    // 这样扫描器 ping /api/* 只会拿到 401。
    if (!allowNewDevice()) {
      sendJson(res, 429, { detail: '请求过于频繁，请稍后再试' }, { 'Retry-After': '60' })
      return
    }
    req._nsfzDevice = randomBytes(16).toString('hex')
    // 这是**正常握手**（浏览器第一次访问必然没有 cookie），不是错误：
    // 标记一下，让请求日志按 debug 打，别在 info 级别刷 WARN。
    res._nsfzHandshake = true
    sendJson(
      res,
      401,
      { detail: '工作区尚未初始化，请刷新页面' },
      { 'Set-Cookie': cookieHeaderFor(req._nsfzDevice, wantsSecureCookie(req)) },
    )
    return
  }
  if (!deviceId) {
    // 静态资源不需要身份，直接给。
    // ⚠️ 以前在这里 mint 设备（"打开即用"），后果很糟：首屏要等实例冷启动（实测 4.7s），
    // 慢到被浏览器重试/中断时，每次重试都没有 cookie，于是**一个访客变成两个设备、
    // 两个插槽、两次冷启动**。现在身份留到第一个 /api 请求再建。
    serveStatic(req, res, pathname)
    return
  }
  req._nsfzDevice = deviceId
  touchDevice(deviceId, req)

  if (isApi || isKviz) {
    // 冷启动要 2–4 秒，客户端可能在这期间就断开。必须**先**挂 close 监听：
    // 否则 begin() 之后再挂，close 早已触发过，active 永远减不回 0，
    // 该实例再也不被空闲回收，累积 4 次就把 maxConcurrent 占死。
    let closed = false
    const onClose = () => {
      closed = true
      instances.end(deviceId)
    }
    res.once('close', onClose)

    const inst = await instances.ensure(deviceId)
    instances.begin(deviceId)
    if (closed || res.destroyed) {
      instances.end(deviceId)
      res.removeListener('close', onClose)
      return
    }

    if (isApi) {
      proxyHttp(req, res, inst.fzPort, `${encodePath(target.segments)}${query}`, false)
    } else {
      // kviz serve 以 / 为根托管 sessions 目录，必须剥掉 /kviz 前缀
      // （Vite dev 的 proxy 也是这么做的，见 board/vite.config.ts 的 rewrite）
      const rest = target.segments.slice(1)
      proxyHttp(req, res, inst.kvizPort, `${encodePath(rest)}${query}`, true)
    }
    return
  }

  // ⚠️ 这里曾经 await instances.ensure(deviceId) 来"预热实例"，让首屏不用等。
  // 代价是 GET / 要 4–5 秒，慢到被浏览器重试，而重试没有 cookie，于是每次重试都
  // 新建一个设备、占一个插槽。静态页保持毫秒级；实例由第一个 /api 请求按需拉起。
  serveStatic(req, res, pathname)
}

const server = http.createServer((req, res) => {
  const startedAt = Date.now()
  res.once('finish', () => logRequest(req, res, startedAt))
  handle(req, res).catch((error) => {
    log.error('请求处理异常', {
      method: req.method ?? '?',
      path: log.sanitizeUrl(req.url ?? '/'),
      device: shortDevice(req),
      ...errorFields(error),
    })
    if (!res.headersSent) {
      sendJson(res, 500, { detail: '网关内部错误' })
    } else {
      res.destroy()
    }
  })
})

server.on('upgrade', (req, socket, head) => {
  void (async () => {
    const remote = req.socket?.remoteAddress ?? '-'
    const pathText = log.sanitizeUrl(req.url ?? '/')
    try {
      const target = parseTarget(req.url ?? '/')
      if (!target || !(target.path === '/ws' || target.path.startsWith('/ws/'))) {
        log.warn('WS 升级被拒', { reason: '非 WS 路径', path: pathText, remote })
        socket.destroy()
        return
      }
      // 防跨站 WebSocket：浏览器会带 Origin，必须是本站
      const origin = req.headers.origin
      if (origin) {
        let originHost = ''
        try {
          originHost = new URL(origin).host
        } catch {
          originHost = ''
        }
        if (originHost && originHost !== (req.headers.host ?? '')) {
          log.warn('WS 升级被拒', { reason: '跨站 Origin', origin: originHost, remote })
          socket.write('HTTP/1.1 403 Forbidden\r\n\r\n')
          socket.destroy()
          return
        }
      }
      const deviceId = verifyCookie(readCookie(req))
      if (!deviceId) {
        log.warn('WS 升级被拒', { reason: '缺少设备 cookie', path: pathText, remote })
        socket.write('HTTP/1.1 401 Unauthorized\r\n\r\n')
        socket.destroy()
        return
      }
      req._nsfzDevice = deviceId
      touchDevice(deviceId, req)
      // 同 HTTP 分支：close 监听必须在 await 之前挂上，否则冷启动期间断开会让 active 卡住
      let closed = false
      socket.once('close', () => {
        closed = true
        instances.end(deviceId)
      })
      const inst = await instances.ensure(deviceId)
      instances.begin(deviceId)
      if (closed || socket.destroyed) {
        instances.end(deviceId)
        return
      }
      log.debug('WS 升级', {
        device: shortDevice(req),
        path: pathText,
        remote,
        fz: inst.fzPort,
      })
      proxyUpgrade(req, socket, head, inst.fzPort, { device: shortDevice(req), path: pathText })
    } catch (error) {
      log.error('WS 升级失败', {
        path: pathText,
        remote,
        device: shortDevice(req),
        ...errorFields(error),
      })
      socket.destroy()
    }
  })()
})

// 畸形请求（如非法 chunk）不应该打挂进程
server.on('clientError', (error, socket) => {
  log.debug('畸形 HTTP 请求', { remote: socket.remoteAddress ?? '-', error: error.code ?? error.message })
  if (socket.writable) socket.end('HTTP/1.1 400 Bad Request\r\n\r\n')
  else socket.destroy()
})

// 端口被占用之类的启动错误要给一句人话，而不是一个未捕获异常
server.on('error', (error) => {
  log.error('监听失败', { addr: `${host}:${port}`, error: error.message })
  process.exit(1)
})

// SSE 是长连接：Node 的默认 requestTimeout(300s)/timeout 会把它掐掉
server.requestTimeout = 0
server.headersTimeout = 120000
server.timeout = 0
server.keepAliveTimeout = 65000

server.listen(port, host, () => {
  log.info('网关已启动', {
    addr: `http://${host}:${port}`,
    boardDist: paths.boardDist,
    usersDir: paths.usersDir,
    maxConcurrent: config.instances.maxConcurrent,
    idleTimeout: `${Math.round(config.instances.idleTimeoutMs / 60000)}min`,
    kgraph: config.kgraph?.enabled === true ? 'on' : 'off',
    logLevel: log.level,
    logFile: log.file ?? 'stdio',
  })
  if (host === '127.0.0.1') {
    log.info('只监听本机；frpc 指向 127.0.0.1 即可对外', { port })
  }
})

let closing = false
async function shutdown(signal) {
  if (closing) return
  closing = true
  log.info('收到信号，开始关闭', { signal, devices: instances.live.size })
  const startedAt = Date.now()
  flushDevices()
  server.close()
  const stopped = await instances.stopAll()
  log.info('关闭完成', {
    signal,
    stopped: stopped.filter((item) => item.ok).length,
    totalMs: Date.now() - startedAt,
  })
  await log.close()
  process.exit(0)
}
process.on('SIGINT', () => void shutdown('SIGINT'))
process.on('SIGTERM', () => void shutdown('SIGTERM'))
// 兜底：任何走到 exit 的路径（包括未捕获异常）都同步收掉子进程。
// SIGKILL / 关窗口 / 任务管理器结束 走不到这里，靠下次启动的 reapStaleChildren()。
process.on('exit', () => {
  try {
    instances.killAllSync()
  } catch {
    /* 退出阶段不再抛 */
  }
  try {
    if (existsSync(lockFile) && Number(readFileSync(lockFile, 'utf8').trim()) === process.pid) {
      rmSync(lockFile, { force: true })
    }
  } catch {
    /* 同上 */
  }
})
process.on('unhandledRejection', (reason) => {
  log.error('未处理的 Promise 拒绝', errorFields(reason))
})
