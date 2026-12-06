param(
  [string]$Setup = 'C:\installer\nanshanfangzhi-0.1.0-setup.exe',
  [string]$OutDir = 'C:\out',
  [switch]$FullInstall
)

$ErrorActionPreference = 'Stop'
New-Item -ItemType Directory -Force -Path $OutDir | Out-Null

function Has-Command([string]$Name) {
  return [bool](Get-Command $Name -ErrorAction SilentlyContinue)
}

$installDir = Join-Path $env:LOCALAPPDATA 'NanshanFangzhi'
$logPath = Join-Path $OutDir 'setup.log'
$result = [ordered]@{
  started_at = (Get-Date).ToString('s')
  setup = $Setup
  setup_exists = (Test-Path $Setup)
  python = (Has-Command 'python')
  node = (Has-Command 'node')
  ffmpeg = (Has-Command 'ffmpeg')
  full_install_requested = [bool]$FullInstall
  install_dir = $installDir
  exit_code = $null
  install_dir_exists = $false
  start_cmd_exists = $false
  uninstaller_exists = $false
  board_dist_exists = $false
  fz_venv_exists = $false
  kviz_venv_exists = $false
  kgraph_venv_exists = $false
  env_created = $false
  preflight_blocked = $false
  log_tail = @()
}

if (-not $result.setup_exists) {
  $result.error = "找不到安装程序：$Setup"
  $result | ConvertTo-Json -Depth 5 | Set-Content -Path (Join-Path $OutDir 'result.json') -Encoding UTF8
  Write-Host "ERROR: $($result.error)" -ForegroundColor Red
  exit 1
}

try {
  $arguments = @('/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', '/NOICONS', "/LOG=$logPath")
  $process = Start-Process -FilePath $Setup -ArgumentList $arguments -Wait -PassThru
  $result.exit_code = $process.ExitCode
} catch {
  $result.error = $_.Exception.Message
}

$result.install_dir_exists = Test-Path $installDir
$result.start_cmd_exists = Test-Path (Join-Path $installDir 'start.cmd')
$result.uninstaller_exists = Test-Path (Join-Path $installDir 'unins000.exe')
$result.board_dist_exists = Test-Path (Join-Path $installDir 'board\dist\index.html')
$result.fz_venv_exists = Test-Path (Join-Path $installDir 'fz-ctx-manager-repository\.venv\Scripts\python.exe')
$result.kviz_venv_exists = Test-Path (Join-Path $installDir 'manim-modification-repository\.venv\Scripts\kviz.exe')
$result.kgraph_venv_exists = Test-Path (Join-Path $installDir 'knoledge-relevancy-graph\.venv\Scripts\knowledge-graph.exe')
$result.env_created = Test-Path (Join-Path $installDir 'fz-ctx-manager-repository\.env')
$result.preflight_blocked = (-not $result.install_dir_exists) -and ($null -ne $result.exit_code)

if (Test-Path $logPath) {
  $result.log_tail = @(Get-Content $logPath -Tail 40)
}

$result | ConvertTo-Json -Depth 5 | Set-Content -Path (Join-Path $OutDir 'result.json') -Encoding UTF8

Write-Host '=== sandbox install test ===' -ForegroundColor Cyan
Write-Host "setup: $Setup"
Write-Host "exit: $($result.exit_code)  install_dir_exists: $($result.install_dir_exists)  start_cmd: $($result.start_cmd_exists)"
Write-Host "full_install_requested: $($result.full_install_requested)  env_created: $($result.env_created)"
Write-Host "result: $(Join-Path $OutDir 'result.json')"
Write-Host "log: $logPath"
