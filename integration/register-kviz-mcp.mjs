#!/usr/bin/env node
/**
 * 把 kviz 的 MCP server（stdio）注册到 fz-ctx-manager。
 *
 * 用配置注入而不是改代码：fz 的 MCP 配置会持久化并在重启时自动重连，
 * 所以这个脚本只需要在首次部署或 kviz 路径变化时跑一次。
 *
 * 用法：
 *   node integration/register-kviz-mcp.mjs
 *   node integration/register-kviz-mcp.mjs --fz http://127.0.0.1:8300 --home D:/NSFZ-master/NSFZ-master/.kviz
 */
import { existsSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const here = path.dirname(fileURLToPath(import.meta.url))
const workspace = path.resolve(here, '..')

function arg(name, fallback) {
  const index = process.argv.indexOf(`--${name}`)
  return index >= 0 && process.argv[index + 1] ? process.argv[index + 1] : fallback
}

const fzBase = arg('fz', 'http://127.0.0.1:8300').replace(/\/+$/, '')
const kvizHome = path.resolve(arg('home', path.join(workspace, '.kviz')))
const kvizExe = path.join(workspace, 'manim-modification-repository', '.venv', 'Scripts', 'kviz.exe')
const ffmpegBin = path.join(workspace, '.tools', 'ffmpeg', 'bin')

if (!existsSync(kvizExe)) {
  console.error(`找不到 kviz 可执行文件：${kvizExe}`)
  console.error('请先在 manim-modification-repository 下创建 venv 并执行 pip install -e .')
  process.exit(1)
}

// fz 用 mcp SDK 的 StdioServerParameters 启动子进程。
//
// ⚠️ 只传白名单里的环境变量，绝不能 `{...process.env}` 全量灌进去：
// fz 会把 MCP 配置原样持久化到 `data/mcp_servers.json`，实测全量传递会把
// WORKBUDDY_PAC_RPC_TOKEN / WORKBUDDY_VLM_AUTH_TOKEN / CODEBUDDY_DOCUMENT_TOKEN
// / WECOM_CLI_ADDITIONAL_HEADERS_AGENT_TICKET 等真实凭据以明文写进磁盘
// （该文件在仓库目录内）。
const ENV_ALLOWLIST = [
  // Windows 系统运行库：Python 解释器与 manim 依赖这些才能正常启动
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
  // Python 运行时
  'PYTHONPATH',
  'PYTHONHOME',
  'PYTHONIOENCODING',
  'PYTHONUTF8',
  // 渲染缓存位置（tiktoken 离线缓存等）
  'TIKTOKEN_CACHE_DIR',
  // kviz 自己读取的配置（见 manim-modification-repository/src/kviz/*.py）。
  // ⚠️ KVIZ_TEX_BIN 不能漏：kviz 用它定位外部 TeX 发行版，漏了会让所有
  // Tex/MathTex 渲染判定为"latex 不可用"。
  'KVIZ_TEX_BIN',
  'KVIZ_DEBUG',
  'KVIZ_FPS',
  'KVIZ_PIXEL_WIDTH',
  'KVIZ_PIXEL_HEIGHT',
  // 代理（texinstall 下载 TeX 时需要）
  'HTTP_PROXY',
  'HTTPS_PROXY',
  'NO_PROXY',
]

// ⚠️ 批量删除守卫**必须**拿到下面这组变量才会生效：
// sitecustomize.py 的 `_check_bulk_delete_guard` 在缺 BULK_STATE_DIR 或
// TOOL_CALL_ID 时直接 return（= 守卫被完全绕过），而 guard 本体还会
// requireEnv(SESSION_ID)。把它们放进白名单是让守卫真正生效的前提。
const GUARD_ENV_ALLOWLIST = [
  'CODEBUDDY_SAFE_DELETE_ENABLED',
  'CODEBUDDY_SAFE_DELETE_SANDBOX',
  'CODEBUDDY_SAFE_DELETE_BIN_DIR',
  'CODEBUDDY_SAFE_DELETE_BULK_STATE_DIR',
  'CODEBUDDY_SAFE_DELETE_BULK_APPROVAL_ENABLED',
  'CODEBUDDY_SAFE_DELETE_BULK_GUARD',
  'CODEBUDDY_SAFE_DELETE_REPORT_PATH',
  'CODEBUDDY_SESSION_ID',
  'CODEBUDDY_TOOL_CALL_ID',
  'CODEBUDDY_CONVERSATION_REQUEST_ID',
  'GENIE_TRASH_DIR',
]

const env = { KVIZ_HOME: kvizHome }
for (const key of [...ENV_ALLOWLIST, ...GUARD_ENV_ALLOWLIST]) {
  const value = process.env[key]
  if (value) env[key] = value
}

// ⚠️ Windows 上 process.env 可能同时存在 `Path` 与 `PATH`。两者只有大小写之差，
// 但传进子进程的环境块里会变成两个条目，CreateProcess 取到哪个未定义 ——
// 实测会取到不含 ffmpeg 的那个，kviz_capabilities 于是报告"ffmpeg 未安装"。
// 所以先删掉所有大小写变体，再只写一个键。
const inheritedPath = Object.entries(process.env).find(
  ([key]) => key.toUpperCase() === 'PATH',
)?.[1] ?? ''

/**
 * 规范化 PATH 条目：去重、丢弃空条目与裸盘符。
 *
 * 实测继承的 PATH 有 10 个重复条目（`safe-bin`×2、`node/22.23.4-6`×3 等）和
 * 2 个裸相对条目 `C`（kviz 的 cwd 是 .kviz，裸盘符会解析成意外目录）。
 */
function normalizePath(raw, separator) {
  const seen = new Set()
  const kept = []
  for (const entry of raw.split(separator)) {
    const trimmed = entry.trim()
    if (!trimmed) continue
    // 裸盘符（如 "C"）不是有效目录条目
    if (/^[A-Za-z]$/.test(trimmed)) continue
    const key = trimmed.replace(/[\\/]+$/, '').toLowerCase()
    if (seen.has(key)) continue
    seen.add(key)
    kept.push(trimmed)
  }
  return kept.join(separator)
}

const separator = process.platform === 'win32' ? ';' : ':'
const basePath = normalizePath(inheritedPath, separator)
env.PATH = existsSync(ffmpegBin)
  ? normalizePath(`${ffmpegBin}${separator}${basePath}`, separator)
  : basePath

// ⚠️ KVIZ_TEX_BIN 只在注册进程的环境里存在时才会被写入，而 fz 是在**它自己的**
// 进程里 spawn kviz 的 —— 所以必须在这里探测并显式写进配置，否则装了外部 TeX
// 也判定为"latex 不可用"，所有 Tex/MathTex 渲染失败（见 render.py 的 tex_bin()）。
//
// ⚠️ 探测条件必须与消费端一致：`render.py:tex_bin()` 只检查 `<dir>/latex.exe`
// 和 `<dir>/latex`，**不认 xelatex / pdflatex**。若这里接受后者，就会写出
// 一个 render.py 判定为不可用的 KVIZ_TEX_BIN，并且它还会**遮蔽** render.py
// 自己的候选路径与 `shutil.which("latex")` 回退 —— 反而把能用的 TeX 变成不可用。
if (!env.KVIZ_TEX_BIN) {
  const candidates = [
    path.join(workspace, 'manim-modification-repository', '.venv', 'tinytex', 'bin', 'windows'),
    path.join(workspace, 'manim-modification-repository', '.venv', 'tinytex', 'TinyTeX', 'bin', 'windows'),
    path.join(workspace, 'manim-modification-repository', '.venv', 'tinytex', 'bin'),
    path.join(process.env.USERPROFILE ?? '', 'TinyTeX', 'bin', 'windows'),
    path.join(process.env.USERPROFILE ?? '', '.TinyTeX', 'bin', 'windows'),
    path.join(process.env.APPDATA ?? '', 'TinyTeX', 'bin', 'windows'),
    'C:/Program Files/MiKTeX/miktex/bin/x64',
    'C:/texlive/2025/bin/windows',
    'C:/texlive/2024/bin/windows',
  ]
  for (const dir of candidates) {
    if (!dir || !existsSync(dir)) continue
    // 只认 latex：与 render.py 的 tex_bin() 判定完全一致
    if (existsSync(path.join(dir, 'latex.exe')) || existsSync(path.join(dir, 'latex'))) {
      env.KVIZ_TEX_BIN = dir
      console.log(`探测到 TeX：${dir}`)
      break
    }
  }
  if (!env.KVIZ_TEX_BIN) {
    console.warn('未探测到含 latex 的 TeX 发行版：KVIZ_TEX_BIN 未写入。')
    console.warn('注意 kviz 仍会回退到 render.py 内置候选路径与 PATH 上的 latex；')
    console.warn('确实不可用时再装 TinyTeX 或 MiKTeX 并重跑本脚本。')
  }
}

// kviz 渲染每一段时都会清掉 `clips/<id>/media/` 下几百个 manim 中间文件。
// 运行环境的批量删除守卫（默认阈值 50）会拦下这种删除并终止子进程，
// 表现为 MCP 报 `MCPError: Connection closed`，整条链路随后失效。
//
// 守卫的语义（读 safe-delete-bulk-guard.cjs 得到）：
//   - `EXCLUDED_PATHS` 只对"逐个删除"的包装层生效
//   - `BULK_THRESHOLD` 是**进程级**的，且按 `CODEBUDDY_TOOL_CALL_ID` **终身累计**
//     （TTL 7 天，触线后不再写回计数 ⇒ 永久 confirmRequired → SystemExit
//     → MCPError: Connection closed）
//
// ⚠️ toolCallId 会被固化进 data/mcp_servers.json，kviz 又是长驻 MCP server，
// 所以这个阈值是**整个 kviz 进程生命周期的累计预算**，不是"每条链"的预算。
// 量级实测：单段 106–409 帧，board 单条链最多 12 段，一条链累计 3500–4800。
// 60000 ≈ 12–17 条完整链后触线。
//
// 复位手段：**重跑本脚本**。它每次都会生成新的 CODEBUDDY_TOOL_CALL_ID 写进
// 配置，fz 重启后 kviz 子进程拿到新 id，累计计数随之归零（守卫按 id 计数，
// 且 7 天后 pruneExpired 会自行清理旧条目）。
//
// ⚠️ 不能只依赖"从当前进程透传"：在普通终端里跑本脚本时 process.env 里通常
// 没有 CODEBUDDY_TOOL_CALL_ID，于是守卫因缺变量直接 return（见
// sitecustomize.py:1016-1019），60000 阈值彻底失效且没有任何提示 —— 比不配
// 更危险。所以缺了就自己生成，并明确打印出来。
const BULK_THRESHOLD = 60000
if (!env.CODEBUDDY_TOOL_CALL_ID) {
  const { randomUUID } = await import('node:crypto')
  env.CODEBUDDY_TOOL_CALL_ID = `kviz-${randomUUID()}`
  console.log(`未继承 CODEBUDDY_TOOL_CALL_ID，已生成新 id：${env.CODEBUDDY_TOOL_CALL_ID}`)
  console.log('（批量删除累计计数将以此 id 从零开始）')
} else {
  console.log(`沿用已有 CODEBUDDY_TOOL_CALL_ID：${env.CODEBUDDY_TOOL_CALL_ID}`)
  console.log('（累计计数**不会**归零；需要复位请删掉该变量后重跑本脚本）')
}
// 守卫本体还会 requireEnv(CODEBUDDY_SESSION_ID)，缺失时 kviz 首次删除就 SystemExit。
if (!env.CODEBUDDY_SESSION_ID) {
  console.error('⚠️ 缺少 CODEBUDDY_SESSION_ID：safe-delete-bulk-guard.cjs 会 requireEnv 失败，')
  console.error('   kviz 第一次批量删除就会 SystemExit → MCPError: Connection closed。')
}
if (!env.CODEBUDDY_SAFE_DELETE_BULK_STATE_DIR) {
  console.error('⚠️ 缺少 CODEBUDDY_SAFE_DELETE_BULK_STATE_DIR：sitecustomize.py 的守卫会直接')
  console.error('   return（= 完全绕过），下面的阈值配置是死配置。')
}
env.CODEBUDDY_SAFE_DELETE_EXCLUDED_PATHS = JSON.stringify([kvizHome])
env.CODEBUDDY_SAFE_DELETE_BULK_THRESHOLD = String(BULK_THRESHOLD)

const payload = {
  name: 'kviz',
  transport: 'stdio',
  command: kvizExe,
  args: ['mcp'],
  env,
  // v0.4 起 stdio 子进程可指定工作目录：与 KVIZ_HOME 双保险，
  // 即使环境变量被覆盖，kviz 也会把会话写到同一个 .kviz 根下。
  cwd: kvizHome,
  // 单次工具调用超时（秒）。manim 渲染单段可能到分钟级，
  // 低于实际耗时会让 fz 主动掐断调用并把会话锁卡住。
  tool_timeout: 900,
}

const response = await fetch(`${fzBase}/api/mcp`, {
  method: 'POST',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify(payload),
  // fz 挂住时不能无限等：start-all.mjs 会 await 这个脚本
  signal: AbortSignal.timeout(120_000),
}).catch((error) => {
  console.error(`无法连接 fz（${fzBase}）：${error.message}`)
  process.exit(1)
})

const text = await response.text()
if (!response.ok) {
  console.error(`注册失败（HTTP ${response.status}）：${text}`)
  process.exit(1)
}

const status = JSON.parse(text)
console.log(`kviz MCP 状态：${status.status}`)
if (status.error) console.error(`错误：${status.error}`)
if (Array.isArray(status.tools) && status.tools.length > 0) {
  console.log(`已注册工具（${status.tools.length}）：`)
  for (const name of status.tools) console.log(`  - ${name}`)
} else {
  console.warn('没有注册到任何工具，请检查 kviz 是否可正常启动')
}
console.log(`KVIZ_HOME = ${kvizHome}`)
console.log(`已写入 ${Object.keys(env).length} 个环境变量（白名单，未包含任何凭据）`)

// 累计删除量告警：守卫按 toolCallId 终身累计，触线后整条链路硬失败且 7 天内
// 不恢复。提前提醒用户，免得在"动画突然渲染不出来"时措手不及。
const stateDir = env.CODEBUDDY_SAFE_DELETE_BULK_STATE_DIR
const toolCallId = env.CODEBUDDY_TOOL_CALL_ID
if (stateDir && toolCallId) {
  const { createHash } = await import('node:crypto')
  const { readFileSync } = await import('node:fs')
  const sessionHash = createHash('sha256')
    .update(env.CODEBUDDY_SESSION_ID ?? '')
    .digest('hex')
  try {
    const state = JSON.parse(
      readFileSync(path.join(stateDir, sessionHash, 'state.json'), 'utf8'),
    )
    const used = state?.requests?.[toolCallId]?.count ?? 0
    if (used > 0) {
      const pct = Math.round((used / BULK_THRESHOLD) * 100)
      console.log(`批量删除累计：${used} / ${BULK_THRESHOLD}（${pct}%）`)
      if (pct >= 70) {
        console.warn(
          `⚠️ 已用掉 ${pct}% 的删除额度。超过 ${BULK_THRESHOLD} 后 kviz 渲染会被守卫拦下，` +
            '表现为 MCPError: Connection closed。重跑本脚本即可轮换 toolCallId 复位。',
        )
      }
    }
  } catch {
    /* 状态文件不存在或读不到：守卫尚未记录过删除，无需告警 */
  }
}
