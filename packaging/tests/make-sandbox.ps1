param(
  [string]$Dist = '',
  [string]$Out = '',
  [string]$Wsb = '',
  [switch]$FullInstall,
  [switch]$Launch
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
if (-not $Dist) { $Dist = Join-Path $root 'dist' }
if (-not $Out) { $Out = Join-Path $env:TEMP 'nsfz-sandbox-out' }
if (-not $Wsb) { $Wsb = Join-Path $env:TEMP 'nsfz-sandbox.wsb' }

$Dist = (Resolve-Path $Dist).Path
$tests = (Resolve-Path $PSScriptRoot).Path
New-Item -ItemType Directory -Force -Path $Out | Out-Null
$Out = (Resolve-Path $Out).Path

$setup = Join-Path $Dist 'nanshanfangzhi-0.1.0-setup.exe'
if (-not (Test-Path $setup)) {
  throw "找不到安装程序：$setup"
}

function XmlEscape([string]$Value) {
  return [System.Security.SecurityElement]::Escape($Value)
}

$command = 'powershell -NoProfile -ExecutionPolicy Bypass -File C:\tests\sandbox-test.ps1 -OutDir C:\out'
if ($FullInstall) { $command += ' -FullInstall' }

$xml = @"
<Configuration>
  <MappedFolders>
    <MappedFolder>
      <HostFolder>$(XmlEscape $Dist)</HostFolder>
      <SandboxFolder>C:\installer</SandboxFolder>
      <ReadOnly>true</ReadOnly>
    </MappedFolder>
    <MappedFolder>
      <HostFolder>$(XmlEscape $tests)</HostFolder>
      <SandboxFolder>C:\tests</SandboxFolder>
      <ReadOnly>true</ReadOnly>
    </MappedFolder>
    <MappedFolder>
      <HostFolder>$(XmlEscape $Out)</HostFolder>
      <SandboxFolder>C:\out</SandboxFolder>
      <ReadOnly>false</ReadOnly>
    </MappedFolder>
  </MappedFolders>
  <LogonCommand>
    <Command>$(XmlEscape $command)</Command>
  </LogonCommand>
  <Networking>Enable</Networking>
</Configuration>
"@

Set-Content -Path $Wsb -Value $xml -Encoding UTF8
Write-Host "已生成：$Wsb" -ForegroundColor Green
Write-Host "宿主输出目录：$Out"
Write-Host '在 Windows Sandbox（Pro/Enterprise）里双击该 .wsb，或运行：'
Write-Host "  WindowsSandbox.exe `"$Wsb`""

if ($Launch) {
  $sandbox = Get-Command WindowsSandbox.exe -ErrorAction SilentlyContinue
  if ($sandbox) {
    Start-Process -FilePath $sandbox.Source -ArgumentList $Wsb
  } else {
    Write-Warning '当前系统没有 WindowsSandbox.exe；需要 Windows Pro/Enterprise 并启用 Windows Sandbox。'
  }
}
