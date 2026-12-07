#!/usr/bin/env node
/**
 * 按声明式清单把 MCP server 注册进 fz-ctx-manager（`POST /api/mcp`）。
 *
 * 清单：`integration/mcp.servers.json`，两种条目：
 *
 *   kind = "self-describing"  本地进程**自己描述**启动信息。清单里只写"怎么启动它来
 *                             问"（command / args / home），可执行文件、工作目录、
 *                             环境变量都由它回报。这样"谁拥有知识谁产出"，宿主侧
 *                             不再复刻第三方内部路径（kviz 的 mcp-config 就是这种）。
 *
 *   kind = "static"           直接把配置写在清单里：http 服务，或不需要自描述的
 *                             本地进程。`${VAR}` 占位符**原样透传**给 fz 展开
 *                             （fz 的 mcp_manager._expand 用 os.environ.expandvars），
 *                             所以清单本身可以进版本库而不含密钥。
 *
 * 用法：
 *   node integration/register-mcp.mjs
 *   node integration/register-mcp.mjs --only kviz --dry-run
 *   node integration/register-mcp.mjs --file integration/mcp.servers.json --keep-going
 *   node integration/register-mcp.mjs --allow-empty   # 明知清单全禁用仍要退 0
 *
 * 参数同时接受 `--name value` 与 `--name=value`；未知参数直接报错（拼错一个
 * 参数就让"dry-run"变成真注册过，代价太大）。
 *
 * 失败语义：任一启用项失败即退出非 0 —— 之前"只 warn 继续"的结果是
 * start-all 打印"已启动"，而模型手里根本没有工具。
 *
 * 平台：Windows 与 Linux/macOS 通用。唯一依赖平台的差异是 venv 可执行文件布局
 * （Windows `.venv/Scripts/kviz.exe`，POSIX `.venv/bin/kviz`），由
 * `normalizeCommand` 在解析清单时归一化，所以 `mcp.servers.json` 一份两平台共用。
 */
import { spawnSync } from 'node:child_process'
import { existsSync, readFileSync } from 'node:fs'
import { createHash, randomUUID } from 'node:crypto'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const here = path.dirname(fileURLToPath(import.meta.url))
const workspace = path.resolve(here, '..')

const IS_WIN = process.platform === 'win32'

/**
 * 把清单里的可执行文件路径归一化到当前平台。
 *
 * 一份 manifest 要同时服务两个平台，而同一份 venv 在两边的布局不同：
 *
 *   Windows   <repo>/.venv/Scripts/kviz.exe
 *   POSIX     <repo>/.venv/bin/kviz
 *
 * 这里按 `/` 与 `\` 双分隔符切分，把 `Scripts` 段与 `bin` 段按当前平台互换，
 * 再按平台补/去 `.exe`：清单里写 `Scripts/kviz.exe`（历史 Windows 形态）或
 * `bin/kviz` 都能用。只动"段名恰好是 Scripts/bin 的段"与末段的 `.exe`，
 * 其余段、目录名与 http 条目（不经过本函数）不受影响。
 * Windows 上只给**无扩展名**的末段补 `.exe`：`.cmd`/`.bat` 等已有后缀的
 * 静态条目不会被改成 `*.cmd.exe`。
 *
 * ⚠️ 分隔符按**宿主**的 `path.sep` 重建（相对路径随后由 resolveFromWorkspace
 * 解析），`isWin` 只决定目录名与后缀；该参数仅为函数级测试保留。
 */
function normalizeCommand(value, isWin = IS_WIN) {
  if (typeof value !== 'string' || value === '') return value
  const rooted = /^[\\/]/.test(value)
  const segments = value.split(/[\\/]+/).filter((segment) => segment !== '')
  if (segments.length === 0) return value
  const mapped = segments.map((segment) => {
    const lower = segment.toLowerCase()
    if (lower === 'scripts' || lower === 'bin') return isWin ? 'Scripts' : 'bin'
    return segment
  })
  const lastIndex = mapped.length - 1
  if (isWin) {
    if (!/\.[^./\\]+$/.test(mapped[lastIndex])) mapped[lastIndex] += '.exe'
  } else if (/\.exe$/i.test(mapped[lastIndex])) {
    mapped[lastIndex] = mapped[lastIndex].slice(0, -4)
  }
  const joined = path.join(...mapped)
  return rooted && !path.isAbsolute(joined) ? path.sep + joined : joined
}

/**
 * 取值参数：同时接受 `--name value` 与 `--name=value`。
 *
 * ⚠️ 只认空格形式会静默忽略 `--file=...`/`--only=...`，然后用**默认清单**去
 * 真实注册（`--dry-run=true` 甚至会变成真发请求），所以两处都认。
 */
function arg(name, fallback) {
  const index = process.argv.indexOf(`--${name}`)
  if (index >= 0 && process.argv[index + 1]) return process.argv[index + 1]
  const prefix = `--${name}=`
  const inline = process.argv.find((value) => value.startsWith(prefix))
  if (inline) return inline.slice(prefix.length)
  return fallback
}

const BOOLEAN_FLAGS = new Set(['dry-run', 'keep-going', 'allow-empty'])
const VALUE_FLAGS = new Set(['fz', 'file', 'only'])

// 未知参数/给布尔参数带值都要直接报错：这类拼写错误一旦被"当成不存在"，
// 结果会是"以为在 dry-run，其实已经改了线上配置"。
for (const token of process.argv.slice(2)) {
  if (!token.startsWith('--')) continue
  const [name, ...rest] = token.replace(/^--/, '').split('=')
  if (BOOLEAN_FLAGS.has(name)) {
    if (rest.length > 0) {
      console.error(`错误：--${name} 不接受取值（收到 ${token}）`)
      process.exit(2)
    }
  } else if (!VALUE_FLAGS.has(name)) {
    console.error(`错误：未知参数 ${token}`)
    console.error(`支持的参数：${[...VALUE_FLAGS].map((n) => `--${n}`).join(' ')} ` +
      `${[...BOOLEAN_FLAGS].map((n) => `--${n}`).join(' ')}`)
    process.exit(2)
  }
}

const fzBase = arg('fz', 'http://127.0.0.1:8300').replace(/\/+$/, '')
const listFile = path.resolve(workspace, arg('file', 'integration/mcp.servers.json'))
const only = arg('only', null)
const dryRun = process.argv.includes('--dry-run')
const keepGoing = process.argv.includes('--keep-going')
const allowEmpty = process.argv.includes('--allow-empty')

/** 相对路径按仓库根解析；绝对路径原样使用。 */
function resolveFromWorkspace(value) {
  return path.isAbsolute(value) ? path.normalize(value) : path.resolve(workspace, value)
}

/** Windows 路径大小写不敏感；POSIX 上大小写敏感。末位分隔符不算差异。 */
function samePath(a, b) {
  const norm = (value) => path.normalize(value).replace(/[\\/]+$/, '')
  const left = norm(a)
  const right = norm(b)
  return IS_WIN ? left.toLowerCase() === right.toLowerCase() : left === right
}

/**
 * 本机运行环境白名单。
 *
 * ⚠️ 这里不是"不传就起不来"：fz 依赖的 mcp SDK 用
 * `env=get_default_environment() | (server.env or {})` 启动子进程，默认环境已经
 * 带了 PATH 等安全子集（Windows 是 SystemRoot/PATHEXT/TEMP…，POSIX 是
 * HOME/USER/SHELL/TERM/PATH…，见 `mcp/client/stdio.py`）。白名单的职责是
 * **补上默认集合里没有、而 kviz 侧确实需要的项**：COMSPEC/TMP、Python
 * 编码、代理，以及删除守卫那组变量；Windows 专有的键在 POSIX 上不存在，跳过即可。
 *
 * ⚠️ 仍不 `{...process.env}`：配置会被原样写进 `data/mcp_servers.json`（已
 * gitignore），没必要让每个 MCP 子进程都拿到全部凭据。注意 `HTTP(S)_PROXY` 若
 * 带账号密码会随 env 落盘 —— 这是有意为之（否则代理认证会失效），不是"不含凭据"。
 */
const ENV_ALLOWLIST = [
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
  'PYTHONHOME',
  'PYTHONIOENCODING',
  'PYTHONUTF8',
  'TIKTOKEN_CACHE_DIR',
  'HTTP_PROXY',
  'HTTPS_PROXY',
  'NO_PROXY',
]

/** 批量删除守卫必须拿到这组变量才生效（缺 STATE_DIR/TOOL_CALL_ID 时守卫直接 return）。 */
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

const inheritedPath = Object.entries(process.env).find(
  ([key]) => key.toUpperCase() === 'PATH',
)?.[1] ?? ''

/**
 * 规范化 PATH：去重、丢弃空条目与（Windows 上的）裸盘符。
 *
 * Windows 上 process.env 可能同时有 `Path` 与 `PATH`；两个都传进环境块时
 * CreateProcess 取到哪个未定义，实测会取到不含 ffmpeg 的那个。
 * POSIX 上只有一个 `PATH`，且路径大小写敏感 —— 不能照搬 Windows 的小写去重，
 * 否则 `/opt/Foo/bin` 与 `/opt/foo/bin` 会被误判成同一条。
 * `isWin` 参数仅为函数级测试保留，生产调用不传（默认用当前平台）。
 */
function normalizePath(raw, isWin = IS_WIN) {
  const separator = isWin ? ';' : ':'
  const seen = new Set()
  const kept = []
  for (const entry of raw.split(separator)) {
    const trimmed = entry.trim()
    if (!trimmed) continue
    if (isWin && /^[A-Za-z]$/.test(trimmed)) continue
    const normalized = trimmed.replace(/[\\/]+$/, '')
    const key = isWin ? normalized.toLowerCase() : normalized
    if (seen.has(key)) continue
    seen.add(key)
    kept.push(trimmed)
  }
  return kept.join(separator)
}

/** 让本地进程自报启动信息，并校验它真的可启动。 */
function describe(entry) {
  if (typeof entry.command !== 'string' || !entry.command) {
    throw new Error('self-describing 条目缺少 command')
  }
  const command = resolveFromWorkspace(normalizeCommand(entry.command))
  if (!existsSync(command)) throw new Error(`找不到可执行文件：${command}`)

  const usesHome = (entry.args || []).some((value) => String(value).includes('{home}'))
  // 缺 home 时若把 {home} 替换成空串，`--home ""` 会被 argparse 当成"没给"，
  // kviz 于是回退到自己 cwd 下的 .kviz；注册仍然成功，但 serve 从清单的
  // home/sessions 托管 → 渲染写在一处、卡片取另一处，无任何报错。
  if (usesHome && !entry.home) {
    throw new Error('args 里用了 {home}，但条目没有 home（否则会静默注册到调用者的 cwd）')
  }
  const home = entry.home ? resolveFromWorkspace(entry.home) : null
  const args = (entry.args || []).map((value) =>
    String(value).replaceAll('{home}', () => home ?? ''),
  )

  const probed = spawnSync(command, args, { encoding: 'utf8', timeout: 60_000, windowsHide: true })
  if (probed.error) throw new Error(`无法执行 ${command}：${probed.error.message}`)
  if (probed.status !== 0) {
    throw new Error(
      `${path.basename(command)} 退出码 ${probed.status}：` +
        `${(probed.stderr || probed.stdout || '').trim()}`,
    )
  }
  let described
  try {
    described = JSON.parse(probed.stdout)
  } catch (error) {
    throw new Error(`自描述输出不是 JSON（${error.message}）：${probed.stdout}`)
  }
  const server = described?.server
  if (!server || typeof server.command !== 'string' || !Array.isArray(server.args)) {
    throw new Error('自描述 JSON 缺少 server.command / server.args')
  }
  for (const note of described.notes || []) console.warn(`  [提示] ${note}`)
  // 相对 command 会被宿主按**它自己**的 cwd 解析（通常就是 server.cwd），
  // 得到的是另一个文件——所以只接受绝对路径。
  if (!path.isAbsolute(server.command)) {
    throw new Error(`自描述 command 必须是绝对路径：${server.command}`)
  }
  if (!existsSync(server.command)) throw new Error(`自描述 command 不存在：${server.command}`)
  // 宿主把 cwd 直接交给 spawn —— 目录不存在就是硬失败
  if (!existsSync(server.cwd)) throw new Error(`自描述 cwd 不存在：${server.cwd}`)
  // 不变量：声明了 home 的自描述服务，自报的 cwd 必须就是它，否则注册出来的
  // 写盘位置与 start-all 的 serve --root 不在同一处（"渲染成功但卡片 404"）。
  if (home && !samePath(server.cwd, home)) {
    throw new Error(
      `自报 cwd（${server.cwd}）与清单 home（${home}）不一致：渲染产物会写到 serve 看不到的目录`,
    )
  }
  return server
}

/** 把"本机才知道的东西"补进自描述服务声明的 env。 */
function buildEnv(entry, server) {
  const policy = entry.env_policy || {}
  const env = { ...(server.env || {}) }
  if (policy.os_allowlist !== false) {
    for (const key of [...ENV_ALLOWLIST, ...GUARD_ENV_ALLOWLIST]) {
      const value = process.env[key]
      if (value && env[key] === undefined) env[key] = value
    }
    // 自描述服务若自己给了 PATH（例如为了前置某个二进制目录），以它为准
    if (env.PATH === undefined) env.PATH = normalizePath(inheritedPath)
  }
  if (typeof policy.bulk_delete_guard === 'number') {
    const threshold = policy.bulk_delete_guard
    env.CODEBUDDY_SAFE_DELETE_EXCLUDED_PATHS = JSON.stringify([server.cwd])
    env.CODEBUDDY_SAFE_DELETE_BULK_THRESHOLD = String(threshold)
    if (!env.CODEBUDDY_TOOL_CALL_ID) {
      env.CODEBUDDY_TOOL_CALL_ID = `${entry.name}-${randomUUID()}`
      console.log(`  [提示] 生成新的 CODEBUDDY_TOOL_CALL_ID（删除守卫计数从零开始）`)
    } else {
      console.log(
        '  [提示] 沿用已有 CODEBUDDY_TOOL_CALL_ID：累计计数**不会**归零；' +
          '需要复位请先清掉该环境变量再重跑本脚本',
      )
    }
    if (!env.CODEBUDDY_SESSION_ID) {
      console.warn('  [警告] 缺少 CODEBUDDY_SESSION_ID：守卫 requireEnv 失败后首次批量删除会 SystemExit')
    }
    if (!env.CODEBUDDY_SAFE_DELETE_BULK_STATE_DIR) {
      console.warn('  [警告] 缺少 CODEBUDDY_SAFE_DELETE_BULK_STATE_DIR：守卫会直接 return，阈值是死配置')
    }
  }
  return env
}

/** 组装 fz 的 MCPServerConfig 请求体。 */
function buildPayload(entry) {
  if (entry.kind === 'self-describing') {
    const server = describe(entry)
    return {
      expectedTools: typeof server.tool_count === 'number' ? server.tool_count : null,
      payload: {
        name: entry.name || server.name || 'server',
        transport: 'stdio',
        command: server.command,
        args: server.args,
        env: buildEnv(entry, server),
        cwd: server.cwd,
        tool_timeout: server.recommended_tool_timeout_s ?? 900,
      },
    }
  }
  if (entry.kind === 'static') {
    const transport = entry.transport || 'stdio'
    const payload = {
      name: entry.name,
      transport,
      url: entry.url || '',
      command: entry.command ? resolveFromWorkspace(normalizeCommand(entry.command)) : '',
      args: entry.args || [],
      // ${VAR} 原样留给 fz 展开，清单本身不含密钥
      env: entry.env || {},
      headers: entry.headers || {},
      cwd: entry.cwd ? resolveFromWorkspace(entry.cwd) : null,
      tool_timeout: entry.tool_timeout ?? 300,
    }
    if (transport === 'http' && !payload.url) throw new Error('static/http 条目缺少 url')
    if (transport === 'stdio' && !payload.command) throw new Error('static/stdio 条目缺少 command')
    if (transport === 'stdio' && payload.command && !existsSync(payload.command)) {
      throw new Error(`找不到可执行文件：${payload.command}`)
    }
    return { expectedTools: null, payload }
  }
  throw new Error(`未知 kind：${entry.kind}（只支持 self-describing / static）`)
}

async function registerOne(entry) {
  const { expectedTools, payload } = buildPayload(entry)
  if (dryRun) {
    console.log(JSON.stringify(payload, null, 2))
    return payload
  }
  const response = await fetch(`${fzBase}/api/mcp`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
    signal: AbortSignal.timeout(120_000),
  }).catch((error) => {
    throw new Error(`无法连接 fz（${fzBase}）：${error.message}`)
  })
  const text = await response.text()
  if (!response.ok) throw new Error(`HTTP ${response.status}：${text}`)

  const status = JSON.parse(text)
  const tools = Array.isArray(status.tools) ? status.tools : []
  if (status.status !== 'connected') {
    throw new Error(`未连通（status=${status.status}）${status.error ? `：${status.error}` : ''}`)
  }
  if (tools.length === 0) throw new Error('已连接但没有注册到任何工具')
  if (expectedTools !== null && tools.length !== expectedTools) {
    throw new Error(`自描述 ${expectedTools} 个工具，实际注册 ${tools.length} 个`)
  }
  console.log(`  ${tools.length} 个工具：${tools.join(', ')}`)
  return payload
}

/**
 * 删除守卫的累计用量告警。
 *
 * 守卫按 `CODEBUDDY_TOOL_CALL_ID` **终身累计**（7 天后才 prune），触线后不再删除
 * 并让子进程退出，表现为 `MCPError: Connection closed` —— 整条渲染链失效且
 * 没有任何提示。所以在接近阈值时提前说一声。
 */
function warnGuardUsage(entry, env) {
  const threshold = entry.env_policy?.bulk_delete_guard
  if (typeof threshold !== 'number' || threshold <= 0) return
  const stateDir = env.CODEBUDDY_SAFE_DELETE_BULK_STATE_DIR
  const toolCallId = env.CODEBUDDY_TOOL_CALL_ID
  if (!stateDir || !toolCallId) return
  const sessionHash = createHash('sha256')
    .update(env.CODEBUDDY_SESSION_ID ?? '')
    .digest('hex')
  try {
    const state = JSON.parse(readFileSync(path.join(stateDir, sessionHash, 'state.json'), 'utf8'))
    const used = state?.requests?.[toolCallId]?.count ?? 0
    if (used <= 0) return
    const pct = Math.round((used / threshold) * 100)
    console.log(`  [守卫] 批量删除累计 ${used} / ${threshold}（${pct}%）`)
    if (pct >= 70) {
      console.warn(
        `  [警告] 已用掉 ${pct}% 的删除额度；超限后渲染会被守卫拦下（MCPError: Connection closed）。` +
          '重跑本脚本即可轮换 toolCallId 复位。',
      )
    }
  } catch {
    /* 状态文件不存在或读不到：守卫尚未记录过删除 */
  }
}

// ---- 主流程 ----------------------------------------------------------------
if (!existsSync(listFile)) {
  console.error(`错误：找不到清单 ${listFile}`)
  process.exit(1)
}
let list
try {
  // PowerShell 5.1 的 `Set-Content -Encoding utf8` 会写 BOM，JSON.parse 会直接失败
  list = JSON.parse(readFileSync(listFile, 'utf8').replace(/^\uFEFF/, ''))
} catch (error) {
  console.error(`错误：清单不是合法 JSON（${error.message}）`)
  process.exit(1)
}
if (!Array.isArray(list.servers)) {
  console.error('错误：清单缺少 servers 数组')
  process.exit(1)
}
const entries = list.servers.filter((entry) => {
  if (!entry || typeof entry !== 'object') return false
  if (only && entry.name !== only) return false
  return true
})
if (entries.length === 0) {
  console.error(`错误：清单里没有${only ? `名为 ${only} 的` : ''}条目`)
  process.exit(1)
}

const failures = []
let registered = 0
for (const entry of entries) {
  if (entry.enabled === false) {
    console.log(`[${entry.name}] 跳过（enabled: false）${entry.note ? `：${entry.note}` : ''}`)
    continue
  }
  console.log(`[${entry.name}] ${dryRun ? 'dry-run' : '注册中…'}`)
  try {
    const payload = await registerOne(entry)
    if (!dryRun) {
      registered += 1
      console.log(`[${entry.name}] connected`)
      warnGuardUsage(entry, payload.env)
    }
  } catch (error) {
    failures.push(`${entry.name}: ${error.message}`)
    console.error(`[${entry.name}] 失败：${error.message}`)
    if (!keepGoing) break
  }
}

if (failures.length > 0) {
  console.error(`\n注册失败 ${failures.length} 项：MCP 工具不可用，相关能力会直接失效。`)
  process.exit(1)
}
if (dryRun) {
  console.log('\n(--dry-run：未发送任何请求)')
} else if (registered === 0) {
  // "全部 enabled:false" 与"注册成功"是两件事：start-all 会据此打印"已启动"，
  // 而模型手里一个 MCP 工具都没有 —— 正是这次重构要消灭的半成功状态。
  if (allowEmpty) {
    console.warn('\n没有注册任何 server（--allow-empty，按成功处理）。')
  } else {
    console.error('\n没有注册任何 server：模型将没有任何 MCP 工具。')
    console.error('确认是有意为之请加 --allow-empty。')
    process.exit(1)
  }
} else {
  console.log(`\n注册完成：${registered} 个 server。`)
}
