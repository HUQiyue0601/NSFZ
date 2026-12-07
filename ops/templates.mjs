/**
 * 每个新设备的"出生配置"。
 *
 * 两件事必须预先写进该设备的数据目录，否则新实例会踩已经踩过的坑：
 * 1. models.json —— fz 播种时用 ModelConfig 默认值（max_output_tokens=4096），
 *    思考过程会把它吃光。直接复制仓库里那份调好的配置（1M 上下文）。
 * 2. mcp_servers.json —— 预先指向该设备的 KVIZ_HOME。这样 fz 启动时自动连上
 *    kviz MCP，不需要再等一轮 POST /api/mcp，也没有"先来请求、工具还没注册"的竞态。
 *    注意 SDK 的 stdio env 是**全量替换**而非继承，所以白名单必须完整。
 */
import { copyFileSync, existsSync, mkdirSync, writeFileSync } from 'node:fs'
import path from 'node:path'

import { config, devicePaths, IS_WIN, paths } from './paths.mjs'

/** Windows 系统运行库：缺 SystemRoot 会让 Python 解释器行为异常。 */
const ENV_WIN = [
  'SystemRoot',
  'windir',
  'COMSPEC',
  'PATHEXT',
  'TEMP',
  'TMP',
  'TMPDIR',
  'USERPROFILE',
  'APPDATA',
  'LOCALAPPDATA',
  'ProgramData',
  'ProgramFiles',
  'ProgramFiles(x86)',
  'NUMBER_OF_PROCESSORS',
  'PROCESSOR_ARCHITECTURE',
  'OS',
  'HOMEDRIVE',
  'HOMEPATH',
]

/**
 * POSIX 上 manim / Pango 依赖 HOME（字体与 ~/.cache/manim）、LANG（CJK 渲染）、
 * TMPDIR（临时目录）与 LD_LIBRARY_PATH（某些发行版的 cairo/pango 装在非标准路径）。
 */
const ENV_POSIX = [
  'HOME',
  'LANG',
  'LANGUAGE',
  'LC_ALL',
  'LC_CTYPE',
  'TZ',
  'TMPDIR',
  'XDG_CACHE_HOME',
  'XDG_CONFIG_HOME',
  'XDG_DATA_HOME',
  'LD_LIBRARY_PATH',
  'FONTCONFIG_FILE',
  'FONTCONFIG_PATH',
]

/** 两个平台都要透传的（Python 运行时、kviz 配置、代理）。 */
const ENV_COMMON = [
  'PYTHONPATH',
  'PYTHONHOME',
  'PYTHONIOENCODING',
  'PYTHONUTF8',
  'TIKTOKEN_CACHE_DIR',
  'KVIZ_TEX_BIN',
  'KVIZ_DEBUG',
  'KVIZ_FPS',
  'KVIZ_PIXEL_WIDTH',
  'KVIZ_PIXEL_HEIGHT',
  'HTTP_PROXY',
  'HTTPS_PROXY',
  'ALL_PROXY',
  'NO_PROXY',
]

/** PATH 规范化：去空、丢裸盘符、去重（与 register-mcp.mjs 同口径）。 */
function normalizePath(raw, separator) {
  const seen = new Set()
  const kept = []
  for (const entry of raw.split(separator)) {
    const trimmed = entry.trim()
    if (!trimmed) continue
    if (/^[A-Za-z]$/.test(trimmed)) continue
    const key = trimmed.replace(/[\\/]+$/, '').toLowerCase()
    if (seen.has(key)) continue
    seen.add(key)
    kept.push(trimmed)
  }
  return kept.join(separator)
}

function kvizEnv(kvizHome) {
  const env = { KVIZ_HOME: kvizHome.split(path.sep).join('/') }
  for (const key of [...(IS_WIN ? ENV_WIN : ENV_POSIX), ...ENV_COMMON]) {
    const value = process.env[key]
    if (value) env[key] = value
  }
  // Windows 上可能同时有 Path 与 PATH；统一只写一个。POSIX 只有一个 PATH。
  const inherited = Object.entries(process.env).find(([k]) => k.toUpperCase() === 'PATH')?.[1] ?? ''
  env.PATH = normalizePath(inherited, path.delimiter)
  return env
}

function kvizMcpConfig(kvizHome) {
  return {
    name: 'kviz',
    transport: 'stdio',
    url: '',
    command: paths.kvizExe.split(path.sep).join('/'),
    args: ['mcp'],
    env: kvizEnv(kvizHome),
    headers: null,
    cwd: kvizHome.split(path.sep).join('/'),
    tool_timeout: config.limits.kvizToolTimeoutSec,
  }
}

/**
 * 准备某个设备的目录与配置文件。
 * 幂等：已存在的不覆盖（避免每次请求都重写模型表、也保留用户可能手改的配置）。
 */
export function prepareDevice(deviceId) {
  const dirs = devicePaths(deviceId)
  mkdirSync(dirs.data, { recursive: true })
  mkdirSync(dirs.kvizSessions, { recursive: true })
  mkdirSync(dirs.kgData, { recursive: true })

  const modelsFile = path.join(dirs.data, 'models.json')
  if (!existsSync(modelsFile)) {
    copyFileSync(paths.modelsTemplate, modelsFile)
  }

  const mcpFile = path.join(dirs.data, 'mcp_servers.json')
  if (!existsSync(mcpFile)) {
    const cfg = kvizMcpConfig(dirs.kvizHome)
    writeFileSync(mcpFile, JSON.stringify([cfg], null, 1), 'utf8')
  }

  return dirs
}
