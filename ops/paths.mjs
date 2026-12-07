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

export const paths = {
  boardDist: fromWorkspace(config.paths.boardDist),
  usersDir: fromWorkspace(config.paths.usersDir),
  fzDir: fromWorkspace(config.paths.fzDir),
  kvizDir: fromWorkspace(config.paths.kvizDir),
  kgraphDir: fromWorkspace(config.paths.kgraphDir),
  modelsTemplate: fromWorkspace(config.paths.modelsTemplate),
  devicesFile: path.join(fromWorkspace(config.paths.usersDir), 'devices.json'),
  secretFile: path.join(fromWorkspace(config.paths.usersDir), '.secret'),
  childFile: path.join(fromWorkspace(config.paths.usersDir), '.children.json'),
  fzPython: path.join(fromWorkspace(config.paths.fzDir), '.venv', 'Scripts', 'python.exe'),
  kvizExe: path.join(fromWorkspace(config.paths.kvizDir), '.venv', 'Scripts', 'kviz.exe'),
  kgPython: path.join(fromWorkspace(config.paths.kgraphDir), '.venv', 'Scripts', 'python.exe'),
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
  const checks = [
    [paths.boardDist, 'board/dist（先 cd board && npm run build）'],
    [paths.fzPython, 'fz 的 python.exe（fz-ctx-manager-repository/.venv）'],
    [paths.kvizExe, 'kviz.exe（manim-modification-repository/.venv）'],
    [paths.modelsTemplate, '模型模板 data/models.json'],
  ]
  if (config.kgraph?.enabled) {
    checks.push([paths.kgPython, 'kgraph 的 python.exe（knoledge-relevancy-graph/.venv）'])
  }
  const missing = checks.filter(([p]) => !existsSync(p))
  if (missing.length > 0) {
    const lines = missing.map(([p, what]) => `  - 缺 ${what}\n    ${p}`)
    throw new Error(`前置条件未满足：\n${lines.join('\n')}`)
  }
}
