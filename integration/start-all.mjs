#!/usr/bin/env node
/**
 * 一键启动三个服务：fz-ctx-manager、kviz serve、board 开发服务器，
 * 并按 `mcp.servers.json` 注册 MCP server。
 *
 * 用法：
 *   node integration/start-all.mjs            # 启动全部
 *   node integration/start-all.mjs --no-board # 只起后端
 *   node integration/start-all.mjs --no-mcp   # 跳过 MCP 注册（后端调试用）
 *
 * Ctrl+C 会一并结束所有子进程。
 */
import { spawn, spawnSync } from 'node:child_process'
import { existsSync, readFileSync } from 'node:fs'
import net from 'node:net'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const here = path.dirname(fileURLToPath(import.meta.url))
const workspace = path.resolve(here, '..')

const FZ_DIR = path.join(workspace, 'fz-ctx-manager-repository')
const KVIZ_DIR = path.join(workspace, 'manim-modification-repository')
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
const KVIZ_HOME = kvizHomeFromList({ required: !NO_MCP })
const FFMPEG_BIN = path.join(workspace, '.tools', 'ffmpeg', 'bin')
/**
 * fz 用 tiktoken 估算 token，首次调用会联网下载 o200k_base 编码表（约 3.6MB）。
 * 国内网络下这个地址极慢甚至连不上，会让"导入书籍"整个卡住。
 * 预置缓存目录后完全离线可用。
 */
const TIKTOKEN_CACHE_DIR = path.join(workspace, '.tools', 'tiktoken-cache')

const FZ_PORT = 8300
const KVIZ_PORT = 8765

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
  const separator = process.platform === 'win32' ? ';' : ':'
  // ⚠️ Windows 上 process.env 可能同时有 `Path` 与 `PATH`，两者只有大小写之差。
  // 直接写 `PATH` 会让环境块里出现两个条目，子进程取到哪个未定义 ——
  // 实测会取到不含 ffmpeg 的那个。所以先删掉所有大小写变体再只写一个。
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
    shell: process.platform === 'win32',
    ...options,
  })
  const prefix = `[${label}]`
  child.stdout.on('data', (chunk) => process.stdout.write(`${prefix} ${chunk}`))
  child.stderr.on('data', (chunk) => process.stderr.write(`${prefix} ${chunk}`))
  child.on('exit', (code) => {
    // 已退出的进程移出列表，避免 shutdown 时按陈旧 PID 误杀（PID 会被系统复用）
    const index = children.indexOf(child)
    if (index >= 0) children.splice(index, 1)
    if (!shuttingDown) console.error(`${prefix} 退出，代码 ${code}`)
  })
  children.push(child)
  return child
}

function shutdown() {
  if (shuttingDown) return
  shuttingDown = true
  for (const child of children) {
    try {
      if (process.platform === 'win32' && child.pid) {
        // Windows 上 shell:true 会多包一层 cmd.exe，child.kill() 只杀得到那层，
        // 真正的服务进程会变成孤儿继续占着端口。用 taskkill 连进程树一起结束。
        spawnSync('taskkill', ['/PID', String(child.pid), '/T', '/F'], { stdio: 'ignore' })
      } else {
        child.kill()
      }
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
const fzPython = path.join(FZ_DIR, '.venv', 'Scripts', 'python.exe')
const kvizExe = path.join(KVIZ_DIR, '.venv', 'Scripts', 'kviz.exe')

const preflight = []
if (!existsSync(fzPython)) preflight.push(`找不到 fz 的 Python：${fzPython}`)
if (!existsSync(kvizExe)) {
  preflight.push(
    `找不到 kviz：${kvizExe}\n请先在 manim-modification-repository 下创建 venv 并执行 pip install -e .`,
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
  kvizExe,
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
  // fz 起不来就意味着整条链路不可用：不能照样启动 board 并打印"三个服务已启动"，
  // 那会让用户对着一个必然失败的界面排查半天。
  //
  // ⚠️ shutdown() 是异步的（500ms 后才 process.exit），且**不会 return** —— 所以
  // 必须在这里显式退出。否则控制流会继续往下走，board 照样被 spawn 出来，
  // 父进程退出后 board 变成孤儿继续占着 5173，而用户看到的是"启动失败"。
  console.error('fz-ctx-manager 在 30 秒内没有就绪，正在关闭已启动的服务。')
  shutdown()
  process.exit(1)
} else if (NO_MCP) {
  console.log('\n已跳过 MCP 注册（--no-mcp）：模型将看不到 kviz 与外部 MCP 工具。')
} else {
  // 注册失败不能让用户停在一个"服务已启动、工具全缺"的界面上：以前这里只 warn，
  // 结果照样打印"三个服务已启动"，而模型手里根本没有渲染工具。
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

// ---- 4. board ---------------------------------------------------------------
if (!process.argv.includes('--no-board')) {
  start('board', 'npm', ['run', 'dev'], { cwd: BOARD_DIR, env: process.env })
  console.log('\n三个服务已启动。board 的 /api、/ws、/kviz 已由 Vite 代理到后端。')
  console.log('若 5173 被占用，Vite 会自动换端口 —— 以它打印的实际地址为准。')
} else {
  console.log('\n后端已启动（未启动 board）。')
}
