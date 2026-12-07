/** 路径与配置：所有模块共用，避免各自拼相对路径。 */
import { readFileSync, existsSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

export const here = path.dirname(fileURLToPath(import.meta.url))
/** 仓库根。ops/ 的上一级。 */
export const workspace = path.resolve(here, '..')

export const config = JSON.parse(readFileSync(path.join(here, 'config.json'), 'utf8'))

export function fromWorkspace(rel) {
  return path.resolve(workspace, rel)
}

/**
 * 平台差异只集中在这里。
 *
 * - venv 可执行目录：Windows 是 `Scripts/`，POSIX 是 `bin/`
 * - 可执行名：Windows 带 `.exe`，POSIX 不带
 * - kviz 在 POSIX 上是 pip 生成的 console_script（shebang 指向 venv python），
 *   直接 spawn 就是那个进程，没有 Windows 那种 `python.exe → kviz.exe` 的两级 launcher
 */
export const IS_WIN = process.platform === 'win32'
export const VENV_BIN = IS_WIN ? 'Scripts' : 'bin'
export const exeName = (base) => (IS_WIN ? `${base}.exe` : base)

const fzDir = fromWorkspace(config.paths.fzDir)
const kvizDir = fromWorkspace(config.paths.kvizDir)
const kgraphDir = fromWorkspace(config.paths.kgraphDir)

export const paths = {
  boardDist: fromWorkspace(config.paths.boardDist),
  usersDir: fromWorkspace(config.paths.usersDir),
  fzDir,
  kvizDir,
  kgraphDir,
  modelsTemplate: fromWorkspace(config.paths.modelsTemplate),
  devicesFile: path.join(fromWorkspace(config.paths.usersDir), 'devices.json'),
  secretFile: path.join(fromWorkspace(config.paths.usersDir), '.secret'),
  childFile: path.join(fromWorkspace(config.paths.usersDir), '.children.json'),
  fzPython: path.join(fzDir, '.venv', VENV_BIN, exeName('python')),
  kvizExe: path.join(kvizDir, '.venv', VENV_BIN, exeName('kviz')),
  kgPython: path.join(kgraphDir, '.venv', VENV_BIN, exeName('python')),
}

/** 某个设备的目录布局。 */
export function devicePaths(deviceId) {
  const root = path.join(paths.usersDir, deviceId)
  return {
    root,
    data: path.join(root, 'data'),
    kvizHome: path.join(root, 'kviz'),
    kvizSessions: path.join(root, 'kviz', 'sessions'),
    kgData: path.join(root, 'kg'),
  }
}

export function assertPrerequisites() {
  const activate = IS_WIN ? '.venv\\Scripts\\activate' : 'source .venv/bin/activate'
  const checks = [
    [paths.boardDist, 'board/dist（先 cd board && npm run build）'],
    [paths.fzPython, `fz 的 python（fz-ctx-manager-repository/.venv，${activate}）`],
    [paths.kvizExe, `kviz（manim-modification-repository/.venv，${activate}）`],
    [paths.modelsTemplate, '模型模板 data/models.json'],
  ]
  if (config.kgraph?.enabled) {
    checks.push([paths.kgPython, `kgraph 的 python（knoledge-relevancy-graph/.venv，${activate}）`])
  }
  const missing = checks.filter(([p]) => !existsSync(p))
  if (missing.length > 0) {
    const lines = missing.map(([p, what]) => `  - 缺 ${what}\n    ${p}`)
    throw new Error(`前置条件未满足：\n${lines.join('\n')}`)
  }
}
