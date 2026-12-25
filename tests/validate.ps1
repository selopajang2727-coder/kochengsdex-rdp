#Requires -Version 5.1
# Static validation for the Kochengsdex RDP project.
# Run with: powershell -NoProfile -ExecutionPolicy Bypass -File tests/validate.ps1

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$failures = New-Object System.Collections.Generic.List[string]

function Pass($message) {
  Write-Host "[PASS] $message" -ForegroundColor Green
}

function Fail($message) {
  Write-Host "[FAIL] $message" -ForegroundColor Red
  $failures.Add($message)
}

function Assert-True($condition, $message) {
  if ($condition) { Pass $message } else { Fail $message }
}

$setupPath = Join-Path $root "scripts\setup.ps1"
$workflowPath = Join-Path $root ".github\workflows\kochengsdex-rdp.yml"
$wallpaperPath = Join-Path $root "assets\kochengsdex-wallpaper.jpg"
$connectionPath = Join-Path $root "connection.json"
$gitignorePath = Join-Path $root ".gitignore"

# ---------------------------------------------------------------------------
# Script syntax
# ---------------------------------------------------------------------------
foreach ($file in 'scripts/ai/provision.ps1','scripts/blender/install.ps1','agent/setup.ps1') {
  $parseErrors = $null
  [void][System.Management.Automation.Language.Parser]::ParseFile((Join-Path $root $file), [ref]$null, [ref]$parseErrors)
  Assert-True ($parseErrors.Count -eq 0) "$file parses without syntax errors"
}
if (-not (Test-Path $setupPath)) {
  Fail "scripts/setup.ps1 is missing"
  $setupText = ""
} else {
  $tokens = $null
  $parseErrors = $null
  [void][System.Management.Automation.Language.Parser]::ParseFile($setupPath, [ref]$tokens, [ref]$parseErrors)
  Assert-True ($parseErrors.Count -eq 0) "scripts/setup.ps1 parses without syntax errors"
  if ($parseErrors.Count -gt 0) {
    $parseErrors | ForEach-Object { Write-Host "       $($_.Message) at line $($_.Extent.StartLineNumber)" }
  }
  $setupText = Get-Content -Raw $setupPath

  foreach ($required in @(
    "fDenyTSConnections",
    "UserAuthentication",
    "Enable-NetFirewallRule",
    "TermService",
    "PersonalizationCSP",
    "DesktopImageStatus",
    "SystemParametersInfo",
    "Register-ScheduledTask",
    "Get-NetTCPConnection",
    "Get-LocalUser",
    "RandomNumberGenerator",
    "GITHUB_STEP_SUMMARY",
    "connection.json",
    "ConvertTo-Json"
  )) {
    Assert-True ($setupText.Contains($required)) "setup.ps1 keeps the '$required' step"
  }

  $rdpCheckIndex = $setupText.IndexOf("Get-NetTCPConnection")
  $publishIndex = $setupText.IndexOf('$connection = @{')
  $logIndex = $setupText.IndexOf("KOCHENGSDEX RDP - CONNECTION READY")
  Assert-True ($rdpCheckIndex -ge 0 -and $publishIndex -gt $rdpCheckIndex) "connection payload is written only after the RDP readiness check"
  Assert-True ($rdpCheckIndex -ge 0 -and $logIndex -gt $rdpCheckIndex) "connection log is printed only after the RDP readiness check"

  $disabledBlock = [regex]::Match($setupText, '(?s)\$servicesToDisable\s*=\s*@\((.*?)\)').Groups[1].Value
  foreach ($keep in @("TermService", "AudioSrv", "AudioEndpointBuilder", "UmRdpService", "ClipSVC", "LanmanServer", "Dnscache")) {
    Assert-True (-not ($disabledBlock -match [regex]::Escape($keep))) "core service '$keep' is not disabled"
  }

  Assert-True (-not ($setupText -match "Write-Host[^\r\n]*TS_AUTHKEY")) "Tailscale auth key is never echoed to the log"
  Assert-True ($setupText.Contains("RDP_PASSWORD")) "setup.ps1 supports the RDP_PASSWORD secret"
  Assert-True ($setupText.Contains("generatedPassword")) "setup.ps1 can generate a one-time RDP password"

  # Persistent data: panel archive API only. Data pengguna (termasuk
  # session/database/.env) tidak boleh ditulis atau di-commit ke Git.
  foreach ($required in @(
    "Restore-PersistentData",
    "Sync-PersistentData",
    "Receive-PersistentArchive",
    "Send-PersistentArchive",
    "/api/agent3/persistent/archive",
    "Assert-PersistentArchiveSafe"
  )) {
    Assert-True ($setupText.Contains($required)) "persistent storage keeps the '$required' step"
  }
  Assert-True (-not ($setupText -match "PERSISTENT_INCLUDE_SECRETS")) "setup.ps1 no longer filters secrets into Git"
  Assert-True (-not ($setupText.Contains('git add -- $PersistentDirName'))) "setup.ps1 never commits persistent-data to Git"

  # Monitoring sesi tidak boleh mati karena race filesystem saat instalasi
  # berjalan (insiden produksi: Get-ChildItem rekursif di fingerprint).
  foreach ($required in @(
    "Get-PersistentFilesResilient",
    "PersistentFingerprintGood",
    "Request-DepInstallGrace",
    "/api/agent3/deps/grace",
    "WaitForExit(30000)"
  )) {
    Assert-True ($setupText.Contains($required)) "session monitoring keeps the resilient '$required' step"
  }

  # Public VPS Gateway (FRPC) checks: mode is explicit, frpc download is
  # checksum-pinned, tunnel readiness is verified before publishing, and
  # gateway tokens are never echoed to the log.
  foreach ($required in @(
    "CONNECTION_MODE",
    "Start-FrpcTunnel",
    "Stop-FrpcTunnel",
    "FrpcZipSha256",
    "frpc_ready",
    "gateway_tunnel_id"
  )) {
    Assert-True ($setupText.Contains($required)) "gateway mode keeps the '$required' step"
  }
  Assert-True (-not ($setupText -match "Write-Host[^\r\n]*(FRP_TOKEN|GATEWAY_TUNNEL_TOKEN)")) "gateway tokens are never echoed to the log"
  $frpcStartIndex = $setupText.IndexOf("function Start-FrpcTunnel")
  Assert-True ($frpcStartIndex -ge 0 -and $publishIndex -gt $frpcStartIndex) "FRPC tunnel starts before connection details are published"

  # FFmpeg global: build terpin + checksum, PATH mesin permanen,
  # dipasang sebelum Kocheng Runner distart agar proses bot
  # mewarisinya. Pin harus sama dengan konstanta di koch-runner.py.
  foreach ($required in @(
    "function Install-FFmpeg",
    "FfmpegZipSha256",
    "FfmpegZipUrl",
    "Add-FfmpegToMachinePath",
    "Test-FfmpegBinDir",
    "ffmpeg.exe",
    "ffprobe.exe",
    '"Path", "Machine"',
    "ffmpeg_ready"
  )) {
    Assert-True ($setupText.Contains($required)) "global FFmpeg keeps the '$required' step"
  }
  $ffmpegCallIndex = $setupText.IndexOf("Install-FFmpeg | Out-Null")
  $runnerCallIndex = $setupText.IndexOf("`nStart-KochRunner`r`n")
  if ($runnerCallIndex -lt 0) { $runnerCallIndex = $setupText.IndexOf("`nStart-KochRunner`n") }
  Assert-True ($ffmpegCallIndex -ge 0 -and $runnerCallIndex -gt $ffmpegCallIndex) "FFmpeg is installed before Kocheng Runner starts"
  $runnerText = Get-Content -Raw (Join-Path $root "agent\koch-runner.py")
  foreach ($required in @("FFMPEG_VERSION", "FFMPEG_ZIP_SHA256", "FFMPEG_ZIP_URL", "install_ffmpeg_zip", "_ensure_ffmpeg")) {
    Assert-True ($runnerText.Contains($required)) "Koch Runner keeps the FFmpeg self-heal '$required' step"
  }
  foreach ($pin in @($setupText, $runnerText)) {
    Assert-True ($pin.Contains("ffmpeg-9.1-essentials_build.zip")) "FFmpeg pin URL (9.1 essentials) is consistent in setup.ps1 and koch-runner.py"
    Assert-True ($pin.Contains("b9bbbb3acece000cbeec994f856649354e52c773807841e78908374b24d658fd")) "FFmpeg pin SHA256 matches in setup.ps1 and koch-runner.py"
  }
}

# ---------------------------------------------------------------------------
# Workflow
# ---------------------------------------------------------------------------
if (-not (Test-Path $workflowPath)) {
  Fail ".github/workflows/kochengsdex-rdp.yml is missing"
} else {
  $workflowText = Get-Content -Raw $workflowPath
  foreach ($required in @(
    "name: Kochengsdex RDP Session",
    "workflow_dispatch:",
    "contents: write",
    "runs-on: windows-latest",
    "timeout-minutes: 360",
    "actions/checkout@v5",
    "persist-credentials: true",
    "secrets.TS_AUTHKEY",
    "secrets.RDP_USER",
    "secrets.RDP_PASSWORD",
    "secrets.SESSION_MINUTES",
    "secrets.CONNECTION_MODE",
    "secrets.FRP_SERVER_HOST",
    "secrets.FRPC_REMOTE_PORT",
    "secrets.GATEWAY_TUNNEL_TOKEN",
    "secrets.BOT_AGENT_TOKEN",
    "secrets.BOT_AGENT_URL",
    "scripts/setup.ps1"
  )) {
    Assert-True ($workflowText.Contains($required)) "workflow contains '$required'"
  }
  Assert-True (-not ($workflowText -match "PERSISTENT_INCLUDE_SECRETS")) "workflow no longer passes a secret-include flag"
  Assert-True (-not ($workflowText -match "(?m)^\t")) "workflow uses spaces, not tabs"
}

$workflowFiles = Get-ChildItem (Join-Path $root ".github\workflows") -File
$legacyPattern = "pen" + "ny"
Assert-True (-not ($workflowFiles.Name -match $legacyPattern)) "no legacy workflow filename remains"

# ---------------------------------------------------------------------------
# Git ignore: runtime user data and credentials must never be committed
# ---------------------------------------------------------------------------
if (-not (Test-Path $gitignorePath)) {
  Fail ".gitignore is missing"
} else {
  $gitignoreText = Get-Content -Raw $gitignorePath
  foreach ($required in @("persistent-data/", "backups/", "**/.env", "**/*.sqlite", "**/*.db")) {
    Assert-True ($gitignoreText.Contains($required)) ".gitignore excludes '$required'"
  }
}

# ---------------------------------------------------------------------------
# Branding and forbidden content
# ---------------------------------------------------------------------------
$textExtensions = @(".ps1", ".psm1", ".yml", ".yaml", ".md", ".json", ".txt", ".gitignore")
$textFiles = Get-ChildItem $root -Recurse -File | Where-Object {
  $_.FullName -notmatch "\\_extract\\|\\\.git\\|\\node_modules\\" -and
  ($textExtensions -contains $_.Extension -or $_.Name -eq ".gitignore")
}

$leftoverBrand = @()
foreach ($file in $textFiles) {
  if ((Get-Content -Raw $file.FullName) -match $legacyPattern) {
    $leftoverBrand += $file.FullName.Substring($root.Length + 1)
  }
}
Assert-True ($leftoverBrand.Count -eq 0) "legacy branding is fully removed"
if ($leftoverBrand.Count -gt 0) {
  Write-Host "       remaining files: $($leftoverBrand -join ', ')"
}

$secretPattern = "(tskey-[A-Za-z0-9]+|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"
$secretHits = @()
foreach ($file in $textFiles) {
  if ((Get-Content -Raw $file.FullName) -match $secretPattern) {
    $secretHits += $file.FullName.Substring($root.Length + 1)
  }
}
Assert-True ($secretHits.Count -eq 0) "no hard-coded tokens were found"
if ($secretHits.Count -gt 0) {
  Write-Host "       files: $($secretHits -join ', ')"
}

# ---------------------------------------------------------------------------
# Wallpaper
# ---------------------------------------------------------------------------
if (-not (Test-Path $wallpaperPath)) {
  Fail "assets/kochengsdex-wallpaper.jpg is missing"
} else {
  $sizeKb = [math]::Round((Get-Item $wallpaperPath).Length / 1KB, 1)
  if ($IsLinux) {
    # System.Drawing is Windows-only. Read the JPEG dimensions with libmagic on Linux.
    $metadata = & file -b -- $wallpaperPath
    if ($metadata -notmatch '^JPEG image data,.*precision [0-9]+, (\d+)x(\d+),') { throw 'Invalid JPEG metadata' }
    $image = [pscustomobject]@{Width=[int]$Matches[1]; Height=[int]$Matches[2]}
  } else {
    Add-Type -AssemblyName System.Drawing
    $image = [System.Drawing.Image]::FromFile($wallpaperPath)
  }
  try {
    Assert-True ($image.Width -ge 2560 -and $image.Height -ge 1440) "wallpaper is high resolution ($($image.Width)x$($image.Height))"
    Assert-True ($image.Width -gt $image.Height) "wallpaper uses a landscape aspect ratio"
    Assert-True ((Get-Item $wallpaperPath).Length -lt 2MB) "wallpaper stays lightweight ($sizeKb KB)"
  } finally {
    if ($image -is [IDisposable]) { $image.Dispose() }
  }
}

# ---------------------------------------------------------------------------
# Connection payload
# ---------------------------------------------------------------------------
if (-not (Test-Path $connectionPath)) {
  Fail "connection.json is missing"
} else {
  try {
    $connection = Get-Content -Raw $connectionPath | ConvertFrom-Json
    Assert-True ($connection.brand -eq "Kochengsdex") "connection.json carries the Kochengsdex brand"
    Assert-True ($connection.port -ge 1 -and $connection.port -le 65535) "connection.json stores a valid RDP port"
    Assert-True ($connection.PSObject.Properties.Name -contains "ready") "connection.json exposes a readiness flag"
    Assert-True ($connection.PSObject.Properties.Name -contains "username") "connection.json exposes the RDP username"
    Assert-True ($connection.PSObject.Properties.Name -contains "ip") "connection.json exposes the tailnet address"
  } catch {
    Fail "connection.json is not valid JSON: $($_.Exception.Message)"
  }
}

# ---------------------------------------------------------------------------
# Result
# ---------------------------------------------------------------------------
Write-Host ""
if ($failures.Count -eq 0) {
  Write-Host "All Kochengsdex validation checks passed." -ForegroundColor Green
  exit 0
}

Write-Host "$($failures.Count) validation check(s) failed." -ForegroundColor Red
exit 1
