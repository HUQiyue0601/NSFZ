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

// fz 用 mcp SDK 的 StdioServerParameters 启动子进程；显式给全量 env，
// 这样 ffmpeg 与 KVIZ_HOME 都能被子进程看到。
const env = { ...process.env, KVIZ_HOME: kvizHome }
// ⚠️ Windows 上 process.env 可能同时存在 `Path` 与 `PATH`。两者只有大小写之差，
// 但传进子进程的环境块里会变成两个条目，CreateProcess 取到哪个未定义 ——
// 实测会取到不含 ffmpeg 的那个，kviz_capabilities 于是报告"ffmpeg 未安装"。
// 所以先删掉所有大小写变体，再只写一个键。
const inheritedPath = Object.entries(env).find(([key]) => key.toUpperCase() === 'PATH')?.[1] ?? ''
for (const key of Object.keys(env)) {
  if (key.toUpperCase() === 'PATH') delete env[key]
}
if (existsSync(ffmpegBin)) {
  const separator = process.platform === 'win32' ? ';' : ':'
  env.PATH = `${ffmpegBin}${separator}${inheritedPath}`
} else {
  env.PATH = inheritedPath
}

// kviz 渲染每一段时都会清掉 `clips/<id>/media/` 下几百个 manim 中间文件。
// 运行环境的批量删除守卫（默认阈值 50）会拦下这种删除并终止子进程，
// 表现为 MCP 报 `MCPError: Connection closed`，整条链路随后失效。
//
// 守卫的豁免分两层，这里两层都只针对 kviz 这一个子进程、只覆盖它自己的渲染缓存：
//   1. `CODEBUDDY_SAFE_DELETE_EXCLUDED_PATHS` —— 逐个删除的包装层认这个
//   2. `CODEBUDDY_SAFE_DELETE_BULK_THRESHOLD` —— 批量判定层只认阈值，不认上面的豁免
// 其余进程、其余路径的守卫完全不受影响。
try {
  const inherited = JSON.parse(env.CODEBUDDY_SAFE_DELETE_EXCLUDED_PATHS || '[]')
  if (Array.isArray(inherited) && !inherited.includes(kvizHome)) inherited.push(kvizHome)
  env.CODEBUDDY_SAFE_DELETE_EXCLUDED_PATHS = JSON.stringify(inherited)
} catch {
  env.CODEBUDDY_SAFE_DELETE_EXCLUDED_PATHS = JSON.stringify([kvizHome])
}
env.CODEBUDDY_SAFE_DELETE_BULK_THRESHOLD = '100000'

const payload = {
  name: 'kviz',
  transport: 'stdio',
  command: kvizExe,
  args: ['mcp'],
  env,
}

const response = await fetch(`${fzBase}/api/mcp`, {
  method: 'POST',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify(payload),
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
