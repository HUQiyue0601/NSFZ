/**
 * 留存与清理。
 *
 *   node ops/gc.mjs                  # 只清过期片段（运行中也安全）
 *   node ops/gc.mjs --frames         # 额外清 PNG 帧（会破坏该片段的 png 序列/export）
 *   node ops/gc.mjs --content        # 额外按留存策略清书/会话/资产与废弃设备（需先停网关）
 *   node ops/gc.mjs --dry-run        # 只报告不删
 *
 * 语义：
 * - 片段：clip.webm 超过 retention.clipDays 才整段删除，并同步修掉 session.json 里的引用。
 * - 书/会话：以 session 为单位级联（session → 它引用的 book、graph），不按单个文件 mtime 各删各的，
 *   否则会出现"会话还在、书被删了"的悬空引用。
 * - 资产：只删"没有任何存活书引用 + 超过 bookDays"的 data/assets 文件。
 * - 设备：以 devices.json 的 lastSeen 为准（目录 mtime 是创建时间，活跃设备也会被误删）。
 */
import { existsSync, readdirSync, readFileSync, renameSync, rmSync, statSync, writeFileSync } from 'node:fs'
import path from 'node:path'
import net from 'node:net'

import { config, paths } from './paths.mjs'

const args = new Set(process.argv.slice(2))
const withContent = args.has('--content')
const withFrames = args.has('--frames')
const dryRun = args.has('--dry-run')

const now = Date.now()
const DAY = 24 * 60 * 60 * 1000
const framesMs = config.retention.framesMinutes * 60 * 1000
const clipMs = config.retention.clipDays * DAY
const bookMs = config.retention.bookDays * DAY
const deviceMs = config.retention.deviceDays * DAY

const report = []
const totals = { files: 0, bytes: 0 }

function note(kind, target, bytes) {
  report.push(`  ${dryRun ? '[dry-run] ' : ''}${kind}  ${target}${bytes ? `  ${human(bytes)}` : ''}`)
  totals.files += 1
  totals.bytes += bytes ?? 0
}

function human(n) {
  if (n > 1024 * 1024 * 1024) return `${(n / 1024 / 1024 / 1024).toFixed(2)} GB`
  if (n > 1024 * 1024) return `${(n / 1024 / 1024).toFixed(1)} MB`
  return `${(n / 1024).toFixed(0)} KB`
}

function dirSize(dir) {
  let total = 0
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name)
    if (entry.isDirectory()) total += dirSize(full)
    else {
      try {
        total += statSync(full).size
      } catch {
        /* 竞态 */
      }
    }
  }
  return total
}

function removeDir(dir, kind) {
  if (!existsSync(dir)) return
  const bytes = dirSize(dir)
  if (!dryRun) rmSync(dir, { recursive: true, force: true })
  note(kind, path.relative(paths.usersDir, dir), bytes)
}

function removeFile(file, kind) {
  if (!existsSync(file)) return
  const bytes = statSync(file).size
  if (!dryRun) rmSync(file, { force: true })
  note(kind, path.relative(paths.usersDir, file), bytes)
}

function readJson(file) {
  try {
    return JSON.parse(readFileSync(file, 'utf8'))
  } catch {
    return null
  }
}

function writeJson(file, value) {
  if (dryRun) return
  const tmp = `${file}.gc.tmp`
  writeFileSync(tmp, JSON.stringify(value, null, 1), 'utf8')
  renameSync(tmp, file)
}

function loadDevices() {
  if (!existsSync(paths.devicesFile)) return {}
  return readJson(paths.devicesFile) ?? {}
}

/** 过期片段：整段删除，并把 session.json 里的引用一并摘掉。 */
function pruneClips(deviceDir) {
  const sessionsDir = path.join(deviceDir, 'kviz', 'sessions')
  if (!existsSync(sessionsDir)) return
  for (const session of readdirSync(sessionsDir, { withFileTypes: true })) {
    if (!session.isDirectory()) continue
    const sessionFile = path.join(sessionsDir, session.name, 'session.json')
    const clipsDir = path.join(sessionsDir, session.name, 'clips')
    if (!existsSync(clipsDir)) continue

    const removedIds = []
    for (const clip of readdirSync(clipsDir, { withFileTypes: true })) {
      if (!clip.isDirectory()) continue
      const clipPath = path.join(clipsDir, clip.name)
      const webm = path.join(clipPath, 'clip.webm')
      if (!existsSync(webm)) continue
      if (now - statSync(webm).mtimeMs <= clipMs) continue
      removedIds.push(clip.name)
      removeDir(clipPath, '过期片段')
    }

    if (removedIds.length > 0 && existsSync(sessionFile)) {
      const data = readJson(sessionFile)
      if (data?.clips) {
        data.clips = data.clips.filter((c) => !removedIds.includes(String(c.id).padStart(4, '0')))
        writeJson(sessionFile, data)
      }
    }
  }
}

/** 可选：删 PNG 帧（会让该片段失去 png 序列与 export png 能力）。 */
function pruneFrames(deviceDir) {
  const sessionsDir = path.join(deviceDir, 'kviz', 'sessions')
  if (!existsSync(sessionsDir)) return
  for (const session of readdirSync(sessionsDir, { withFileTypes: true })) {
    if (!session.isDirectory()) continue
    const clipsDir = path.join(sessionsDir, session.name, 'clips')
    if (!existsSync(clipsDir)) continue
    for (const clip of readdirSync(clipsDir, { withFileTypes: true })) {
      if (!clip.isDirectory()) continue
      const framesDir = path.join(clipsDir, clip.name, 'frames')
      if (!existsSync(framesDir)) continue
      if (now - statSync(framesDir).mtimeMs <= framesMs) continue
      removeDir(framesDir, 'PNG 帧')
    }
  }
}

/** 书/会话：按 session 级联。 */
function pruneContent(deviceDir) {
  const dataDir = path.join(deviceDir, 'data')
  if (!existsSync(dataDir)) return

  const sessions = new Map() // sid -> { file, bookId }
  for (const name of readdirSync(dataDir)) {
    if (!name.startsWith('session-') || !name.endsWith('.json')) continue
    const file = path.join(dataDir, name)
    const data = readJson(file)
    const sid = data?.id ?? name.slice('session-'.length, -'.json'.length)
    const created = typeof data?.created_at === 'number' ? data.created_at * 1000 : null
    const age = now - (created ?? statSync(file).mtimeMs)
    if (age > bookMs) {
      removeFile(file, '过期会话')
      continue
    }
    sessions.set(sid, { file, bookId: data?.book_id ?? null })
  }

  // 引用中的 book / graph 保留；图按「存活 session 对应的 graph-<sid>.json」判断，
  // 不能无条件保留所有 graph-*（否则图文件永不清理）
  const keep = new Set()
  for (const { bookId } of sessions.values()) if (bookId) keep.add(`book-${bookId}.json`)
  for (const sid of sessions.keys()) keep.add(`graph-${sid}.json`)

  for (const name of readdirSync(dataDir)) {
    if (!/^(book|graph)-/.test(name)) continue
    if (keep.has(name)) continue
    const file = path.join(dataDir, name)
    if (now - statSync(file).mtimeMs <= bookMs) continue
    removeFile(file, '过期书籍/图')
  }

  // 只清没有被任何存活书引用的资产
  const assetDir = path.join(dataDir, 'assets')
  if (!existsSync(assetDir)) return
  const referenced = new Set()
  for (const name of readdirSync(dataDir)) {
    if (!name.startsWith('book-')) continue
    const book = readJson(path.join(dataDir, name))
    for (const chunk of Object.values(book?.chunks ?? {})) {
      for (const img of chunk?.images ?? []) referenced.add(img)
    }
  }
  for (const name of readdirSync(assetDir)) {
    if (referenced.has(name)) continue
    const file = path.join(assetDir, name)
    if (now - statSync(file).mtimeMs <= bookMs) continue
    removeFile(file, '孤立资产')
  }
}

function portBusy(port) {
  return new Promise((resolve) => {
    const probe = net.connect({ port, host: '127.0.0.1' })
    probe.once('connect', () => {
      probe.destroy()
      resolve(true)
    })
    probe.once('error', () => resolve(false))
  })
}

async function main() {
  if (!existsSync(paths.usersDir)) {
    console.log('users/ 不存在，无需清理')
    return
  }
  const gatewayPort = Number(process.env.NSFZ_GATEWAY_PORT ?? config.gateway.port)
  if (withContent && (await portBusy(gatewayPort))) {
    console.error(`⛔ 网关仍在 :${gatewayPort} 运行，--content 会删掉运行中实例的数据文件。`)
    console.error('   请先停掉 gateway，再执行 node ops/gc.mjs --content')
    process.exit(1)
  }

  const devices = loadDevices()
  const dirs = readdirSync(paths.usersDir, { withFileTypes: true }).filter((e) => e.isDirectory())
  const alive = new Set(dirs.map((d) => d.name))

  for (const entry of dirs) {
    const deviceDir = path.join(paths.usersDir, entry.name)
    const lastSeenSec = devices[entry.name]?.lastSeen
    // 没有记录时退回目录 mtime，但设备一旦被网关访问过就一定有 lastSeen
    const lastSeen = lastSeenSec ? lastSeenSec * 1000 : statSync(deviceDir).mtimeMs
    if (withContent && now - lastSeen > deviceMs) {
      removeDir(deviceDir, `废弃设备（${Math.round((now - lastSeen) / DAY)} 天未访问）`)
      alive.delete(entry.name)
      continue
    }
    pruneClips(deviceDir)
    if (withFrames) pruneFrames(deviceDir)
    if (withContent) pruneContent(deviceDir)
  }

  // 设备表同步：删掉目录已不存在的记录
  if (withContent) {
    let changed = false
    for (const id of Object.keys(devices)) {
      if (!alive.has(id)) {
        delete devices[id]
        changed = true
      }
    }
    if (changed && !dryRun) writeJson(paths.devicesFile, devices)
  }

  console.log(report.length > 0 ? '清理完成：' : '清理完成：没有需要清理的内容')
  for (const line of report) console.log(line)
  if (totals.files > 0) console.log(`  合计 ${totals.files} 项，释放 ${human(totals.bytes)}`)
  if (!withContent) console.log('\n提示：书/会话/废弃设备需要停网关后跑 node ops/gc.mjs --content')
  if (!withFrames) console.log('提示：PNG 帧默认保留（删了会让片段失去 png 序列与 export png）；要清加 --frames')
}

void main()
