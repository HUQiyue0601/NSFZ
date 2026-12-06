#!/usr/bin/env node
/**
 * 打包预检：检查“将要放进安装包”的目录里没有缓存、密钥和本地路径。
 *
 * 用法：
 *   node packaging/preflight.mjs --root packaging/stage/nanshanfangzhi-0.1.0
 *   node packaging/preflight.mjs --root .          # 也可以检查当前仓库（会有警告）
 */
import { readdir, readFile, stat } from 'node:fs/promises'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const here = path.dirname(fileURLToPath(import.meta.url))
const args = process.argv.slice(2)
const rootIndex = args.indexOf('--root')
if (rootIndex < 0 || !args[rootIndex + 1]) {
  console.error('usage: node packaging/preflight.mjs --root <staged-dir>')
  process.exit(2)
}
const root = path.resolve(args[rootIndex + 1])

const errors = []
const warnings = []
const textExt = new Set([
  '.md', '.json', '.mjs', '.js', '.ts', '.tsx', '.py', '.toml', '.yml', '.yaml',
  '.txt', '.html', '.css', '.ps1', '.cmd', '.example',
])
const forbiddenDirs = new Set([
  '.git', '.venv', 'node_modules', 'data', '.kviz', 'media', '.tools',
  '__pycache__', '.pytest_cache', '.mypy_cache', '.ruff_cache', 'stage',
])
const forbiddenFiles = new Set([
  '产品说明计划书.md', '南山访知-项目介绍.md', '05-提交说明.md', '.DS_Store', 'Thumbs.db',
])
const secretPatterns = [
  [/D:[\\/]MCH[\\/]Research/i, '包含本机绝对路径 D:\\MCH\\Research'],
  [/sk-[A-Za-z0-9]{20,}/, '疑似真实 API key'],
  [/Bearer\s+[A-Za-z0-9._\-]{20,}/, '疑似真实 Bearer token'],
  [/-----BEGIN [A-Z ]*PRIVATE KEY-----/, '包含私钥'],
]

const manifestPath = path.join(root, 'packaging', 'manifest.json')
let manifest = null
try {
  manifest = JSON.parse(await readFile(manifestPath, 'utf8'))
} catch (error) {
  errors.push(`无法读取 packaging/manifest.json：${error.message}`)
}

const required = [
  'LICENSE',
  'README.md',
  'VERSION',
  'integration/start-all.mjs',
  'integration/mcp.servers.json',
  'board/index.html',
  'board/package.json',
  'board/package-lock.json',
  'board/dist/index.html',
  'fz-ctx-manager-repository/pyproject.toml',
  'fz-ctx-manager-repository/uv.lock',
  'fz-ctx-manager-repository/.env.example',
  'manim-modification-repository/pyproject.toml',
  'manim-modification-repository/uv.lock',
  'manim-modification-repository/LICENSE',
  'knoledge-relevancy-graph/pyproject.toml',
  'knoledge-relevancy-graph/uv.lock',
  'knoledge-relevancy-graph/.env.example',
  'packaging/install.ps1',
]
for (const file of required) {
  try {
    await stat(path.join(root, file))
  } catch {
    errors.push(`缺少必需文件：${file}`)
  }
}

async function walk(dir) {
  let entries
  try {
    entries = await readdir(dir, { withFileTypes: true })
  } catch (error) {
    errors.push(`无法读取目录 ${dir}：${error.message}`)
    return
  }
  for (const entry of entries) {
    const full = path.join(dir, entry.name)
    const rel = path.relative(root, full).split(path.sep).join('/')
    if (entry.isDirectory()) {
      if (forbiddenDirs.has(entry.name) || rel === 'docs' || rel === 'packaging/dist' || rel === 'packaging/stage') {
        errors.push(`不应进入安装包的目录：${rel}/`)
        continue
      }
      await walk(full)
      continue
    }
    if (!entry.isFile()) continue
    if (entry.name === '.env' || (entry.name.startsWith('.env.') && entry.name !== '.env.example')) {
      errors.push(`不应进入安装包的 .env：${rel}`)
    }
    if (entry.name.startsWith('COMMIT_MSG')) errors.push(`不应进入安装包的开发草稿：${rel}`)
    if (forbiddenFiles.has(entry.name)) errors.push(`不应进入安装包的文档：${rel}`)
    if (/\.(pyc|pyo|log|tmp|bak|orig)$/i.test(entry.name) || entry.name.endsWith('~')) {
      errors.push(`不应进入安装包的缓存/临时文件：${rel}`)
    }

    const base = path.basename(rel)
    const ext = path.extname(base).toLowerCase()
    const isText = textExt.has(ext) || base === '.gitignore'
    if (!isText || base.endsWith('.lock') || base === 'package-lock.json') continue
    let info
    try {
      info = await stat(full)
    } catch {
      continue
    }
    if (info.size > 2 * 1024 * 1024) continue
    let text
    try {
      text = await readFile(full, 'utf8')
    } catch {
      continue
    }
    const lines = text.split(/\r?\n/)
    for (let i = 0; i < lines.length; i += 1) {
      for (const [re, message] of secretPatterns) {
        if (re.test(lines[i])) errors.push(`${rel}:${i + 1} ${message}`)
      }
    }
  }
}

await walk(root)

try {
  const license = await readFile(path.join(root, 'LICENSE'), 'utf8')
  if (!license.startsWith('MIT License')) errors.push('LICENSE 不是以 "MIT License" 开头的完整 MIT 文本')
} catch {
  /* 缺失已在 required 中报告 */
}

try {
  const version = (await readFile(path.join(root, 'VERSION'), 'utf8')).trim()
  if (manifest?.version && version !== manifest.version) {
    errors.push(`VERSION=${version} 与 manifest.version=${manifest.version} 不一致`)
  }
} catch {
  /* 缺失已在 required 中报告 */
}

try {
  const mcp = JSON.parse(await readFile(path.join(root, 'integration', 'mcp.servers.json'), 'utf8'))
  const zhihu = (mcp.servers ?? []).find((item) => item?.name === 'zhihu')
  const auth = zhihu?.headers?.Authorization
  if (auth && auth !== 'Bearer ${ZHIHU_TOKEN}') {
    errors.push('integration/mcp.servers.json 的 zhihu Authorization 不是 ${ZHIHU_TOKEN} 占位符，可能写入了真实 token')
  }
} catch (error) {
  errors.push(`无法解析 integration/mcp.servers.json：${error.message}`)
}

try {
  const boardPkg = JSON.parse(await readFile(path.join(root, 'board', 'package.json'), 'utf8'))
  if (boardPkg.version === '0.0.0') warnings.push('board/package.json 版本仍是 0.0.0，发布前建议改为与包一致')
} catch {
  /* 已在 required 中报告 */
}

try {
  const readme = await readFile(path.join(root, 'README.md'), 'utf8')
  if (/v0\.5/.test(readme)) warnings.push('README 仍提到 harness v0.5，与 VERSION/manifest 的 0.1.0 不一致')
} catch {
  /* 已在 required 中报告 */
}

for (const blocker of manifest?.releaseBlockers ?? []) warnings.push(`发布前处理：${blocker}`)

if (warnings.length > 0) {
  console.log(`\nWARNINGS (${warnings.length})`)
  for (const warning of warnings) console.log(`  - ${warning}`)
}
if (errors.length > 0) {
  console.error(`\nERRORS (${errors.length})`)
  for (const error of errors) console.error(`  - ${error}`)
  process.exit(1)
}
console.log(`\npreflight OK: ${root}`)
