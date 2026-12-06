param(
  [string]$Python = 'python'
)

$ErrorActionPreference = 'Continue'
$root = Split-Path -Parent $PSScriptRoot
$log = Join-Path $root 'install.log'
$Python = $Python.Trim('"')

"start $(Get-Date -Format s) python=$Python" | Set-Content -Path $log -Encoding UTF8
try {
  $output = & (Join-Path $PSScriptRoot 'install.ps1') -Python $Python 2>&1
  $code = $LASTEXITCODE
  $output | Out-File -FilePath $log -Encoding utf8 -Append
} catch {
  "EXCEPTION: $($_.Exception.Message)" | Add-Content -Path $log
  $code = 1
}
"exit=$code" | Add-Content -Path $log
exit $code
