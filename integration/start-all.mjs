#!/usr/bin/env node
/**
 * 一键启动四个服务：fz-ctx-manager、kviz serve、知识图谱（kgraph）、board 开发/预览服务器，
 * 并按 `mcp.servers.json` 注册 MCP server。
 *
 * 用法：
 *   node integration/start-all.mjs            # 启动全部（board 用 Vite dev）
 *   node integration/start-all.mjs --prod     # board 用已构建的 dist（Vite preview）
 *   node integration/start-all.mjs --no-board # 只起后端
 *   node integration/start-all.mjs --no-kg    # 不起知识图谱（graph_query 与
 *                                             #   frontend_kg_* 会随之缺失）
 *   node integration/start-all.mjs --no-mcp   # 跳过 MCP 注册（后端调试用）
 *
 * 每个服务启动后都会验证它**真的可用**（fz `/api/health`、kgraph 的
 * `frontend_kg_*` 注册数、MCP 工具数、board 首页），任一环节没起来就整体退出。
 * 只验证"进程 spawn 成功"是不够的：kgraph 连不上 fz 时进程照样活着、
 * `npm run dev` 也可能几秒后自己退出，而脚本已经打印过"已启动"。
 *
 * Ctrl+C 会一并结束所有子进程。
 *
 * 平台：Windows 与 Linux/macOS 都可运行。
 *   - 可执行文件：Windows 在 `.venv/Scripts/*.exe`，POSIX 在 `.venv/bin/*`（无后缀）。
 *   - 启动：Windows 上 npm 是 `.cmd`，只能经 shell 启动；POSIX 上 npm 带 shebang，
 *     直接 spawn 即可（`shell: false`）。
 *   - 回收：Windows 用 `taskkill /T /F` 结束整棵树；POSIX 让每个子进程 `detached`
 *     自成一个进程组，再用 `kill(-pid)` 整组结束。
 */
import { spawn, spawnSync } from 'node:child_process'
import { existsSync, mkdirSync, readFileSync } from 'node:fs'
import net from 'node:net'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const here = path.dirname(fileURLToPath(import.meta.url))
const workspace = path.resolve(here, '..')

const IS_WIN = process.platform === 'win32'

/**
 * venv 里的可执行文件路径。两个平台的布局不同：
 *   Windows  `<repo>/.venv/Scripts/<name>.exe`
 *   Linux    `<repo>/.venv/bin/<name>`
 * 由这一处派发，避免启动、前置检查、提示文案各写一遍再漂移。
 * `isWin` 参数只为函数级测试保留，生产调用不传（默认用当前平台）。
 */
function venvExecutable(dir, name, isWin = IS_WIN) {
  return path.join(dir, '.venv', isWin ? 'Scripts' : 'bin', `${name}${isWin ? '.exe' : ''}`)
}

const FZ_DIR = path.join(workspace, 'fz-ctx-manager-repository')
const KVIZ_DIR = path.join(workspace, 'manim-modification-repository')
// 目录名这里确实少了字母 w（历史拼写），包名与文档写的是 knowledge-relevancy-graph
const KG_DIR = path.join(workspace, 'knoledge-relevancy-graph')
const BOARD_DIR = path.join(workspace, 'board')
const SERVERS_FILE = path.join(here, 'mcp.servers.json')

/**
 * kviz 的工作区（会话与片段产物）。
 *
 * ⚠️ 单一真相源是 `integration/mcp.servers.json` 里 kviz 条目的 `home`：
 * kviz 由 fz 按那份配置 spawn，写盘位置由它的 `KVIZ_HOME` 决定，而 serve 的
 * `--root` 决定了浏览器能取到的 URL。两处各写一遍就会漂移 —— 曾经表现成
 * 「渲染成功但卡片播放 404」，而且两个目录看起来都是空的。
 */
function kvizHomeFromList({ required = true } = {}) {
  let list
  try {
    list = JSON.parse(readFileSync(SERVERS_FILE, 'utf8').replace(/^\uFEFF/, ''))
  } catch (error) {
    if (!required) return path.join(KVIZ_DIR, '.kviz')
    console.error(`无法读取 ${SERVERS_FILE}：${error.message}`)
    process.exit(1)
  }
  const entry = (list.servers || []).find((item) => item && item.name === 'kviz')
  if (!entry || !entry.home) {
    // --no-mcp 时清单坏了也不该挡住"只起后端"的调试路径
    if (!required) return path.join(KVIZ_DIR, '.kviz')
    console.error(`mcp.servers.json 里缺少 name="kviz" 的 home 字段：${SERVERS_FILE}`)
    process.exit(1)
  }
  return path.isAbsolute(entry.home) ? entry.home : path.resolve(workspace, entry.home)
}

const NO_MCP = process.argv.includes('--no-mcp')
const NO_KG = process.argv.includes('--no-kg')
const NO_BOARD = process.argv.includes('--no-board')
const PROD = process.argv.includes('--prod')
const KVIZ_HOME = kvizHomeFromList({ required: !NO_MCP })
const FFMPEG_BIN = path.join(workspace, '.tools', 'ffmpeg', 'bin')
/**
 * fz 用 tiktoken 估算 token，首次调用会联网下载 o200k_base 编码表（约 3.6MB）。
 * 国内网络下这个地址极慢甚至连不上，会让"导入书籍"整个卡住。
 * 预置缓存目录后完全离线可用。
 */
const TIKTOKEN_CACHE_DIR = path.join(workspace, '.tools', 'tiktoken-cache')
mkdirSync(TIKTOKEN_CACHE_DIR, { recursive: true })

const FZ_PORT = 8300
const KVIZ_PORT = 8765
const KG_PORT = 8400
const BOARD_PORT = 5173

const children = []
let shuttingDown = false

/** 端口是否已被占用。 */
function isPortBusy(port) {
  return new Promise((resolve) => {
    const probe = net
      .createServer()
      .once('error', () => resolve(true))
      .once('listening', () => probe.close(() => resolve(false)))
      .listen(port, '127.0.0.1')
  })
}

function withFfmpeg(env) {
  if (!existsSync(FFMPEG_BIN)) return env
  // 仓库自带的 ffmpeg 只在目录存在时前置；POSIX 上通常用系统 ffmpeg，此时原样返回。
  const separator = IS_WIN ? ';' : ':'
  // ⚠️ Windows 上 process.env 可能同时有 `Path` 与 `PATH`，两者只有大小写之差。
  // 直接写 `PATH` 会让环境块里出现两个条目，子进程取到哪个未定义 ——
  // 实测会取到不含 ffmpeg 的那个。所以先删掉所有大小写变体再只写一个。
  // POSIX 上只有 `PATH`，同一段逻辑等价于"删除再写回"。
  const inherited = Object.entries(env).find(([key]) => key.toUpperCase() === 'PATH')?.[1] ?? ''
  const next = { ...env }
  for (const key of Object.keys(next)) {
    if (key.toUpperCase() === 'PATH') delete next[key]
  }
  next.PATH = `${FFMPEG_BIN}${separator}${inherited}`
  return next
}

function start(label, command, args, options = {}) {
  const child = spawn(command, args, {
    stdio: ['ignore', 'pipe', 'pipe'],
    // Windows：npm 等是 `.cmd`/`.bat`，必须经 shell 才能执行。POSIX：npm 是带
    // shebang 的脚本，spawn 可直执行；这里用 false 才不会多套一层 sh，kill(-pid)
    // 才能对准真正要回收的进程组。
    shell: IS_WIN,
    // POSIX 上给每个子进程独立进程组（shutdown 用 kill(-pid) 整组回收）；
    // Windows 用 taskkill /T，detached 只会多开一个控制台窗口，所以只在 POSIX 开。
    detached: !IS_WIN,
    ...options,
  })
  const prefix = `[${label}]`
  child.stdout?.on('data', (chunk) => process.stdout.write(`${prefix} ${chunk}`))
  child.stderr?.on('data', (chunk) => process.stderr.write(`${prefix} ${chunk}`))
  child.on('error', (error) => {
    // spawn 本身失败（例如 POSIX 上 PATH 里没有 npm）时，Node 会发 'error'；
    // 不监听就是未捕获异常 —— 脚本直接崩掉，已启动的服务留成孤儿占着端口。
    // 这里只记录并摘出列表，由后面的等待/校验逻辑统一 shutdown 退出。
    const index = children.indexOf(child)
    if (index >= 0) children.splice(index, 1)
    if (!shuttingDown) console.error(`${prefix} 启动失败：${error.message}`)
  })
  child.on('exit', (code) => {
    // 已退出的进程移出列表，避免 shutdown 时按陈旧 PID 误杀（PID 会被系统复用）
    const index = children.indexOf(child)
    if (index >= 0) children.splice(index, 1)
    if (!shuttingDown) console.error(`${prefix} 退出，代码 ${code}`)
  })
  children.push(child)
  return child
}

/** 结束一个子进程及其整棵进程树（两个平台的机制不同）。 */
function killTree(child) {
  if (!child.pid) return
  if (IS_WIN) {
    // Windows 上 shell:true 会多包一层 cmd.exe，child.kill() 只杀得到那层，
    // 真正的服务进程会变成孤儿继续占着端口。用 taskkill 连进程树一起结束。
    spawnSync('taskkill', ['/PID', String(child.pid), '/T', '/F'], { stdio: 'ignore' })
    return
  }
  // POSIX：start() 用 detached:true 建了独立进程组，负 PID 结束整组；
  // 进程组已不存在（子进程先自己退出、或组没建成）时退回只杀该 PID。
  try {
    process.kill(-child.pid, 'SIGKILL')
  } catch {
    try {
      process.kill(child.pid, 'SIGKILL')
    } catch {
      /* 已结束 */
    }
  }
}

function shutdown() {
  if (shuttingDown) return
  shuttingDown = true
  for (const child of children) {
    try {
      killTree(child)
    } catch {
      /* 已结束 */
    }
  }
  children.length = 0
  setTimeout(() => process.exit(0), 500)
}

process.on('SIGINT', shutdown)
process.on('SIGTERM', shutdown)

// ---- 0. 前置检查（全部通过后才启动任何进程）---------------------------------
// ⚠️ 必须先做完所有检查再启动：任何一个检查失败就 process.exit(1) 的话，
// 已经启动的进程会变成孤儿继续占着端口，而此时 shutdown() 还没注册生效。
// 三个可执行文件都按当前平台的 venv 布局解析（Windows 带 .exe，POSIX 不带）。
const fzPython = venvExecutable(FZ_DIR, 'python')
const kvizBin = venvExecutable(KVIZ_DIR, 'kviz')
const kgBin = venvExecutable(KG_DIR, 'knowledge-graph')

const preflight = []
if (!existsSync(fzPython)) preflight.push(`找不到 fz 的 Python：${fzPython}`)
if (!existsSync(kvizBin)) {
  preflight.push(
    `找不到 kviz：${kvizBin}\n请先在 manim-modification-repository 下创建 venv 并执行 pip install -e .`,
  )
}
if (!NO_KG && !existsSync(kgBin)) {
  preflight.push(
    `找不到 kgraph：${kgBin}\n请在 knoledge-relevancy-graph 下创建 venv 并执行 pip install -e .，` +
      '或用 --no-kg 跳过（此时 graph_query 与 frontend_kg_* 都不可用）。',
  )
}
if (await isPortBusy(FZ_PORT)) {
  preflight.push(
    `端口 ${FZ_PORT} 已被占用。若那是你自己启动的 fz，请先停掉它再运行本脚本 ——\n` +
      '否则下面的 MCP 注册会改写那个外部实例的 data/mcp_servers.json。',
  )
}
if (await isPortBusy(KVIZ_PORT)) {
  preflight.push(`端口 ${KVIZ_PORT} 已被占用，请先停掉占用它的 kviz serve。`)
}
if (!NO_KG && (await isPortBusy(KG_PORT))) {
  preflight.push(
    `端口 ${KG_PORT} 已被占用，请先停掉占用它的 knowledge-graph。\n` +
      '两个实例会注册同名的 frontend_kg_* 工具，而 fz 的前端桥按名字注销、不校验持有者，' +
      '任一实例断连都会摘掉另一方的注册。',
  )
}
if (!NO_BOARD && (await isPortBusy(BOARD_PORT))) {
  preflight.push(
    `端口 ${BOARD_PORT} 已被占用。启动后要在这个端口上验证 board 真的可用，` +
      '所以不能像以前那样让 Vite 自动换端口（换了就验证到别的进程去了）——请先停掉占用它的 vite。',
  )
}
if (PROD && !existsSync(path.join(BOARD_DIR, 'dist', 'index.html'))) {
  preflight.push('--prod 需要先构建 board：cd board && npm run build')
}
if (preflight.length > 0) {
  console.error('前置检查未通过，未启动任何服务：')
  for (const line of preflight) console.error(`  - ${line}`)
  process.exit(1)
}

// ---- 1. fz-ctx-manager ------------------------------------------------------
start(
  'fz',
  fzPython,
  ['-m', 'uvicorn', 'fz_ctx_manager.app:app', '--host', '127.0.0.1', '--port', String(FZ_PORT)],
  {
    cwd: FZ_DIR,
    // src 布局：不安装包也能直接跑；config.py 会自动读取同目录的 .env
    env: {
      ...process.env,
      PYTHONPATH: path.join(FZ_DIR, 'src'),
      TIKTOKEN_CACHE_DIR,
    },
  },
)

// ---- 2. kviz serve ----------------------------------------------------------
start(
  'kviz',
  kvizBin,
  ['serve', '--port', String(KVIZ_PORT), '--host', '127.0.0.1', '--root', path.join(KVIZ_HOME, 'sessions')],
  { cwd: workspace, env: withFfmpeg({ ...process.env, KVIZ_HOME }) },
)

// ---- 3. 注册 MCP（等 fz 起来）---------------------------------------------
async function waitForFz() {
  // 最坏 60 × (2s 超时 + 0.5s 间隔) = 150s；正常情况 fz 在 2-5 秒内就绪
  for (let attempt = 0; attempt < 60; attempt += 1) {
    try {
      const response = await fetch(`http://127.0.0.1:${FZ_PORT}/api/health`, {
        signal: AbortSignal.timeout(2000),
      })
      if (response.ok) return true
    } catch {
      /* 还没起来 */
    }
    await new Promise((resolve) => setTimeout(resolve, 500))
  }
  return false
}

const ready = await waitForFz()
if (!ready) {
  // fz 起不来就意味着整条链路不可用：不能照样启动 board 并打印"已启动"，
  // 那会让用户对着一个必然失败的界面排查半天。
  //
  // ⚠️ shutdown() 是异步的（500ms 后才 process.exit），且**不会 return** —— 所以
  // 必须在这里显式退出。否则控制流会继续往下走，board 照样被 spawn 出来，
  // 父进程退出后 board 变成孤儿继续占着 5173，而用户看到的是"启动失败"。
  console.error('fz-ctx-manager 在 150 秒内没有就绪，正在关闭已启动的服务。')
  shutdown()
  process.exit(1)
}

// ---- 3. 知识图谱（必须在 fz 就绪之后：它作为 WS 客户端反向注册工具）----------
if (NO_KG) {
  console.log('\n已跳过 kgraph（--no-kg）：graph_query 与 frontend_kg_* 将不可用。')
} else {
  start('kg', kgBin, [], { cwd: KG_DIR, env: process.env })
  const kg = await waitForKgTools()
  if (!kg.ok) {
    console.error(
      `kgraph 进程已启动，但 20 秒内没有把 frontend_kg_* 工具注册到 fz` +
        `${kg.error ? `（${kg.error}）` : ''}。\n` +
        '常见原因：连不上 /ws/frontend、KG_HARNESS_URL 指错、或 8400 上其实是另一个实例。',
    )
    shutdown()
    process.exit(1)
  }
  console.log(`[kg] 已注册 ${kg.count} 个工具到 fz`)
}

// ---- 4. 注册 MCP -----------------------------------------------------------
if (NO_MCP) {
  console.log('\n已跳过 MCP 注册（--no-mcp）：模型将看不到 kviz 与外部 MCP 工具。')
} else {
  // 注册失败不能让用户停在一个"服务已启动、工具全缺"的界面上：以前这里只 warn，
  // 结果照样打印"已启动"，而模型手里根本没有渲染工具。
  const code = await runMcpRegistration()
  if (code !== 0) {
    console.error('MCP 注册失败：模型将没有这些工具，动画与外部知识库能力不可用。')
    console.error(
      '已停止本次启动的服务。修复后可先单独跑 `node integration/register-mcp.mjs` 确认注册成功，再重新 start-all。',
    )
    shutdown()
    process.exit(1)
  }
}

/**
 * 等 kgraph 把工具注册进 fz。
 *
 * 进程起来 ≠ 工具可用：kgraph 是 fz 的 WS **客户端**，端口/协议/地址任一处不对
 * 都会让注册失败，而进程本身照样活着 —— 只验证进程会让"图能力缺失"变成静默状态。
 */
async function waitForKgTools(timeoutMs = 20_000) {
  const deadline = Date.now() + timeoutMs
  let lastError = ''
  while (Date.now() < deadline) {
    try {
      const response = await fetch(`http://127.0.0.1:${FZ_PORT}/api/health`, {
        signal: AbortSignal.timeout(2000),
      })
      if (response.ok) {
        const health = await response.json()
        const names = health?.frontend?.tools ?? []
        const kgNames = names.filter((name) => String(name).startsWith('frontend_kg_'))
        if (kgNames.length > 0) return { ok: true, count: kgNames.length }
      }
    } catch (error) {
      lastError = error.message
    }
    await new Promise((resolve) => setTimeout(resolve, 500))
  }
  return { ok: false, error: lastError }
}

/**
 * 等 board 的开发服务器真的可访问。
 *
 * `npm run dev` 是长驻进程，spawn 成功不代表 Vite 起来了（依赖缺失、配置报错都会
 * 让它几秒后自己退出）。以前这里 spawn 完立刻打印"已启动"，用户对着一个连不上的
 * 页面排查。
 *
 * 同时试 localhost 与 127.0.0.1：Vite 可能只监听 ::1（Windows 上实测如此），
 * 只查 127.0.0.1 会假失败，反过来也一样。
 */
async function waitForBoard(timeoutMs = 60_000) {
  const deadline = Date.now() + timeoutMs
  while (Date.now() < deadline) {
    for (const host of ['localhost', '127.0.0.1']) {
      try {
        const response = await fetch(`http://${host}:${BOARD_PORT}/`, {
          signal: AbortSignal.timeout(2000),
        })
        if (response.ok) return true
      } catch {
        /* 还没起来 */
      }
    }
    await new Promise((resolve) => setTimeout(resolve, 500))
  }
  return false
}

/** 运行注册脚本并返回退出码（超时按失败处理）。 */
async function runMcpRegistration() {
  const register = spawn(process.execPath, [path.join(here, 'register-mcp.mjs')], {
    stdio: 'inherit',
  })
  return await new Promise((resolve) => {
    // 注册脚本自身有 120s fetch 超时，这里再兜一层，避免 fz 挂住时无限等
    const timer = setTimeout(() => {
      console.error('MCP 注册超过 180 秒未结束，按失败处理')
      try {
        register.kill()
      } catch {
        /* 已结束 */
      }
      resolve(1)
    }, 180_000)
    register.on('exit', (code) => {
      clearTimeout(timer)
      resolve(code ?? 1)
    })
    register.on('error', (error) => {
      clearTimeout(timer)
      console.error(`注册子进程启动失败：${error.message}`)
      resolve(1)
    })
  })
}

// ---- 5. board ---------------------------------------------------------------
if (NO_BOARD) {
  console.log('\n后端已启动（未启动 board）。')
} else {
  // `npm` 在 Windows 上是 `.cmd`（start() 会套 shell），在 POSIX 上是带 shebang
  // 的脚本（start() 直接 spawn）。参数形态两边一致，`--` 之后原样传给 vite。
  start(
    'board',
    'npm',
    ['run', PROD ? 'preview' : 'dev', '--', '--port', String(BOARD_PORT), '--strictPort'],
    {
      cwd: BOARD_DIR,
      env: process.env,
    },
  )
  if (!(await waitForBoard())) {
    console.error('board 在 60 秒内没有就绪，正在关闭已启动的服务。')
    shutdown()
    process.exit(1)
  }
  console.log('\n四个服务已启动（fz / kviz serve / kgraph / board）。')
  console.log(`board: http://localhost:${BOARD_PORT}/  （${PROD ? '生产构建' : '开发模式'}；/api、/ws、/kviz 已由 Vite 代理到后端）`)
}
