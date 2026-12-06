#!/usr/bin/env node
/**
 * 构建一个可分发的 Windows 源码包：
 *   1. 复制白名单目录（排除 .env / data / venv / node_modules / 缓存）
 *   2. 构建 board 并把 dist 放进包内
 *   3. 跑预检（密钥、绝对路径、禁入文件）
 *   4. 打 zip + SHA256
 *
 * 用法：
 *   node packaging/build.mjs                 # 有 node_modules 时直接构建
 *   node packaging/build.mjs --fresh         # 先 npm ci
 *   node packaging/build.mjs --no-install    # 不安装依赖，直接 npm run build
 *   node packaging/build.mjs --skip-build    # 复用已有 board/dist
 *   node packaging/build.mjs --keep-stage    # 保留 packaging/stage 便于检查
 */
import { cp, mkdir, readFile, readdir, rm, stat, writeFile } from 'node:fs/promises'
import { existsSync } from 'node:fs'
import { spawnSync } from 'node:child_process'
import { createHash } from 'node:crypto'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const here = path.dirname(fileURLToPath(import.meta.url))
const root = path.resolve(here, '..')
const args = new Set(process.argv.slice(2))
const version = (await readFile(path.join(root, 'VERSION'), 'utf8')).trim()
const name = 'nanshanfangzhi'
const stageRoot = path.join(here, 'stage')
const stage = path.join(stageRoot, `${name}-${version}`)
const distDir = path.join(here, 'dist')
const zipPath = path.join(distDir, `${name}-${version}-win64.zip`)
const sumsPath = path.join(distDir, 'SHA256SUMS.txt')

const TOP = [
  'LICENSE',
  'README.md',
  'VERSION',
  '.gitignore',
  'integration',
  'board',
  'fz-ctx-manager-repository',
  'manim-modification-repository',
  'knoledge-relevancy-graph',
]
const EXCLUDE_DIRS = new Set([
  '.git', '.venv', 'node_modules', 'data', '.kviz', 'media', '.tools',
  '__pycache__', '.pytest_cache', '.mypy_cache', '.ruff_cache', 'dist', 'stage',
])
const ROOT_EXCLUDE_FILES = new Set(['产品说明计划书.md', '南山访知-项目介绍.md'])
const EXCLUDE_REL = new Set(['manim-modification-repository/docs/05-提交说明.md'])

function relOf(full) {
  return path.relative(root, full).split(path.sep).join('/')
}

function shouldSkip(full) {
  const rel = relOf(full)
  if (!rel) return false
  const parts = rel.split('/')
  if (parts.some((part) => EXCLUDE_DIRS.has(part))) return true
  if (rel === 'docs' || rel.startsWith('docs/')) return true
  if (ROOT_EXCLUDE_FILES.has(rel)) return true
  if (EXCLUDE_REL.has(rel)) return true
  const base = parts[parts.length - 1]
  if (base === '.env') return true
  if (base.startsWith('.env.') && base !== '.env.example') return true
  if (base.startsWith('COMMIT_MSG')) return true
  if (['.DS_Store', 'Thumbs.db'].includes(base)) return true
  if (/\.(pyc|pyo|log|tmp|bak|orig)$/i.test(base) || base.endsWith('~')) return true
  return false
}

function run(command, commandArgs, cwd) {
  const result = spawnSync(command, commandArgs, {
    cwd,
    stdio: 'inherit',
    shell: process.platform === 'win32',
  })
  if (result.error) throw result.error
  if (result.status !== 0) {
    throw new Error(`${command} ${commandArgs.join(' ')} 退出码 ${result.status}`)
  }
}

async function dirStats(dir) {
  let files = 0
  let bytes = 0
  async function walk(current) {
    for (const entry of await readdir(current, { withFileTypes: true })) {
      const full = path.join(current, entry.name)
      if (entry.isDirectory()) await walk(full)
      else if (entry.isFile()) {
        files += 1
        bytes += (await stat(full)).size
      }
    }
  }
  await walk(dir)
  return { files, bytes }
}

async function main() {
  console.log(`== 南山访知 ${version} 打包 ==`)
  console.log(`repo: ${root}`)

  if (!existsSync(path.join(root, 'LICENSE'))) throw new Error('缺少根目录 LICENSE')
  if (!existsSync(path.join(here, 'install.ps1'))) throw new Error('缺少 packaging/install.ps1')

  await rm(stage, { recursive: true, force: true })
  await mkdir(stage, { recursive: true })

  for (const item of TOP) {
    const src = path.join(root, item)
    if (!existsSync(src)) throw new Error(`缺少打包项：${item}`)
    const dst = path.join(stage, item)
    await mkdir(path.dirname(dst), { recursive: true })
    await cp(src, dst, {
      recursive: true,
      filter: (candidate) => !shouldSkip(candidate),
    })
    console.log(`copied: ${item}`)
  }

  // packaging 目录不能整目录 cp 到自己的子目录（会 EINVAL），逐个文件复制
  await mkdir(path.join(stage, 'packaging'), { recursive: true })
  for (const entry of await readdir(here, { withFileTypes: true })) {
    if (entry.name === 'dist' || entry.name === 'stage') continue
    const dst = path.join(stage, 'packaging', entry.name)
    await cp(path.join(here, entry.name), dst, { recursive: true })
  }
  console.log('copied: packaging')

  if (!args.has('--skip-build')) {
    const board = path.join(root, 'board')
    if (!args.has('--no-install') && (args.has('--fresh') || !existsSync(path.join(board, 'node_modules')))) {
      console.log('== npm ci ==')
      run('npm', ['ci'], board)
    }
    console.log('== npm run build ==')
    run('npm', ['run', 'build'], board)
  } else {
    console.log('skip build: 复用已有 board/dist')
  }

  const builtDist = path.join(root, 'board', 'dist')
  if (!existsSync(path.join(builtDist, 'index.html'))) {
    throw new Error('board/dist/index.html 不存在；先运行 npm run build，或去掉 --skip-build')
  }
  await cp(builtDist, path.join(stage, 'board', 'dist'), { recursive: true })
  console.log('copied: board/dist')

  console.log('== preflight ==')
  run('node', [path.join(here, 'preflight.mjs'), '--root', stage], root)

  await mkdir(distDir, { recursive: true })
  await rm(zipPath, { force: true })
  console.log('== zip ==')
  let zipped = spawnSync('tar', ['-a', '-c', '-f', zipPath, '-C', stage, '.'], { stdio: 'inherit' })
  if (zipped.error || zipped.status !== 0) {
    console.log('tar 失败，回退到 Compress-Archive')
    const escapedStage = stage.replace(/'/g, "''")
    const escapedZip = zipPath.replace(/'/g, "''")
    run('powershell', [
      '-NoProfile',
      '-Command',
      `Compress-Archive -Path '${escapedStage}\\*' -DestinationPath '${escapedZip}' -Force`,
    ], root)
  }

  const digest = createHash('sha256').update(await readFile(zipPath)).digest('hex')
  await writeFile(sumsPath, `${digest}  ${path.basename(zipPath)}\n`, 'utf8')

  const stats = await dirStats(stage)
  const zipSize = (await stat(zipPath)).size
  console.log('\n== done ==')
  console.log(`stage : ${stage}`)
  console.log(`files : ${stats.files}`)
  console.log(`raw   : ${(stats.bytes / 1024 / 1024).toFixed(1)} MB`)
  console.log(`zip   : ${zipPath}`)
  console.log(`size  : ${(zipSize / 1024 / 1024).toFixed(1)} MB`)
  console.log(`sha256: ${digest}`)

  if (!args.has('--keep-stage')) {
    await rm(stage, { recursive: true, force: true })
    await rm(stageRoot, { recursive: true, force: true })
    console.log('stage removed（--keep-stage 可保留）')
  }
}

try {
  await main()
} catch (error) {
  console.error(`\nBUILD FAILED: ${error.message}`)
  console.error(`stage 保留在 ${stage}，便于排查`)
  process.exitCode = 1
}
