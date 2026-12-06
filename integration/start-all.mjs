#!/usr/bin/env node
/**
 * 一键启动三个服务：fz-ctx-manager、kviz serve、board 开发服务器。
 *
 * 用法：
 *   node integration/start-all.mjs            # 启动全部
 *   node integration/start-all.mjs --no-board # 只起后端
 *
 * Ctrl+C 会一并结束所有子进程。
 */
import { spawn } from 'node:child_process'
import { existsSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const here = path.dirname(fileURLToPath(import.meta.url))
const workspace = path.resolve(here, '..')

const FZ_DIR = path.join(workspace, 'fz-ctx-manager-repository')
const KVIZ_DIR = path.join(workspace, 'manim-modification-repository')
const BOARD_DIR = path.join(workspace, 'board')
const KVIZ_HOME = path.join(workspace, '.kviz')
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

function withFfmpeg(env) {
  if (!existsSync(FFMPEG_BIN)) return env
  const separator = process.platform === 'win32' ? ';' : ':'
  return { ...env, PATH: `${FFMPEG_BIN}${separator}${env.PATH ?? ''}` }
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
      child.kill()
    } catch {
      /* 已结束 */
    }
  }
  setTimeout(() => process.exit(0), 500)
}

process.on('SIGINT', shutdown)
process.on('SIGTERM', shutdown)

// ---- 1. fz-ctx-manager ------------------------------------------------------
const fzPython = path.join(FZ_DIR, '.venv', 'Scripts', 'python.exe')
if (!existsSync(fzPython)) {
  console.error(`找不到 fz 的 Python：${fzPython}`)
  process.exit(1)
}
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
const kvizExe = path.join(KVIZ_DIR, '.venv', 'Scripts', 'kviz.exe')
if (!existsSync(kvizExe)) {
  console.error(`找不到 kviz：${kvizExe}`)
  process.exit(1)
}
start(
  'kviz',
  kvizExe,
  ['serve', '--port', String(KVIZ_PORT), '--host', '127.0.0.1', '--root', path.join(KVIZ_HOME, 'sessions')],
  { cwd: workspace, env: withFfmpeg({ ...process.env, KVIZ_HOME }) },
)

// ---- 3. 注册 kviz MCP（等 fz 起来）-----------------------------------------
async function waitForFz() {
  for (let attempt = 0; attempt < 60; attempt += 1) {
    try {
      const response = await fetch(`http://127.0.0.1:${FZ_PORT}/api/health`)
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
  console.error('fz-ctx-manager 在 30 秒内没有就绪，跳过 MCP 注册')
} else {
  const register = spawn(
    process.execPath,
    [path.join(here, 'register-kviz-mcp.mjs'), '--home', KVIZ_HOME],
    { stdio: 'inherit' },
  )
  await new Promise((resolve) => register.on('exit', resolve))
}

// ---- 4. board ---------------------------------------------------------------
if (!process.argv.includes('--no-board')) {
  start('board', 'npm', ['run', 'dev'], { cwd: BOARD_DIR, env: process.env })
  console.log('\n三个服务已启动。board 的 /api、/ws、/kviz 已由 Vite 代理到后端。')
} else {
  console.log('\n后端已启动（未启动 board）。')
}
