$ErrorActionPreference = 'Stop'

function Find-Command([string]$Name) {
  return Get-Command $Name -ErrorAction SilentlyContinue
}

$python = Find-Command 'python'
if (-not $python) { exit 10 }

try {
  $pyRaw = (& python --version 2>&1 | Out-String).Trim()
  if ($pyRaw -notmatch 'Python\s+(\d+)\.(\d+)') { exit 10 }
  if ([int]$Matches[1] -lt 3 -or ([int]$Matches[1] -eq 3 -and [int]$Matches[2] -lt 12)) { exit 10 }
} catch {
  exit 10
}

$node = Find-Command 'node'
if (-not $node) { exit 20 }

try {
  $nodeRaw = (& node -v 2>&1 | Out-String).Trim()
  if ($nodeRaw -notmatch 'v?(\d+)\.(\d+)') { exit 20 }
  if ([int]$Matches[1] -lt 20 -or ([int]$Matches[1] -eq 20 -and [int]$Matches[2] -lt 19)) { exit 20 }
} catch {
  exit 20
}

if (-not (Find-Command 'ffmpeg')) { exit 30 }
exit 0
