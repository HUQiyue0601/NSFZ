param(
  [string]$Iscc = '',
  [switch]$KeepStage,
  [switch]$SkipBuild
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

function Fail([string]$Message) {
  Write-Host "ERROR: $Message" -ForegroundColor Red
  exit 1
}

if (-not $Iscc) {
  $candidates = @(
    "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe",
    'C:\Program Files (x86)\Inno Setup 6\ISCC.exe',
    'C:\Program Files\Inno Setup 6\ISCC.exe'
  )
  $Iscc = $candidates | Where-Object { Test-Path $_ } | Select-Object -First 1
}
if (-not $Iscc -or -not (Test-Path $Iscc)) {
  Fail '找不到 ISCC.exe。先安装 Inno Setup 6，或用 -Iscc 指定路径。'
}

$stage = Join-Path $PSScriptRoot 'stage\nanshanfangzhi-0.1.0'
$dist = Join-Path $PSScriptRoot 'dist'
$iss = Join-Path $PSScriptRoot 'installer.iss'
$setup = Join-Path $dist 'nanshanfangzhi-0.1.0-setup.exe'

if (-not $SkipBuild) {
  Write-Host '== 构建源码包并准备 stage ==' -ForegroundColor Cyan
  & node (Join-Path $PSScriptRoot 'build.mjs') --skip-build --keep-stage
  if ($LASTEXITCODE -ne 0) { Fail 'packaging/build.mjs 失败' }
}

if (-not (Test-Path (Join-Path $stage 'packaging\install.ps1'))) {
  Fail "stage 不完整：$stage；去掉 -SkipBuild 重试"
}
New-Item -ItemType Directory -Force -Path $dist | Out-Null

Write-Host '== 编译 Inno Setup 安装程序 ==' -ForegroundColor Cyan
& $Iscc "/DStageDir=$stage" "/O$dist" $iss
if ($LASTEXITCODE -ne 0) { Fail 'ISCC 编译失败' }
if (-not (Test-Path $setup)) { Fail "没有找到输出：$setup" }

$hash = (Get-FileHash $setup -Algorithm SHA256).Hash.ToLower()
Set-Content -Path (Join-Path $dist 'SETUP-SHA256.txt') -Value "$hash  nanshanfangzhi-0.1.0-setup.exe" -Encoding ASCII

Write-Host "`n安装程序：$setup" -ForegroundColor Green
Write-Host "大小：$([math]::Round((Get-Item $setup).Length / 1MB, 1)) MB"
Write-Host "SHA256：$hash"

if (-not $KeepStage) {
  Remove-Item -LiteralPath (Join-Path $PSScriptRoot 'stage') -Recurse -Force
  Write-Host 'stage 已清理（-KeepStage 可保留）'
}
