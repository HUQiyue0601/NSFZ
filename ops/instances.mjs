/**
 * 动态实例管理：按需拉起、空闲回收、超限 LRU 驱逐。
 *
 * 设计要点（也是"动态槽位"的全部含义）：
 * - 端口是临时的：从端口段里借，进程一停就还回去，不进持久表。
 * - 数据目录是永久的：deviceId → users/<id>，回收进程不动它，下次挂回同一个目录。
 * - 冷启动 2–8 秒：由 gateway 在 GET / 时 await，用户看到的是"页面慢一点"而非白屏。
 */
import { spawn, spawnSync } from 'node:child_process'
import { existsSync, readFileSync, writeFileSync } from 'node:fs'
import { createServer } from 'node:net'
import path from 'node:path'

import { config, paths } from './paths.mjs'
import { prepareDevice } from './templates.mjs'

const SEP = process.platform === 'win32' ? ';' : ':'

/** 进程输出环形缓冲：启动失败时把原始输出回给调用方，而不是只给一个超时。 */
class LogTail {
  constructor(limit = 40) {
    this.lines = []
    this.stderr = []
    this.limit = limit
  }
  push(chunk, source = 'stdout') {
    const text = chunk.toString('utf8')
    for (const line of text.split(/\r?\n/)) {
      if (!line.trim()) continue
      this.lines.push(line)
      if (this.lines.length > this.limit) this.lines.shift()
      if (source === 'stderr') {
        // stderr 单独留一份：排障时先看报错，stdout 里的进度日志会把它挤掉
        this.stderr.push(line)
        if (this.stderr.length > this.limit) this.stderr.shift()
      }
    }
  }
  /**
   * 取最后 count 行。source='stderr' 时优先返回 stderr；stderr 为空
   * （比如进程只往 stdout 打了东西就崩了）则退回合并输出，别让现场变成空白。
   */
  tailLines(count = 20, source = 'all') {
    const list = source === 'stderr' && this.stderr.length > 0 ? this.stderr : this.lines
    return list.slice(-count)
  }
  toString() {
    return this.lines.join('\n')
  }
}

/**
 * 统一挂子进程输出。
 *
 * stdout/stderr 都收集：uvicorn/fz 的部分报错会走 stdout，只看 stderr 会漏；
 * stderr 另外留一份，失败时按需求优先打它。
 * spawn 失败（ENOENT/EACCES）是**异步 error 事件**，不挂监听会变成未捕获异常
 * 直接把网关打崩；这里把它写进 tail，让健康检查超时的报错带上真正原因。
 */
function attachTail(child) {
  const tail = new LogTail()
  child.stdout.on('data', (chunk) => tail.push(chunk, 'stdout'))
  child.stderr.on('data', (chunk) => tail.push(chunk, 'stderr'))
  child.on('error', (error) => tail.push(Buffer.from(`[spawn] ${error.message}\n`), 'stderr'))
  return tail
}

function portFree(port) {
  return new Promise((resolve) => {
    const probe = createServer()
    probe.once('error', () => resolve(false))
    probe.once('listening', () => probe.close(() => resolve(true)))
    probe.listen(port, '127.0.0.1')
  })
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms))
}

/**
 * 按 PID 结束整棵进程树，跨平台。
 *
 * POSIX：我们的子进程都用 `detached: true` 起，是独立进程组的组长，`kill(-pid)` 能带走
 * 它 spawn 的 kviz MCP 子进程；不是组长时回退到只杀该 pid。
 * Windows：`taskkill /T /F`。
 */
function killPidTree(pid) {
  if (!Number.isInteger(pid) || pid <= 0) return false
  if (process.platform === 'win32') {
    const res = spawnSync('taskkill', ['/PID', String(pid), '/T', '/F'], {
      stdio: 'ignore',
      windowsHide: true,
    })
    return res.status === 0
  }
  try {
    process.kill(-pid, 'SIGKILL')
    return true
  } catch {
    try {
      process.kill(pid, 'SIGKILL')
      return true
    } catch {
      return false
    }
  }
}

function killTree(child) {
  if (!child || child.killed || child.exitCode !== null) return
  killPidTree(child.pid)
}

/** 读 JSON 时剥掉 UTF-8 BOM：PowerShell 的 `Set-Content -Encoding utf8` 会带 BOM，
 *  而 `JSON.parse` 遇到 BOM 直接抛错——手工改过 .children.json / devices.json 就会静默失效。 */
function readJsonLoose(file) {
  return JSON.parse(readFileSync(file, 'utf8').replace(/^\uFEFF/, ''))
}

/**
 * 调 PowerShell 的统一入口。
 *
 * ⚠️ 必须用 `-EncodedCommand`（UTF-16LE base64），不能用 `-Command <script>`：
 * 脚本里的双引号（`"ProcessId=$p"`、`"$($_.LocalPort)|..."`）经过 Windows 命令行拼接后
 * 会被吃掉，PowerShell 把 `|` 当管道解析，直接语法错误并以非 0 退出——
 * 调用方看到的就是"什么都没做"，而且完全没有报错（实测踩过）。
 */
function runPowerShell(script, timeout = 15000) {
  const encoded = Buffer.from(script, 'utf16le').toString('base64')
  return spawnSync('powershell', ['-NoProfile', '-NonInteractive', '-EncodedCommand', encoded], {
    encoding: 'utf8',
    windowsHide: true,
    timeout,
  })
}

/** 批量取进程命令行（一次调用，启动时用一次）。 */
function queryCommandLines(pids) {
  if (pids.length === 0) return { ok: true, map: {} }

  // POSIX：直接读 /proc，不依赖任何外部命令；cmdline 是 NUL 分隔的 argv
  if (process.platform !== 'win32') {
    const map = {}
    for (const pid of pids) {
      try {
        const raw = readFileSync(`/proc/${pid}/cmdline`, 'utf8')
        const text = raw.split('\0').filter(Boolean).join(' ')
        if (text) map[pid] = text
      } catch {
        /* 进程已不存在 */
      }
    }
    return { ok: true, map }
  }

  const filter = pids.map((pid) => `$_.ProcessId -eq ${pid}`).join(' -or ')
  const script =
    `Get-CimInstance Win32_Process | Where-Object { ${filter} } | ` +
    'ForEach-Object { "$($_.ProcessId)|$($_.CommandLine)" }'
  const res = runPowerShell(script)
  if (res.error || res.status !== 0) return { ok: false, map: {} }
  const map = {}
  for (const line of (res.stdout ?? '').split(/\r?\n/)) {
    const at = line.indexOf('|')
    if (at <= 0) continue
    map[line.slice(0, at).trim()] = line.slice(at + 1)
  }
  return { ok: true, map }
}

/**
 * 回收上一次运行遗留的实例（按 PID）。
 *
 * 网关被硬杀（关窗口、任务管理器结束、崩溃）时 SIGINT 处理器不会执行，而
 * Windows 不会因为父进程消失就结束子进程。所以每次启动先读上次记下的 PID，
 * 并且**核对命令行里的标记**（fz 的 `--port N` / kviz 的 `--root <路径>`）——
 * 只认 PID 会在 Windows PID 复用时误杀无关进程。
 *
 * ⚠️ 查询失败（PowerShell 缺失/超时）时**必须保留** PID 文件，否则以后再也无法回收。
 */
export function reapStaleChildren(log = console) {
  if (!existsSync(paths.childFile)) return 0
  let entries = []
  try {
    entries = readJsonLoose(paths.childFile)
  } catch {
    return 0
  }
  const pids = entries.map((e) => Number(e?.pid)).filter((pid) => Number.isInteger(pid) && pid > 0)
  if (pids.length === 0) {
    writeFileSync(paths.childFile, '[]', 'utf8')
    return 0
  }

  const { ok, map } = queryCommandLines(pids)
  if (!ok) {
    log.warn?.('无法查询进程命令行，保留 .children.json 待下次回收')
    return 0
  }

  let killed = 0
  for (const entry of entries) {
    const pid = Number(entry?.pid)
    const line = map[pid]
    if (!line) continue // 进程已不存在
    // kviz 的窗口 launcher 命令行里可能没有 "python"，两种都认
    if (!/python|kviz/i.test(line)) continue // PID 被复用成了别的程序
    if (entry.marker && !line.includes(entry.marker)) continue // 不是我们那次起的
    if (killPidTree(pid)) killed += 1
  }
  writeFileSync(paths.childFile, '[]', 'utf8')
  if (killed > 0) log.warn?.(`回收上次遗留的进程 ${killed} 个`)
  return killed
}

/**
 * 按「记录的端口」回收：只扫 `.children.json` 里出现过的端口，**不扫整个端口池**。
 *
 * 为什么不能全池扫：端口段里可能还有用户手工起的调试实例、或另一份 checkout 的实例，
 * 全池扫描会在网关启动时把它们静默杀掉（实测过）。而真正的孤儿场景——launcher 先退出、
 * 真实 python 继续监听——端口一定还在 `.children.json` 里，所以只扫记录过的端口就够。
 *
 * 匹配同时要求「端口对得上」与「命令行含该条记录的标记」，因此不会误杀别的目录/别的程序。
 */
export function reapRecordedPorts(log = console) {
  // Windows 专有补偿：venv 的 .exe 是 launcher，真实 python 是它的子进程，
  // launcher 先死时只剩子进程监听端口，按 PID 查不到。POSIX 上 pip 的 console_script
  // 本身就是解释器进程（shebang），不存在这一层，`reapStaleChildren` 读 /proc 即可覆盖。
  if (process.platform !== 'win32') return 0
  if (!existsSync(paths.childFile)) return 0
  let entries = []
  try {
    entries = readJsonLoose(paths.childFile)
  } catch {
    return 0
  }
  const wanted = entries
    .map((e) => ({ port: Number(e?.port), marker: String(e?.marker ?? '') }))
    .filter((e) => Number.isInteger(e.port) && e.port > 0 && e.marker)
  if (wanted.length === 0) return 0

  const ports = [...new Set(wanted.map((e) => e.port))]
  const cond = ports.map((port) => `$_.LocalPort -eq ${port}`).join(' -or ')
  const script =
    `Get-NetTCPConnection -State Listen | Where-Object { ${cond} } | ForEach-Object { ` +
    '$p=$_.OwningProcess; $c=(Get-CimInstance Win32_Process -Filter "ProcessId=$p").CommandLine; ' +
    '"$($_.LocalPort)|$p|$c" }'
  const res = runPowerShell(script)
  if (res.error || res.status !== 0) {
    log.warn?.('端口回收查询失败，保留 .children.json 待下次')
    return 0
  }

  let killed = 0
  for (const line of (res.stdout ?? '').split(/\r?\n/)) {
    const parts = line.split('|')
    if (parts.length < 3) continue
    const port = Number(parts[0])
    const pid = Number(parts[1])
    const command = parts.slice(2).join('|')
    if (!Number.isInteger(pid) || pid <= 0) continue
    const hit = wanted.some((entry) => entry.port === port && command.includes(entry.marker))
    if (!hit) continue
    if (killPidTree(pid)) killed += 1
  }
  if (killed > 0) log.warn?.(`按记录的端口回收了遗留进程 ${killed} 个`)
  return killed
}

export class InstanceManager {
  constructor(log = console) {
    this.log = log
    /** deviceId → { fzPort, kvizPort, fz, kviz, lastActivity, startedAt, active } */
    this.live = new Map()
    /** deviceId → Promise（并发请求去重） */
    this.pending = new Map()
    /** 已借出的端口 */
    this.usedPorts = new Set()
    this._sweeper = null
  }

  get(deviceId) {
    const inst = this.live.get(deviceId)
    if (inst) inst.lastActivity = Date.now()
    return inst ?? null
  }

  /** 有打开的 SSE/WS 连接时不算空闲（见 startSweeper）。 */
  begin(deviceId) {
    const inst = this.live.get(deviceId)
    if (inst) {
      inst.active += 1
      inst.lastActivity = Date.now()
    }
  }

  end(deviceId) {
    const inst = this.live.get(deviceId)
    if (inst) {
      inst.active = Math.max(0, inst.active - 1)
      inst.lastActivity = Date.now()
    }
  }

  /** 把当前活着的子进程 PID 落到磁盘，供下次启动时回收（硬死的情况）。 */
  recordChildren() {
    const entries = []
    for (const inst of this.live.values()) {
      if (inst.fz?.pid) {
        entries.push({ pid: inst.fz.pid, port: inst.fzPort, role: 'fz', marker: `--port ${inst.fzPort}` })
      }
      if (inst.kviz?.pid) {
        entries.push({
          pid: inst.kviz.pid,
          port: inst.kvizPort,
          role: 'kviz',
          marker: inst.kvizSessions,
        })
      }
      if (inst.kg?.pid) {
        entries.push({ pid: inst.kg.pid, port: inst.kgPort, role: 'kgraph', marker: `--port ${inst.kgPort}` })
      }
    }
    try {
      writeFileSync(paths.childFile, JSON.stringify(entries), 'utf8')
    } catch {
      /* 磁盘问题不应影响服务 */
    }
  }

  /** 同步杀掉所有存活实例（只能用在退出钩子里）。 */
  killAllSync() {
    for (const inst of this.live.values()) {
      killTree(inst.kg)
      killTree(inst.fz)
      killTree(inst.kviz)
    }
    this.live.clear()
    this.recordChildren()
  }

  stats() {
    return [...this.live.entries()].map(([id, i]) => ({
      device: id.slice(0, 8),
      fzPort: i.fzPort,
      kvizPort: i.kvizPort,
      kgPort: i.kgPort,
      idleSec: Math.round((Date.now() - i.lastActivity) / 1000),
      active: i.active,
    }))
  }

  async ensure(deviceId) {
    const existing = this.get(deviceId)
    if (existing) return existing

    const inFlight = this.pending.get(deviceId)
    if (inFlight) return inFlight

    const task = this._spawn(deviceId).finally(() => this.pending.delete(deviceId))
    this.pending.set(deviceId, task)
    return task
  }

  async _ensureCapacity() {
    const max = config.instances.maxConcurrent
    // 正在启动的也要算进来，否则同时来两个新设备会瞬时超限
    const occupied = this.live.size + this.pending.size
    if (occupied < max) return
    const victim = [...this.live.entries()]
      .filter(([, inst]) => inst.active === 0) // 有活跃 SSE/WS 的不要驱逐
      .sort((a, b) => a[1].lastActivity - b[1].lastActivity)[0]
    if (!victim) {
      throw new Error(`并发实例已达上限 ${max}，且都在使用中，请稍后再试`)
    }
    this.log.info('实例已达上限，回收最空闲的实例', {
      limit: max,
      device: victim[0].slice(0, 8),
      idleSec: Math.round((Date.now() - victim[1].lastActivity) / 1000),
    })
    await this.stop(victim[0], 'evicted')
  }

  async _takePort(start, end) {
    for (let port = start; port <= end; port += 1) {
      if (this.usedPorts.has(port)) continue
      if (!(await portFree(port))) continue
      this.usedPorts.add(port)
      return port
    }
    throw new Error(`端口段 ${start}-${end} 已耗尽`)
  }

  _releasePort(port) {
    this.usedPorts.delete(port)
  }

  async _startKvizServe(dirs, kvizPort) {
    const child = spawn(
      paths.kvizExe,
      ['serve', '--port', String(kvizPort), '--host', '127.0.0.1', '--root', dirs.kvizSessions],
      {
        cwd: paths.kvizDir,
        env: { ...process.env, KVIZ_HOME: dirs.kvizHome },
        stdio: ['ignore', 'pipe', 'pipe'],
        windowsHide: true,
        detached: process.platform !== 'win32',
      },
    )
    return { child, tail: attachTail(child) }
  }

  async _startFz(dirs, fzPort, kgUrl) {
    const child = spawn(
      paths.fzPython,
      ['-m', 'uvicorn', 'fz_ctx_manager.app:app', '--host', '127.0.0.1', '--port', String(fzPort)],
      {
        cwd: paths.fzDir, // load_dotenv() 从 cwd 读 .env；FZ_DATA_DIR 由我们显式覆盖
        env: {
          ...process.env,
          FZ_HOST: '127.0.0.1',
          FZ_PORT: String(fzPort),
          FZ_DATA_DIR: dirs.data,
          // 每个实例指向自己的 kgraph；关掉图能力时置空，graph_query 就不会注册
          GRAPH_RETRIEVAL_URL: kgUrl,
          GRAPH_RETRIEVAL_TIMEOUT: '10',
          PYTHONPATH: path.join(paths.fzDir, 'src') + (process.env.PYTHONPATH ? SEP + process.env.PYTHONPATH : ''),
        },
        stdio: ['ignore', 'pipe', 'pipe'],
        windowsHide: true,
        detached: process.platform !== 'win32',
      },
    )
    return { child, tail: attachTail(child) }
  }

  /**
   * 每个设备一个 kgraph，`KG_HARNESS_URL` 指向该设备的 fz。
   *
   * 这是把图能力接进多实例的唯一不改仓库代码的做法：
   * - kgraph 的 harness 地址是单值配置（config.py:107），无法按会话切换；
   *   若共用一个 kgraph，设备会话的 chunk 会去 8300 取 → 404 → snippets 静默为空；
   * - kgraph 通过 WS 把自己注册到 harness 上，一个 kgraph 只能挂一个 fz。
   * 所以"一设备一 kg"既让 graph_query 有正确的原文来源，也让 frontend_kg_* 工具真正可用。
   */
  async _startKgraph(dirs, kgPort, fzPort) {
    const child = spawn(
      paths.kgPython,
      ['-m', 'uvicorn', 'kgraph.app:app', '--host', '127.0.0.1', '--port', String(kgPort)],
      {
        cwd: paths.kgraphDir,
        env: {
          ...process.env,
          KG_HOST: '127.0.0.1',
          KG_PORT: String(kgPort),
          KG_DATA_DIR: dirs.kgData,
          KG_HARNESS_URL: `http://127.0.0.1:${fzPort}`,
          KG_AUTO_REGISTER: 'true',
          PYTHONPATH: path.join(paths.kgraphDir, 'src') + (process.env.PYTHONPATH ? SEP + process.env.PYTHONPATH : ''),
        },
        stdio: ['ignore', 'pipe', 'pipe'],
        windowsHide: true,
        detached: process.platform !== 'win32',
      },
    )
    return { child, tail: attachTail(child) }
  }

  /** kviz serve 必须真的在监听，否则片段会 502（fz 健康不代表它健康）。 */
  async _waitKvizServe(short, kvizPort, deadline, stats) {
    const target = `http://127.0.0.1:${kvizPort}/`
    let attempts = 0
    for (;;) {
      attempts += 1
      try {
        const res = await fetch(target, { signal: AbortSignal.timeout(1200) })
        if (res.ok) {
          // 从「拉起 kviz」算起；确认点在 fz/MCP 之后，所以这个数包含那段等待
          stats.kvizServeMs = Date.now() - stats.kvizStartedAt
          this.log.info('kviz serve 就绪', {
            device: short,
            port: kvizPort,
            attempts,
            elapsedMs: stats.kvizServeMs,
          })
          return
        }
        this.log.debug('kviz serve 健康检查重试', {
          device: short,
          attempt: attempts,
          target,
          error: `HTTP ${res.status}`,
        })
      } catch (error) {
        this.log.debug('kviz serve 健康检查重试', {
          device: short,
          attempt: attempts,
          target,
          error: error.message,
        })
      }
      if (Date.now() > deadline) throw new Error(`kviz serve 未在时限内就绪（端口 ${kvizPort}）`)
      await sleep(200)
    }
  }

  /** kgraph serve 必须真的在监听，并且 WS 已挂到本实例的 fz 上。 */
  async _waitKgraph(short, kgPort, deadline, stats) {
    const target = `http://127.0.0.1:${kgPort}/api/health`
    let attempts = 0
    for (;;) {
      attempts += 1
      try {
        const res = await fetch(target, { signal: AbortSignal.timeout(1500) })
        if (res.ok) {
          const body = await res.json()
          if (body.ok === true && body.bridge?.status === 'connected') {
            stats.kgraphReadyMs = Date.now() - stats.kgStartedAt
            this.log.info('kgraph 就绪', {
              device: short,
              port: kgPort,
              attempts,
              elapsedMs: stats.kgraphReadyMs,
            })
            return
          }
          this.log.debug('kgraph 健康检查重试', {
            device: short,
            attempt: attempts,
            target,
            error: `bridge=${body.bridge?.status ?? 'unknown'}`,
          })
        } else {
          this.log.debug('kgraph 健康检查重试', {
            device: short,
            attempt: attempts,
            target,
            error: `HTTP ${res.status}`,
          })
        }
      } catch (error) {
        this.log.debug('kgraph 健康检查重试', {
          device: short,
          attempt: attempts,
          target,
          error: error.message,
        })
      }
      if (Date.now() > deadline) throw new Error(`kgraph 未在时限内就绪（端口 ${kgPort}）`)
      await sleep(250)
    }
  }

  /** kgraph 通过 WS 把 7 个工具注册到 fz；返回工具数（0 = 超时）。 */
  async _waitKgTools(short, fzPort, deadline) {
    const target = `http://127.0.0.1:${fzPort}/api/health`
    const since = Date.now()
    let attempts = 0
    for (;;) {
      attempts += 1
      try {
        const res = await fetch(target, { signal: AbortSignal.timeout(1500) })
        if (res.ok) {
          const body = await res.json()
          const tools = (body.tools ?? []).filter((t) => String(t).startsWith('frontend_kg_')).length
          if (tools > 0) {
            this.log.info('kgraph 工具注册完成', {
              device: short,
              port: fzPort,
              tools,
              attempts,
              elapsedMs: Date.now() - since,
            })
            return tools
          }
          this.log.debug('kgraph 工具注册检查', { device: short, attempt: attempts, target, tools })
        } else {
          this.log.debug('kgraph 工具注册检查', {
            device: short,
            attempt: attempts,
            target,
            error: `HTTP ${res.status}`,
          })
        }
      } catch (error) {
        this.log.debug('kgraph 工具注册检查', {
          device: short,
          attempt: attempts,
          target,
          error: error.message,
        })
      }
      if (Date.now() > deadline) return 0
      await sleep(250)
    }
  }

  /**
   * 等实例真正可用。
   *
   * 分三段：/api/health 200 且 models>0 → /api/mcp 里 kviz 已 connected 且有工具 →
   * kviz serve 端口可访问。任何一段不满足都不算就绪：
   * fz 的 mcp.init() 是**不等就绪**的，实测健康检查通过后还要 1–3 秒工具才注册完；
   * 模型表为空时 board 会提示"尚未配置模型"，用户直接不能对话。
   */
  async _waitHealthy(short, fzPort, kvizPort, tail, deadline, stats) {
    const healthTarget = `http://127.0.0.1:${fzPort}/api/health`
    let health = null
    let attempts = 0
    for (;;) {
      attempts += 1
      if (Date.now() > deadline) {
        throw new Error(`fz 在 ${config.instances.spawnTimeoutMs}ms 内没有就绪\n${tail.toString()}`)
      }
      try {
        const res = await fetch(healthTarget, { signal: AbortSignal.timeout(1500) })
        if (res.ok) {
          const body = await res.json()
          if (typeof body.models === 'number' && body.models > 0) {
            health = body
            break
          }
          this.log.debug('fz 健康检查重试', {
            device: short,
            attempt: attempts,
            target: healthTarget,
            error: `models=${body.models ?? 'missing'}`,
          })
        } else {
          this.log.debug('fz 健康检查重试', {
            device: short,
            attempt: attempts,
            target: healthTarget,
            error: `HTTP ${res.status}`,
          })
        }
      } catch (error) {
        this.log.debug('fz 健康检查重试', {
          device: short,
          attempt: attempts,
          target: healthTarget,
          error: error.message,
        })
      }
      await sleep(300)
    }
    stats.fzReadyMs = Date.now() - stats.fzStartedAt
    this.log.info('fz 健康检查通过', {
      device: short,
      port: fzPort,
      attempts,
      elapsedMs: stats.fzReadyMs,
      models: health.models,
    })

    const mcpDeadline = Math.min(deadline, Date.now() + 15000)
    const mcpTarget = `http://127.0.0.1:${fzPort}/api/mcp`
    const mcpSince = Date.now()
    let mcpAttempts = 0
    for (;;) {
      mcpAttempts += 1
      try {
        const res = await fetch(mcpTarget, { signal: AbortSignal.timeout(1500) })
        if (res.ok) {
          const body = await res.json()
          const servers = body.servers ?? []
          const ready = servers.every((s) => s.status === 'connected' && (s.tools?.length ?? 0) > 0)
          if (servers.length > 0 && ready) {
            stats.mcpMs = Date.now() - mcpSince
            this.log.info('MCP 已就绪', {
              device: short,
              port: fzPort,
              servers: servers.length,
              attempts: mcpAttempts,
              elapsedMs: stats.mcpMs,
            })
            break
          }
          this.log.debug('MCP 就绪检查', {
            device: short,
            attempt: mcpAttempts,
            target: mcpTarget,
            servers: servers.length,
            ready: ready ? 'yes' : 'no',
          })
        } else {
          this.log.debug('MCP 就绪检查', {
            device: short,
            attempt: mcpAttempts,
            target: mcpTarget,
            error: `HTTP ${res.status}`,
          })
        }
      } catch (error) {
        this.log.debug('MCP 就绪检查', {
          device: short,
          attempt: mcpAttempts,
          target: mcpTarget,
          error: error.message,
        })
      }
      if (Date.now() > mcpDeadline) {
        stats.mcpMs = Date.now() - mcpSince
        this.log.warn('fz 的 MCP 未在 15s 内就绪，先放行（工具稍后可用）', {
          device: short,
          port: fzPort,
          attempts: mcpAttempts,
        })
        break
      }
      await sleep(250)
    }

    await this._waitKvizServe(short, kvizPort, deadline, stats)
    return health
  }

  /**
   * 启动失败/子进程崩溃时把最后 20 行输出以 warn 打出。
   *
   * 优先 stderr（真正的报错在那里），stderr 为空则退回合并输出。
   * 一条一行打而不是塞进多行消息：日志约定单行可 grep，多行会把时间戳与
   * 相邻事件搅在一起。
   */
  _dumpTails(short, tails) {
    for (const [role, tail] of tails) {
      const lines = tail?.tailLines?.(20, 'stderr') ?? []
      if (lines.length === 0) continue
      this.log.warn('子进程输出（最后 20 行）', { device: short, child: role, lines: lines.length })
      for (const line of lines) this.log.warn('子进程输出', { device: short, child: role, line })
    }
  }

  async _spawn(deviceId) {
    const short = deviceId.slice(0, 8)
    await this._ensureCapacity()
    const dirs = prepareDevice(deviceId)
    const deadline = Date.now() + config.instances.spawnTimeoutMs
    const withKg = config.kgraph?.enabled === true
    const spawnStartedAt = Date.now()

    const fzPort = await this._takePort(config.ports.fzStart, config.ports.fzEnd)
    let kvizPort
    let kgPort
    let kvizProc
    let kgProc
    let fzProc
    try {
      // 端口要先分配：fz 启动时就要拿到自己的 GRAPH_RETRIEVAL_URL
      kvizPort = await this._takePort(config.ports.kvizStart, config.ports.kvizEnd)
      if (withKg) kgPort = await this._takePort(config.ports.kgStart ?? 8860, config.ports.kgEnd ?? 8959)
      this.log.debug('开始拉起实例', {
        device: short,
        fz: fzPort,
        kviz: kvizPort,
        kgraph: kgPort ?? 'off',
        timeoutMs: config.instances.spawnTimeoutMs,
      })
      const stats = { fzStartedAt: 0, kvizStartedAt: Date.now() }
      kvizProc = await this._startKvizServe(dirs, kvizPort)
      stats.fzStartedAt = Date.now()
      fzProc = await this._startFz(dirs, fzPort, withKg && kgPort ? `http://127.0.0.1:${kgPort}` : '')
      const health = await this._waitHealthy(short, fzPort, kvizPort, fzProc.tail, deadline, stats)

      // fz 就绪之后再起 kgraph：它启动时会连 fz 的 /ws/frontend 注册工具
      if (withKg && kgPort) {
        stats.kgStartedAt = Date.now()
        kgProc = await this._startKgraph(dirs, kgPort, fzPort)
        await this._waitKgraph(short, kgPort, deadline, stats)
        stats.tools = await this._waitKgTools(short, fzPort, Math.min(deadline, Date.now() + 15000))
        if (!stats.tools) {
          this.log.warn('kgraph 尚未注册工具，先放行', { device: short, port: fzPort })
        }
      }

      const inst = {
        deviceId,
        fzPort,
        kvizPort,
        kgPort: kgPort ?? null,
        kvizSessions: dirs.kvizSessions,
        fz: fzProc.child,
        kviz: kvizProc.child,
        kg: kgProc?.child ?? null,
        fzTail: fzProc.tail,
        kvizTail: kvizProc.tail,
        kgTail: kgProc?.tail ?? null,
        lastActivity: Date.now(),
        startedAt: Date.now(),
        active: 0,
      }
      /**
       * 子进程自己退出（崩溃）时必须把整组收掉并归还端口：
       * - 只标记失效不还端口 → 每崩一次泄漏一个端口，几十次后端口段耗尽；
       * - kviz 崩了但 fz 还在 → 新实例会用同一个 users/<id>/data 起第二个 fz，
       *   两个 JsonStore 各自缓存、各自写盘，会丢消息和书。
       */
      const onExit = (role) => (code) => {
        if (this.live.get(deviceId) !== inst) return
        this.live.delete(deviceId)
        killTree(inst.kg)
        killTree(inst.fz)
        killTree(inst.kviz)
        this._releasePort(inst.fzPort)
        this._releasePort(inst.kvizPort)
        if (inst.kgPort) this._releasePort(inst.kgPort)
        this.recordChildren()
        this.log.warn('实例子进程退出，整组已回收，下次请求会重新拉起', {
          device: short,
          role,
          code,
          active: inst.active,
          uptimeSec: Math.round((Date.now() - inst.startedAt) / 1000),
        })
        // 崩溃现场最有价值的是它退出前最后几行输出，不能只留一句"退出了"
        this._dumpTails(short, [
          ['fz', inst.fzTail],
          ['kviz serve', inst.kvizTail],
          ['kgraph', inst.kgTail],
        ])
      }
      fzProc.child.once('exit', onExit('fz'))
      kvizProc.child.once('exit', onExit('kviz serve'))
      kgProc?.child.once('exit', onExit('kgraph'))
      this.live.set(deviceId, inst)
      this.recordChildren()
      this.log.info('拉起成功', {
        device: short,
        fz: fzPort,
        kviz: kvizPort,
        kgraph: inst.kgPort ?? 'off',
        models: health.models,
        totalMs: Date.now() - spawnStartedAt,
        kvizServeMs: stats.kvizServeMs ?? 0,
        fzReadyMs: stats.fzReadyMs ?? 0,
        kgraphReadyMs: stats.kgraphReadyMs ?? 0,
        mcpMs: stats.mcpMs ?? 0,
        tools: stats.tools ?? 0,
      })
      return inst
    } catch (error) {
      this.log.warn('实例启动失败', {
        device: short,
        // 超时错误里带着整段 tail，交给 _dumpTails 分行打；这里只留第一行
        error: String(error.message ?? error).split('\n')[0],
        elapsedMs: Date.now() - spawnStartedAt,
      })
      this._dumpTails(short, [
        ['fz', fzProc?.tail],
        ['kviz serve', kvizProc?.tail],
        ['kgraph', kgProc?.tail],
      ])
      killTree(fzProc?.child)
      killTree(kvizProc?.child)
      killTree(kgProc?.child)
      this._releasePort(fzPort)
      if (kvizPort) this._releasePort(kvizPort)
      if (kgPort) this._releasePort(kgPort)
      // 抛出去的错误只留第一行：原始 message 里带着整段子进程输出，
      // 一路传到网关的"请求失败"日志会变成一条几千字符的单行。
      throw new Error(String(error.message ?? error).split('\n')[0].slice(0, 300))
    }
  }

  async stop(deviceId, reason = 'idle') {
    const inst = this.live.get(deviceId)
    if (!inst) return false
    const short = deviceId.slice(0, 8)
    const stopStartedAt = Date.now()
    this.live.delete(deviceId)
    killTree(inst.kg)
    killTree(inst.fz)
    killTree(inst.kviz)
    this._releasePort(inst.fzPort)
    this._releasePort(inst.kvizPort)
    if (inst.kgPort) this._releasePort(inst.kgPort)
    this.recordChildren()
    this.log.info('回收实例', {
      device: short,
      reason,
      uptimeSec: Math.round((Date.now() - inst.startedAt) / 1000),
      // 有活跃 SSE/WS 时本不该被回收；记下来方便核对调度是否如预期
      active: inst.active,
      fz: inst.fzPort,
      kviz: inst.kvizPort,
      kgraph: inst.kgPort ?? 'off',
      stopMs: Date.now() - stopStartedAt,
    })
    return true
  }

  async stopAll() {
    return Promise.all(
      [...this.live.keys()].map(async (id) => ({
        device: id.slice(0, 8),
        ok: await this.stop(id, 'shutdown'),
      })),
    )
  }

  startSweeper() {
    if (this._sweeper) return
    this._sweeper = setInterval(() => {
      const now = Date.now()
      for (const [id, inst] of this.live) {
        // 有打开的 SSE/WS 连接时不算空闲：用户正看着讲解或等长渲染
        if (inst.active > 0) continue
        if (now - inst.lastActivity > config.instances.idleTimeoutMs) {
          void this.stop(id, 'idle')
        }
      }
    }, config.instances.sweepIntervalMs)
    this._sweeper.unref?.()
  }
}

export { killTree }
