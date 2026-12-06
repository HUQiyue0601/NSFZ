param(
  [switch]$CheckOnly,
  [switch]$SkipBoard,
  [switch]$Fresh,
  [string]$Python = 'python'
)

# uv 会把 "Using CPython..." 写到 stderr；Stop 会把它当成终止错误，
# 所以这里用 Continue，具体的失败由各条命令的 $LASTEXITCODE 判断。
$ErrorActionPreference = 'Continue'
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

function Write-Step([string]$Message) {
  Write-Host "`n== $Message" -ForegroundColor Cyan
}

function Fail([string]$Message) {
  Write-Host "ERROR: $Message" -ForegroundColor Red
  exit 1
}

function Test-Command([string]$Name) {
  return [bool](Get-Command $Name -ErrorAction SilentlyContinue)
}

Write-Step '检查运行环境'
if (-not (Test-Command $Python)) { Fail "找不到 Python：$Python" }
$pythonVersion = (& $Python -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')").Trim()
if ([version]$pythonVersion -lt [version]'3.12') {
  Fail "Python 版本过低：$pythonVersion（需要 3.12+）"
}

if (-not (Test-Command 'node')) { Fail '找不到 Node.js（需要 20.19+ 或 22.12+）' }
$nodeVersion = (& node -p "process.versions.node").Trim()
if ([version]$nodeVersion -lt [version]'20.19.0') { Fail "Node.js 版本过低：$nodeVersion（需要 20.19+ 或 22.12+）" }
if (-not (Test-Command 'npm')) { Fail '找不到 npm' }

$hasUv = Test-Command 'uv'
$hasFfmpeg = Test-Command 'ffmpeg'
$hasLatex = (Test-Command 'latex') -or (Test-Command 'pdflatex')
if (-not $hasUv) { Write-Warning '未找到 uv，将回退到 python -m venv + pip；首次安装会慢一些。' }
if (-not $hasFfmpeg) { Write-Warning '未找到 ffmpeg：没有它 kviz 无法编码透明 WebM。' }
if (-not $hasLatex) { Write-Warning '未找到 TeX：MathTex 公式会降级或失败，普通中文/图形不受影响。' }

foreach ($file in 'LICENSE', 'VERSION', 'board\package-lock.json', 'integration\start-all.mjs') {
  if (-not (Test-Path (Join-Path $root $file))) { Fail "安装包不完整，缺少：$file" }
}

Write-Host "Python : $pythonVersion ($((Get-Command $Python).Source))"
Write-Host "Node   : $nodeVersion"
Write-Host "uv     : $(if ($hasUv) { 'yes' } else { 'no（回退 pip）' })"
Write-Host "ffmpeg : $(if ($hasFfmpeg) { 'yes' } else { 'missing' })"
Write-Host "TeX    : $(if ($hasLatex) { 'yes' } else { 'missing（可选）' })"

if ($CheckOnly) {
  Write-Host "`nCheckOnly 完成：环境可用；未安装依赖、未改任何文件。" -ForegroundColor Green
  exit 0
}

if ($SkipBoard -and -not (Test-Path (Join-Path $root 'board\dist\index.html'))) {
  Fail '-SkipBoard 需要已有 board/dist/index.html；先去掉该参数完成前端构建'
}

function Sync-PythonService([string]$Dir) {
  Write-Step "安装 Python 依赖：$Dir"
  Push-Location (Join-Path $root $Dir)
  try {
    if ($hasUv) {
      if (-not (Test-Path '.venv')) { & uv venv --python $Python }
      & uv sync --python $Python
      if ($LASTEXITCODE -ne 0) { throw "uv sync 失败：$Dir" }
    } else {
      if (-not (Test-Path '.venv')) { & $Python -m venv .venv }
      & .\.venv\Scripts\python.exe -m pip install -U pip
      & .\.venv\Scripts\python.exe -m pip install -e .
      if ($LASTEXITCODE -ne 0) { throw "pip install -e 失败：$Dir" }
    }
  } finally {
    Pop-Location
  }
}

Sync-PythonService 'fz-ctx-manager-repository'
Sync-PythonService 'manim-modification-repository'
Sync-PythonService 'knoledge-relevancy-graph'

if (-not $SkipBoard) {
  Write-Step '安装并构建前端'
  Push-Location (Join-Path $root 'board')
  try {
    if ($Fresh -or -not (Test-Path 'node_modules')) {
      & npm ci
      if ($LASTEXITCODE -ne 0) { throw 'npm ci 失败' }
    } else {
      Write-Host 'node_modules 已存在，跳过 npm ci（-Fresh 可强制重装）'
    }
    & npm run build
    if ($LASTEXITCODE -ne 0) { throw 'npm run build 失败' }
  } finally {
    Pop-Location
  }
  if (-not (Test-Path (Join-Path $root 'board\dist\index.html'))) {
    Fail '前端构建完成，但没有找到 board/dist/index.html'
  }
}

$startCmd = @'
@echo off
cd /d "%~dp0"
node integration\start-all.mjs --prod
pause
'@
Set-Content -Path (Join-Path $root 'start.cmd') -Value $startCmd -Encoding ASCII

Write-Host "`n安装完成。" -ForegroundColor Green
Write-Host '下一步：'
Write-Host '  1. 把 fz-ctx-manager-repository\.env.example 复制为 .env，填入模型凭据。'
Write-Host '  2. 需要知乎能力时，在同一个 .env 里设置 ZHIHU_TOKEN；不需要就保持为空。'
Write-Host '  3. 双击 start.cmd（或运行 node integration/start-all.mjs --prod）。'
Write-Host '  4. 首次启动前确认 8300 / 8400 / 8765 / 5173 端口空闲。'
