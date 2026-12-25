#Requires -Version 5.1
# Kochengsdex - plain PowerShell, nothing else needed.
# Provisions a lightweight, Remote Desktop ready Windows desktop and publishes
# the connection details only after the session is actually reachable.

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"

$BrandName       = "Kochengsdex"
$RdpPort         = 3389
$DefaultUser     = "Kocheng"
$DefaultMinutes  = 350
# Batas keras job GitHub-hosted adalah timeout-minutes workflow (360).
$MaxMinutes      = 360
$WallpaperTask   = "KochengsdexWallpaper"
$PublicWallpaper = "C:\Users\Public\kochengsdex-wallpaper.jpg"
$WallpaperScript = "C:\Users\Public\kochengsdex-set-wallpaper.ps1"
$WallpaperAsset  = Join-Path $PSScriptRoot "..\assets\kochengsdex-wallpaper.jpg"
# RepoRoot ditentukan dari struktur repository yang sebenarnya — bukan
# tebakan relatif dari lokasi script saja. Urutan:
#  1. $env:GITHUB_WORKSPACE bila berisi scripts/setup.ps1 (layout normal
#     hasil actions/checkout: D:\a\<repo>\<repo>).
#  2. Layout nested template: <root>\rdp\scripts\setup.ps1 -> <root>.
#  3. Fallback lama: satu tingkat di atas folder scripts.
$RepoRoot = $null
$WorkspaceCandidate = [string]$env:GITHUB_WORKSPACE
if ($WorkspaceCandidate -and (Test-Path -LiteralPath (Join-Path $WorkspaceCandidate "scripts/setup.ps1"))) {
  $RepoRoot = (Resolve-Path -LiteralPath $WorkspaceCandidate).Path
}
if (-not $RepoRoot) {
  $ScriptParent = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..")).Path
  if ((Split-Path -Leaf $ScriptParent) -eq "rdp" -and (Test-Path -LiteralPath (Join-Path $ScriptParent "scripts/setup.ps1"))) {
    $NestedRoot = (Resolve-Path -LiteralPath (Join-Path $ScriptParent "..")).Path
    if (Test-Path -LiteralPath (Join-Path $NestedRoot ".github/workflows/kochengsdex-rdp.yml")) {
      $RepoRoot = $NestedRoot
    }
  }
  if (-not $RepoRoot) { $RepoRoot = $ScriptParent }
}
Write-Host "[Kochengsdex] Workspace : $(if ($WorkspaceCandidate) { $WorkspaceCandidate } else { '(GITHUB_WORKSPACE not set)' })"
Write-Host "[Kochengsdex] Script dir: $PSScriptRoot"
Write-Host "[Kochengsdex] Repo root : $RepoRoot"

# Persistent data: runner GitHub Actions bersifat ephemeral. Data kerja
# disimpan sebagai SATU arsip zip di storage panel (BUKAN repository Git)
# lalu diunduh/diunggah lewat API agent yang terautentikasi token sesi.
# Data pribadi, session, database, dan konfigurasi runtime tidak pernah
# masuk commit sehingga GitHub Secret Scanning / push protection tidak
# dapat memblokir sesi, dan data pengguna tidak terekspos di repository.
$PersistentDirName   = "persistent-data"
$PersistentRoot      = Join-Path $RepoRoot $PersistentDirName
$PersistentEnabled   = ($env:PERSISTENT_ENABLED -eq "1")
# Auto Restore terpisah dari snapshot: secret tidak ada (sesi lama)
# berarti perilaku lama (restore bila persistent aktif); "0" eksplisit
# menonaktifkan restore tanpa menghapus/mengubah arsip yang ada.
$PersistentRestoreEnabled = ($env:PERSISTENT_RESTORE_ENABLED -ne "0")
$PersistentMaxMB     = 100
$parsedMaxMB = 0
if ([int]::TryParse($env:PERSISTENT_MAX_MB, [ref]$parsedMaxMB) -and $parsedMaxMB -gt 0) {
  $PersistentMaxMB = [Math]::Min($parsedMaxMB, 1000)
}
$PersistentMaxBytes  = [long]$PersistentMaxMB * 1MB
$PersistentFileMax   = 50MB
$PersistentSyncMin   = 5
$parsedSyncMin = 0
if ([int]::TryParse($env:PERSISTENT_SYNC_MINUTES, [ref]$parsedSyncMin) -and $parsedSyncMin -gt 0) {
  $PersistentSyncMin = [Math]::Min([Math]::Max($parsedSyncMin, 1), 60)
}
$PersistentPanelUrl    = ([string]$env:BOT_AGENT_URL).Trim().TrimEnd("/")
$PersistentAgentToken  = ([string]$env:BOT_AGENT_TOKEN).Trim()
$PersistentApiReady    = (-not [string]::IsNullOrWhiteSpace($PersistentPanelUrl)) -and (-not [string]::IsNullOrWhiteSpace($PersistentAgentToken))
$script:PersistentFingerprint = $null
$script:PersistentFingerprintGood = $null
$script:PersistentLastSync = $null
$script:PersistentRestoredFiles = 0
$script:PersistentRestoredBytes = [long]0
$script:PersistentRestoreStatus = "unknown"

if (-not ("System.IO.Compression.ZipFile" -as [type])) {
  Add-Type -AssemblyName System.IO.Compression.FileSystem -ErrorAction SilentlyContinue
}
if ($PersistentEnabled -and -not $PersistentApiReady) {
  Write-Host "    WARNING: persistent storage is enabled but BOT_AGENT_URL/BOT_AGENT_TOKEN are missing; no panel archive can be restored or saved this session." -ForegroundColor Yellow
}

# Metode koneksi sesi. Nilai selain "gateway" selalu berarti Tailscale
# (perilaku lama), sehingga workflow/skrip lama tetap aman. Nilai
# dinormalisasi (trim + lowercase) agar secret dengan spasi/kapitalisasi
# berbeda tetap terbaca sebagai gateway oleh runner.
$ConnectionModeRaw = ([string]$env:CONNECTION_MODE).Trim().ToLowerInvariant()
$ConnectionMode = if ($ConnectionModeRaw -eq "gateway") { "gateway" } else { "tailscale" }
$GatewayHost = [string]$env:FRP_SERVER_HOST
$GatewayPort = 0
[void][int]::TryParse($env:FRPC_REMOTE_PORT, [ref]$GatewayPort)
$FrpVersion = "0.72.0"
$FrpcZipSha256 = "5197c1b69564089cdc229fc1260a0e25db1e722b1b7db45fe1542c3c43edf9ae"
# FFmpeg global untuk seluruh sesi RDP: build Windows resmi Gyan Doshi
# (essentials) terpin versi + SHA256, dipasang di luar repository dan di
# luar data persisten pengguna sehingga tidak pernah ikut snapshot/backup
# panel dan tidak mengubah source/dependency bot pengguna. Nilai pin ini
# WAJIB sama dengan konstanta FFMPEG_* di agent/koch-runner.py (dijaga
# test test_ffmpeg_pin_matches_runner_constants).
$FfmpegVersion = "9.1"
$FfmpegZipUrl = "https://www.gyan.dev/ffmpeg/builds/packages/ffmpeg-9.1-essentials_build.zip"
$FfmpegZipSha256 = "b9bbbb3acece000cbeec994f856649354e52c773807841e78908374b24d658fd"
$FfmpegInstallDir = "C:\Program Files\Kochengsdex\ffmpeg"
$FfmpegBinDir = Join-Path $FfmpegInstallDir "bin"
$script:FfmpegReady = $false
$script:FfmpegResolvedBinDir = $null
$script:FrpcProcess = $null
$script:FrpcReady = $false
$script:BotAgentProcess = $null
$script:BotAgentStartedAt = $null
$script:BotAgentRestartDelaySec = 5

function Write-Step($message) {
  Write-Host ""
  Write-Host "==> $message" -ForegroundColor Cyan
}

function Write-Ok($message) {
  Write-Host "    $message" -ForegroundColor Green
}

function Write-Skip($message) {
  Write-Host "    $message" -ForegroundColor DarkGray
}

function Push-RepoChanges {
  param([string]$Message)
  Set-Location $RepoRoot
  git config user.name $BrandName
  git config user.email "kochengsdex@users.noreply.github.com"
  git diff --cached --quiet | Out-Null
  if ($LASTEXITCODE -eq 0) {
    Write-Skip "no repository changes to push."
    return $false
  }
  git commit -m $Message | Out-Host
  $pushed = $false
  for ($attempt = 1; $attempt -le 3; $attempt++) {
    git push 2>&1 | ForEach-Object { Write-Host "    $_" }
    if ($LASTEXITCODE -eq 0) { $pushed = $true; break }
    Start-Sleep -Seconds (5 * $attempt)
    git pull --rebase --autostash 2>&1 | ForEach-Object { Write-Host "    $_" }
  }
  return $pushed
}

function Get-PersistentSources {
  # Semua folder profil penting pengguna ikut tersimpan — termasuk Downloads
  # (folder yang paling sering dipakai menyimpan file hasil unduhan/kerja).
  return @(
    @{ Name = "kochengsdex-data"; Path = "C:\KochengsdexData" },
    @{ Name = "desktop"; Path = "C:\Users\$user\Desktop" },
    @{ Name = "documents"; Path = "C:\Users\$user\Documents" },
    @{ Name = "downloads"; Path = "C:\Users\$user\Downloads" },
    @{ Name = "pictures"; Path = "C:\Users\$user\Pictures" },
    @{ Name = "music"; Path = "C:\Users\$user\Music" },
    @{ Name = "videos"; Path = "C:\Users\$user\Videos" }
  )
}

function Get-PersistentFilesResilient {
  param([string]$Path, [string[]]$ExtraSkipDirs = @(), [switch]$RequireBot)
  # Walk filesystem dengan .NET: setiap direktori dibaca dalam try/catch
  # tersendiri sehingga file/direktori yang hilang di tengah jalan (npm
  # sedang menulis node_modules, bot menulis sesi) hanya dilewati siklus
  # ini — tidak pernah membunuh script yang berjalan. Folder regenerable
  # dilewati SAAT WALK (bukan setelah enumerasi), sehingga pemindaian
  # tidak lagi menelusuri puluhan ribu file node_modules setiap 15 detik
  # dan permukaan race-nya hilang bersamaan dengan biaya IO-nya.
  $results = New-Object System.Collections.Generic.List[object]
  $stack = New-Object System.Collections.Generic.Stack[string]
  try {
    if (-not (Test-Path -LiteralPath $Path)) { return $results }
  } catch { return $results }
  $stack.Push($Path)
  while ($stack.Count -gt 0) {
    $dir = $stack.Pop()
    $files = @()
    $strictFolder = $RequireBot -and ($dir -eq $Path -or $dir -match '[\\/]bot-(project|state)([\\/]|$)')
    try { $files = [System.IO.Directory]::GetFiles($dir) } catch { if ($strictFolder) { throw }; $files = @() }
    foreach ($entry in $files) {
      try { $results.Add([System.IO.FileInfo]::new($entry)) } catch { if ($strictFolder) { throw } }
    }
    $subdirs = @()
    try { $subdirs = [System.IO.Directory]::GetDirectories($dir) } catch { if ($strictFolder) { throw }; $subdirs = @() }
    foreach ($sub in $subdirs) {
      $name = [System.IO.Path]::GetFileName($sub)
      if ($name -in @("node_modules", ".venv", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".git")) { continue }
      # Folder staging restore dependency (.venv.restore-*/.node_modules.old-*
      # dst.) sedang dibuat/dipindah/dihapus runner: jangan dibaca snapshot
      # maupun fingerprint — file di dalamnya tidak stabil dan bukan
      # workspace aktif. Folder final (.venv/node_modules) tetap dicakup
      # sesuai aturan di atas.
      if ($name -like ".venv.restore-*" -or $name -like ".venv.tmp-*" -or $name -like ".venv.old-*" -or $name -like ".node_modules.restore-*" -or $name -like ".node_modules.tmp-*" -or $name -like ".node_modules.old-*") { continue }
      # Folder staging deploy runner (mis. bot-project.staging-<pid>) adalah
      # salinan sementara saat swap workspace: sisa proses yang mati tidak
      # boleh ikut snapshot (arsip menggelembung & file basi menumpuk).
      if ($name -like "*.staging-*") { continue }
      if ($ExtraSkipDirs -contains $name) { continue }
      try {
        if (([System.IO.File]::GetAttributes($sub) -band [IO.FileAttributes]::ReparsePoint) -ne 0) { continue }
      } catch { continue }
      $stack.Push($sub)
    }
  }
  return $results
}

function Get-PersistentFingerprint {
  # Sidik jari isi folder sumber (jumlah file + waktu tulis terbaru) untuk
  # mendeteksi perubahan hampir real-time tanpa FileSystemWatcher: loop
  # utama memeriksa ini setiap 15 detik dan menyinkronkan segera setelah
  # perubahan terdeteksi, jauh sebelum sesi dihentikan manual.
  # Kegagalan pemindaian (race dengan proses yang menulis file) TIDAK
  # boleh menghentikan sesi: kembalikan sidik terakhir yang baik sehingga
  # loop menganggap tidak berubah siklus ini dan sinkron berkala tetap
  # berjalan. Insiden produksi 2026-12-12: error Get-ChildItem rekursif
  # di fungsi ini (tanpa pelindung) mematikan seluruh sesi + instalasi.
  try {
    $count = 0
    $latestTicks = [long]0
    foreach ($source in (Get-PersistentSources)) {
      # npm-cache & browser-cache dikecualikan dari fingerprint: keduanya
      # berubah setiap detik selama instalasi berjalan (unduh tarball /
      # browser binary). Tanpa pengecualian ini loop sesi akan memicu
      # snapshot (salin+zip+unggah) berulang-ulang di tengah instalasi dan
      # memperlambatnya secara nyata. Cache tetap ikut snapshot
      # berkala/final (lihat Sync-PersistentData).
      foreach ($file in (Get-PersistentFilesResilient -Path $source.Path -ExtraSkipDirs @("npm-cache", "browser-cache", "pip-cache"))) {
        try {
          if ($file.Attributes -band [IO.FileAttributes]::ReparsePoint) { continue }
          $count++
          if ($file.LastWriteTimeUtc.Ticks -gt $latestTicks) { $latestTicks = $file.LastWriteTimeUtc.Ticks }
          if ($count -gt 50000) { break }
        } catch { continue }
      }
      if ($count -gt 50000) { break }
    }
    $fingerprint = "$count|$latestTicks"
    $script:PersistentFingerprintGood = $fingerprint
    return $fingerprint
  } catch {
    if ($script:PersistentFingerprintGood) { return [string]$script:PersistentFingerprintGood }
    return "0|0"
  }
}

function Get-PersistentTempRoot {
  if (-not [string]::IsNullOrWhiteSpace($env:RUNNER_TEMP)) { return $env:RUNNER_TEMP }
  if (-not [string]::IsNullOrWhiteSpace($env:TEMP)) { return $env:TEMP }
  return [System.IO.Path]::GetTempPath()
}

function Get-PersistentApiHeaders {
  $headers = @{
    "X-Agent-Token"       = $PersistentAgentToken
    "X-Agent-Instance-Id" = [string]$env:GITHUB_RUN_ID
  }
  # Snapshot parsial (hanya state bot) digabung panel ke arsip lama, bukan
  # menggantikannya — profil pengguna di luar bot-project tidak ikut terhapus.
  if ($script:PersistentMergeMode) { $headers["X-Archive-Mode"] = "merge" }
  return $headers
}

function Get-HttpStatusCode {
  param($ErrorRecord)
  try {
    $response = $ErrorRecord.Exception.Response
    if ($null -ne $response -and $null -ne $response.StatusCode) {
      return [int]$response.StatusCode
    }
  } catch { }
  return 0
}

function Receive-PersistentArchive {
  param([string]$Destination)
  $uri = $PersistentPanelUrl + "/api/agent3/persistent/archive"
  try {
    $response = Invoke-WebRequest -Uri $uri -Headers (Get-PersistentApiHeaders) -OutFile $Destination `
      -TimeoutSec 600 -UseBasicParsing -PassThru -ErrorAction Stop
    $expected = [string]($response.Headers['X-Archive-SHA256'] | Select-Object -First 1)
    if ($expected -and (Get-FileHash -LiteralPath $Destination -Algorithm SHA256).Hash -ine $expected) {
      throw 'Checksum arsip sesi hasil unduh tidak cocok.'
    }
    return $true
  } catch {
    $code = Get-HttpStatusCode $_
    if ($code -eq 404) { return $false }
    throw
  }
}

function Send-PersistentArchive {
  param([string]$SourcePath)
  $uri = $PersistentPanelUrl + "/api/agent3/persistent/archive"
  return Invoke-RestMethod -Method Post -Uri $uri -Headers (Get-PersistentApiHeaders) `
    -InFile $SourcePath -ContentType "application/zip" -TimeoutSec 600 -ErrorAction Stop
}

function Assert-PersistentArchiveSafe {
  param([string]$ZipPath)
  $archive = $null
  try {
    $archive = [System.IO.Compression.ZipFile]::OpenRead($ZipPath)
    $count = 0
    foreach ($entry in $archive.Entries) {
      $name = ([string]$entry.FullName).Replace("\", "/")
      if ([string]::IsNullOrWhiteSpace($name) -or $name.EndsWith("/")) { continue }
      if ($name.StartsWith("/") -or $name -match "^[A-Za-z]:") {
        throw "archive contains an absolute path: $name"
      }
      $segments = @($name.Split("/") | Where-Object { $_ -ne "" -and $_ -ne "." })
      if ($segments -contains "..") { throw "archive contains a traversal path: $name" }
      if (-not $name.StartsWith($PersistentDirName + "/")) {
        throw "archive entry is outside $PersistentDirName/: $name"
      }
      $count++
    }
    if ($count -eq 0) { throw "archive contains no files" }
    return $count
  } finally {
    if ($archive) { $archive.Dispose() }
  }
}

function Test-PersistentRegenerable {
  param([string]$Relative)
  $segments = $Relative -split "\\"
  foreach ($segment in $segments) {
    if ($segment -in @("node_modules", ".venv")) { return $true }
  }
  return $false
}

function Test-PersistentImportant {
  param([string]$SourceName, [string]$Relative)
  # Tier 1: state runtime bot (sesi/auth/db di dalam bot-project) tidak
  # boleh kalah dari file biasa hanya karena ukurannya lebih besar.
  # Salinan project bot di panel tetap sumber kebenaran kode; yang
  # benar-benar hilang bila tidak tersnapshot adalah state ini.
  if ($SourceName -eq "kochengsdex-data" -and $Relative -like "bot-project\*") {
    $segments = ($Relative -split "\\") | ForEach-Object { $_.ToLowerInvariant() }
    foreach ($segment in $segments) {
      if ($segment -in @(".wwebjs_auth", ".wwebjs_store", "auth_info", "auth_info_baileys", "session", "sessions", ".session", ".sessions", "auth", ".auth", "auth_state", "auth-state", "credentials", ".credentials", "creds", "state", ".state")) { return $true }
    }
    $leaf = $segments[-1]
    if ($leaf -eq "creds.json") { return $true }
    # File pendamping WAL/SHM ikut penting: transaksi terbaru SQLite WAL
    # bisa hanya ada di -wal sampai checkpoint.
    if ($Relative -match '(?i)\.(db|sqlite|sqlite3)(-wal|-shm|-journal)?$') { return $true }
    return $false
  }
  if ($Relative -match '(?i)\.(db|sqlite|sqlite3)(-wal|-shm|-journal)?$') { return $true }
  return $false
}

function Checkpoint-SqliteDbs {
  param([object[]]$Candidates)
  # Lipat WAL ke file .db utama sebelum snapshot disalin: menyalin .db dan
  # -wal pada momen berbeda dapat menghasilkan pasangan yang tidak cocok,
  # dan SQLite lalu membuang WAL — data terakhir (mis. registrasi user)
  # hilang walau snapshot "berhasil". Checkpoint TRUNCATE bersifat aman
  # terhadap pembaca/penulis lain (menunggu sebentar bila ada transaksi).
  $python = $null
  $pythonArgs = @()
  $pythonCmd = Get-Command python -ErrorAction SilentlyContinue
  if ($pythonCmd) { $python = $pythonCmd.Source }
  if (-not $python) {
    $pyCmd = Get-Command py -ErrorAction SilentlyContinue
    if ($pyCmd) { $python = $pyCmd.Source; $pythonArgs = @("-3") }
  }
  if (-not $python) {
    Write-Host "    WARNING: python tidak ditemukan untuk checkpoint SQLite; snapshot database dapat kehilangan data WAL terakhir." -ForegroundColor Yellow
    return
  }
  foreach ($candidate in $Candidates) {
    if ($candidate.FullName -notmatch '(?i)\.(db|sqlite|sqlite3)$') { continue }
    if (-not (Test-Path -LiteralPath ($candidate.FullName + "-wal"))) { continue }
    try {
      & $python @pythonArgs -c "import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); c.execute('PRAGMA wal_checkpoint(TRUNCATE)'); c.close()" $candidate.FullName 2>$null | Out-Null
      Write-Host "    checkpoint SQLite: $($candidate.Source)/$($candidate.Relative)"
    } catch {
      Write-Host "    WARNING: checkpoint SQLite gagal untuk $($candidate.Source)/$($candidate.Relative): $($_.Exception.Message)" -ForegroundColor Yellow
    }
  }
}

function Test-DepInstallActive {
  # True bila KochRunner melaporkan instalasi dependency masih aktif
  # (status lokal deps-status.json baru saja diperbarui). Dipakai untuk
  # tidak menyalin npm-cache yang sedang ditulis npm pada snapshot
  # tengah-instalasi — cache ikut snapshot final setelah runner berhenti.
  $statusPath = "C:\ProgramData\Kochengsdex\bot-agent\deps-status.json"
  if (-not (Test-Path -LiteralPath $statusPath)) { return $false }
  try {
    $deps = Get-Content -LiteralPath $statusPath -Raw -ErrorAction Stop | ConvertFrom-Json
    if ($deps.status -notin @("preparing", "installing", "validating")) { return $false }
    $updated = [datetimeoffset]::Parse([string]$deps.updated_at)
    return ((([datetimeoffset]::UtcNow) - $updated).TotalSeconds -le 180)
  } catch { return $false }
}

function Sync-PersistentData {
  if (-not $PersistentApiReady) { return }
  # Toggle persistent profil TIDAK boleh mematikan backup database/session
  # bot: saat toggle mati, snapshot hanya berisi state runtime bot-project
  # dan digabung (merge) ke arsip panel yang ada.
  $botOnly = -not $PersistentEnabled
  $script:PersistentMergeMode = $botOnly
  try {
    Write-Step "Saving persistent data to panel storage"
    $depsActive = Test-DepInstallActive
    $candidates = New-Object System.Collections.Generic.List[object]
    $anySourceExists = $false
    foreach ($source in (Get-PersistentSources)) {
      if (-not (Test-Path -LiteralPath $source.Path)) { continue }
      $anySourceExists = $true
      foreach ($file in (Get-PersistentFilesResilient -Path $source.Path -RequireBot:($source.Name -eq 'kochengsdex-data'))) {
        try {
          if ($null -eq $file) { continue }
          if ($file.Attributes -band [IO.FileAttributes]::ReparsePoint) { continue }
          $relative = $file.FullName.Substring($source.Path.Length).TrimStart("\")
          if (Test-PersistentRegenerable $relative) { continue }
          # Mode bot-only tetap mencakup SELURUH subtree bot-project (bukan
          # hanya file yang dikenali "penting"): file hasil generate bot,
          # JSON/TXT/log baru, dan file lain di project harus ikut arsip sesi
          # yang sama dengan database — bukan hanya yang cocok pola nama.
          # Tier penting tetap didahulukan saat batas ukuran tercapai.
          if ($botOnly -and -not ($source.Name -eq "kochengsdex-data" -and ($relative -like "bot-project\*" -or $relative -like "bot-state\*"))) { continue }
          # Saat instalasi berjalan, npm-cache sedang ditulis npm: salin di
          # tengah jalan berisiko mengambil file setengah tertulis dan
          # menghabiskan IO untuk zip besar. Cache ikut snapshot setelah
          # instalasi selesai / sesi berakhir (runner sudah berhenti).
          if ($depsActive -and $source.Name -eq "kochengsdex-data" -and ($relative -like "npm-cache\*" -or $relative -like "browser-cache\*" -or $relative -like "pip-cache\*")) { continue }
          $isBotFile = ($source.Name -eq 'kochengsdex-data' -and ($relative -like 'bot-project\*' -or $relative -like 'bot-state\*'))
          if ($isBotFile -and $relative -match '\.tmp-(upload|extract|stage|delta|editor)$') { continue }
          $candidates.Add([PSCustomObject]@{
            FullName = $file.FullName; Length = [long]$file.Length
            Source = $source.Name; Relative = $relative
            Important = ($isBotFile -or (Test-PersistentImportant $source.Name $relative))
            Bot = $isBotFile
          })
        } catch {
          if ($source.Name -eq 'kochengsdex-data' -and $file.FullName -match '[\\/]bot-(project|state)[\\/]') {
            throw 'Metadata file project tidak terbaca; upload ditunda.'
          }
          continue
        }
      }
    }
    # Direktori sesi universal: folder apa pun yang berisi creds.json
    # adalah direktori auth Baileys (nama bebas sesuai script pengguna,
    # mis. KafSessions) — seluruh isinya tier-1 agar file kunci
    # pendamping (app-state-sync-key/pre-key/dst.) tidak pernah kalah
    # dari file biasa saat batas ukuran/jumlah menekan snapshot.
    $credsDirSet = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::OrdinalIgnoreCase)
    foreach ($candidate in $candidates) {
      $leafName = [System.IO.Path]::GetFileName($candidate.Relative)
      if ($leafName -ieq "creds.json") {
        $parentDir = [System.IO.Path]::GetDirectoryName($candidate.Relative)
        if ($parentDir) { [void]$credsDirSet.Add("$($candidate.Source)|$parentDir") }
      }
    }
    if ($credsDirSet.Count -gt 0) {
      foreach ($candidate in $candidates) {
        if ($candidate.Important) { continue }
        $probe = "$($candidate.Source)|$([System.IO.Path]::GetDirectoryName($candidate.Relative))"
        while ($true) {
          if ($credsDirSet.Contains($probe)) { $candidate.Important = $true; break }
          $cut = $probe.LastIndexOf("\")
          $srcCut = $probe.IndexOf("|")
          if ($cut -le $srcCut) { break }
          $probe = $probe.Substring(0, $cut)
        }
      }
    }
    if (-not $anySourceExists) {
      Write-Host "    WARNING: persistent snapshot SKIPPED - no persistent source folders exist (sources under C:\KochengsdexData and the user profiles). Existing panel archive is left untouched." -ForegroundColor Yellow
      return
    }
    # Seleksi berprioritas tier: penting (tier 1) selalu lebih dulu;
    # di dalam tier urut terkecil->terbesar sampai batas total. File yang
    # dilewati karena batas dilaporkan dengan nama + alasannya, terutama
    # file penting - tidak ada yang dilewati diam-diam.
    $selected = @()
    $total = [long]0
    $skippedCapImportant = New-Object System.Collections.Generic.List[string]
    $skippedBigImportant = New-Object System.Collections.Generic.List[string]
    $skippedCapOther = 0
    $skippedCapOtherBytes = [long]0
    $skippedBigOther = 0
    # Tier: 1) penting (sesi/db), 2) npm-cache (percepatan instalasi
    # berikutnya — hanya terisi setelah instalasi selesai), 3) sisanya.
    # Urutan ini mencegah file media besar menghabiskan kuota snapshot
    # sebelum cache yang kecil-kecil namun menentukan kecepatan instalasi.
    $ordered = @($candidates | Where-Object { $_.Important } | Sort-Object Length) + @($candidates | Where-Object { -not $_.Important -and $_.Source -eq "kochengsdex-data" -and ($_.Relative -like "npm-cache\*" -or $_.Relative -like "browser-cache\*" -or $_.Relative -like "pip-cache\*") } | Sort-Object Length) + @($candidates | Where-Object { -not $_.Important -and -not ($_.Source -eq "kochengsdex-data" -and ($_.Relative -like "npm-cache\*" -or $_.Relative -like "browser-cache\*" -or $_.Relative -like "pip-cache\*")) } | Sort-Object Length)
    foreach ($candidate in $ordered) {
      $label = "$($candidate.Source)/$($candidate.Relative)"
      if ($candidate.Length -gt $PersistentFileMax) {
        if ($candidate.Important) { $skippedBigImportant.Add($label) } else { $skippedBigOther++ }
        continue
      }
      if ($total + $candidate.Length -gt $PersistentMaxBytes) {
        if ($candidate.Important) { $skippedCapImportant.Add($label) } else { $skippedCapOther++; $skippedCapOtherBytes += $candidate.Length }
        continue
      }
      # Cap jumlah file: panel menolak snapshot utuh bila melebihi batas
      # jumlah file-nya — penolakan itu membuat SELURUH snapshot (termasuk
      # file session) tidak pernah naik. Urutan tier menempatkan file
      # penting (session/db) PALING DEPAN, jadi cap berhenti pada file
      # biasa; file penting tidak pernah dikorbankan oleh cap jumlah ini
      # selama jumlah gabungan belum mencapai batas panel.
      if ($selected.Count -ge 45000 -and -not $candidate.Important) {
        $skippedCapOther++
        $skippedCapOtherBytes += $candidate.Length
        continue
      }
      $selected += $candidate
      $total += $candidate.Length
    }
    if ($skippedCapImportant.Count -or $skippedBigImportant.Count) {
      throw 'Snapshot tidak lengkap: batas ukuran tidak cukup untuk seluruh project/database.'
    }
    if ($selected.Count -eq 0) {
      Write-Host "    WARNING: persistent snapshot dilewati - tidak ada file terpilih; arsip panel sebelumnya dibiarkan utuh." -ForegroundColor Yellow
      return
    }
    # Staging + zip dilakukan di folder temp runner, BUKAN di repository,
    # agar tidak pernah ada file data pengguna yang ikut ter-commit.
    $tempRoot = Get-PersistentTempRoot
    $stagingParent = Join-Path $tempRoot "persistent-stage-$PID"
    $stagingRoot = Join-Path $stagingParent $PersistentDirName
    $zipPath = Join-Path $tempRoot "persistent-upload-$PID.zip"
    if (Test-Path -LiteralPath $stagingParent) { Remove-Item -Path $stagingParent -Recurse -Force -ErrorAction SilentlyContinue }
    if (Test-Path -LiteralPath $zipPath) { Remove-Item -Path $zipPath -Force -ErrorAction SilentlyContinue }
    New-Item -ItemType Directory -Path $stagingRoot -Force | Out-Null
    # Snapshot database yang konsisten via SQLite Online Backup API: bot
    # tetap menulis ke DB live sementara API menyalin halaman terkonfirmasi
    # (termasuk isi WAL yang sudah commit) ke file snapshot. Menyalin file
    # .db dan -wal secara terpisah di tengah transaksi dapat menghasilkan
    # pasangan tidak cocok yang dibuang SQLite saat restore — transaksi
    # terakhir hilang walau snapshot tampak berhasil. Sidecar -wal/-shm
    # untuk database yang berhasil disnapshot TIDAK ikut disalin (isinya
    # sudah terlipat ke snapshot). Kegagalan membatalkan snapshot ini.
    $dbSnapshotted = @{}
    $dbCandidates = @($selected | Where-Object { $_.Bot -or $_.FullName -match '(?i)\.(db|db3|sqlite|sqlite3)(-wal|-shm|-journal)?$' })
    if ($dbCandidates.Count -gt 0) {
      $snapScript = "import runpy,sys; runpy.run_path(sys.argv[1])['_stage_databases'](*sys.argv[2:])"
      $snapPython = $null; $snapPythonArgs = @()
      $snapCmd = Get-Command python -ErrorAction SilentlyContinue
      if ($snapCmd) { $snapPython = $snapCmd.Source } else {
        $snapPy = Get-Command py -ErrorAction SilentlyContinue
        if ($snapPy) { $snapPython = $snapPy.Source; $snapPythonArgs = @("-3") }
      }
      $spec = Join-Path $stagingParent 'snapshot-input.json'
      $report = Join-Path $stagingParent 'snapshot-result.json'
      try {
        if (-not $snapPython) { throw 'SQLite Online Backup memerlukan Python.' }
        $helper = Join-Path $PSScriptRoot '..\agent\koch-runner.py'
        ConvertTo-Json -InputObject $dbCandidates -Compress | Set-Content -LiteralPath $spec -Encoding UTF8
        & $snapPython @snapPythonArgs -I -c $snapScript $helper $spec $stagingRoot $report 2>$null | Out-Null
        if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $report)) { throw 'Snapshot SQLite atau integrity_check gagal.' }
        $indices = Get-Content -LiteralPath $report -Raw | ConvertFrom-Json
        foreach ($index in $indices) { $dbSnapshotted[$dbCandidates[$index].FullName.ToLowerInvariant()] = $true }
      } catch {
        Remove-Item -LiteralPath $stagingParent -Recurse -Force -ErrorAction SilentlyContinue
        throw
      } finally {
        Remove-Item -LiteralPath $spec,$report -Force -ErrorAction SilentlyContinue
      }
    }
    $copyFailures = New-Object System.Collections.Generic.List[string]
    foreach ($item in $selected) {
      $destination = Join-Path (Join-Path $stagingRoot $item.Source) $item.Relative
      if ($dbSnapshotted.ContainsKey($item.FullName.ToLowerInvariant())) { continue }
      $folder = Split-Path -Parent $destination
      # Copy per-file dengan retry singkat: file session/DB yang sedang
      # ditulis bot sesaat terkunci — itu tidak boleh membatalkan SELURUH
      # snapshot (penyebab arsip sesi membeku hanya berisi creds.json lama
      # sementara file kunci Baileys tidak pernah tersalin). File yang
      # tetap gagal dilewati putaran ini dan dicoba snapshot berikutnya
      # (perubahan terdeteksi / berkala 5 menit), snapshot lain tetap naik.
      $copied = $false
      $lastCopyError = $null
      $isSessionFile = ($item.Relative -match '(?i)(^|\\)(session|sessions|auth|auth_info[^\\]*|auth_state|auth-state|credentials|creds|\.wwebjs_auth[^\\]*|\.session|\.auth)(\\|$)' -or $item.Relative -match '(?i)creds\.json$' -or $item.Relative -match '(?i)(app-state-sync-key|pre-key|sender-key|session-key)')
      $maxCopyAttempts = if ($isSessionFile) { 10 } else { 3 }
      for ($copyAttempt = 1; $copyAttempt -le $maxCopyAttempts -and -not $copied; $copyAttempt++) {
        try {
          if (-not (Test-Path -LiteralPath $folder)) { New-Item -ItemType Directory -Path $folder -Force | Out-Null }
          Copy-Item -LiteralPath $item.FullName -Destination $destination -Force -ErrorAction Stop
          if ($item.Bot -and (Get-FileHash -LiteralPath $item.FullName -Algorithm SHA256 -ErrorAction Stop).Hash -ne (Get-FileHash -LiteralPath $destination -Algorithm SHA256 -ErrorAction Stop).Hash) { throw 'File berubah saat disalin.' }
          $copied = $true
        } catch {
          $lastCopyError = $_.Exception.Message
          if ($copyAttempt -lt $maxCopyAttempts) { Start-Sleep -Milliseconds 300 }
        }
      }
      if (-not $copied -and $isSessionFile -and -not $item.Bot) {
        # File session Baileys sering terkunci sesaat saat bot menulis kunci.
        # Baca dengan FileShare.ReadWrite agar salinan tetap bisa diambil
        # tanpa menunggu bot berhenti; panel melindungi creds.json dari
        # salinan rusak, dan kunci yang robek akan di-regenerate Baileys.
        try {
          if (-not (Test-Path -LiteralPath $folder)) { New-Item -ItemType Directory -Path $folder -Force | Out-Null }
          $srcStream = [System.IO.File]::Open($item.FullName, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
          try {
            $dstStream = [System.IO.File]::Create($destination)
            try { $srcStream.CopyTo($dstStream) } finally { $dstStream.Dispose() }
          } finally { $srcStream.Dispose() }
          $copied = (Test-Path -LiteralPath $destination) -and ((Get-Item -LiteralPath $destination).Length -eq $item.Length)
          if ($copied) {
            Write-Host "    snapshot session via shared-read: $($item.Source)/$($item.Relative)"
          } else {
            $lastCopyError = "shared-read produced incomplete file"
            Remove-Item -LiteralPath $destination -Force -ErrorAction SilentlyContinue
          }
        } catch {
          $lastCopyError = $_.Exception.Message
        }
      }
      if (-not $copied -and $item.Bot) {
        Remove-Item -LiteralPath $stagingParent -Recurse -Force -ErrorAction SilentlyContinue
        throw 'Ada file bot terkunci atau berubah; snapshot sebelumnya tetap dipertahankan.'
      }
      if (-not $copied) {
        $copyFailures.Add("$($item.Source)/$($item.Relative): $lastCopyError")
      }
    }
    if ($copyFailures.Count -gt 0) {
      $copiedCount = $selected.Count - $copyFailures.Count
      Write-Host "    WARNING: persistent snapshot PARTIAL: $($copyFailures.Count) file(s) skipped this round (locked/changing); $copiedCount file(s) still upload. Skipped files will be retried on the next sync:" -ForegroundColor Yellow
      foreach ($failure in ($copyFailures | Select-Object -First 20)) { Write-Host "      - $failure" -ForegroundColor Yellow }
      if ($copyFailures.Count -gt 20) { Write-Host "      ... and $($copyFailures.Count - 20) more" -ForegroundColor Yellow }
      if ($copiedCount -le 0) {
        Remove-Item -Path $stagingParent -Recurse -Force -ErrorAction SilentlyContinue
        Write-Host "    WARNING: persistent snapshot FAILED - no files copied; existing panel archive left untouched." -ForegroundColor Yellow
        return
      }
    }
    # Tegakkan batas ukuran pada isi staging AKTUAL: file bot dapat tumbuh
    # antara seleksi dan penyalinan, sehingga zip yang dikirim panel tolak
    # (400) berulang-ulang dan TIDAK ADA snapshot yang naik — termasuk
    # session. Pangkas file terbesar berprioritas rendah (bukan session/
    # database/creds/kunci) sampai total staging di bawah batas.
    try {
      $stagedFiles = @(Get-ChildItem -LiteralPath $stagingRoot -Recurse -File -Force -ErrorAction Stop)
      $stagedTotal = [long](($stagedFiles | Measure-Object -Property Length -Sum).Sum)
      while ($stagedTotal -gt $PersistentMaxBytes) {
        $victim = $stagedFiles |
          Where-Object {
            if ($_.FullName -like '*\kochengsdex-data\bot-project\*' -or $_.FullName -like '*\kochengsdex-data\bot-state\*') { return $false }
            $relLower = $_.FullName.ToLowerInvariant()
            -not ($relLower -match '\\(session|sessions|auth|auth_info[^\\]*|credentials|creds|\.wwebjs_auth[^\\]*)(\\|$)' -or $relLower -match 'creds\.json$' -or $relLower -match '(app-state-sync-key|pre-key|sender-key|session-key)' -or $relLower -match '\.(db|sqlite|sqlite3)(-wal|-shm|-journal)?$')
          } |
          Sort-Object Length -Descending |
          Select-Object -First 1
        if (-not $victim) { break }
        Write-Host "    snapshot trim: buang file besar berprioritas rendah $($victim.FullName.Substring($stagingRoot.Length)) ($([Math]::Round($victim.Length / 1MB, 2)) MB) agar muat batas panel" -ForegroundColor Yellow
        $stagedTotal -= [long]$victim.Length
        Remove-Item -LiteralPath $victim.FullName -Force -ErrorAction Stop
        $stagedFiles = @($stagedFiles | Where-Object { $_.FullName -ne $victim.FullName })
      }
      if ($stagedTotal -gt $PersistentMaxBytes) {
        Write-Host "    WARNING: persistent snapshot terlalu besar setelah trim ($([Math]::Round($stagedTotal / 1MB, 2)) MB > batas panel); snapshot sesi penting tetap dikirim sebagian? dibatalkan agar tidak ditolak panel." -ForegroundColor Yellow
        # Tetap kirim apa adanya bila hanya file penting yang tersisa:
        # panel akan menolak dengan alasan jelas di log, bukan distorsi.
      }
    } catch {
      Write-Host "    WARNING: trim staging snapshot gagal: $($_.Exception.Message)" -ForegroundColor Yellow
    }
    try {
      [System.IO.Compression.ZipFile]::CreateFromDirectory(
        $stagingParent,
        $zipPath,
        [System.IO.Compression.CompressionLevel]::Optimal,
        $false
      )
      $zipBytes = [long](Get-Item -LiteralPath $zipPath).Length
      if ($zipBytes -gt ($PersistentMaxBytes + 4MB)) {
        throw "compressed archive is $([Math]::Round($zipBytes / 1MB, 2)) MB, above the panel limit"
      }
      $result = Send-PersistentArchive -SourcePath $zipPath
      if (-not $result -or -not $result.ok) {
        throw "panel rejected the persistent archive"
      }
    } catch {
      Write-Host "    WARNING: persistent snapshot upload failed; previous panel archive was left untouched: $($_.Exception.Message)" -ForegroundColor Yellow
      return
    } finally {
      Remove-Item -Path $stagingParent -Recurse -Force -ErrorAction SilentlyContinue
      Remove-Item -Path $zipPath -Force -ErrorAction SilentlyContinue
    }
    # Snapshot lama di repository (jika ada dari versi sebelumnya) tidak
    # dipakai lagi dan dihapus dari working tree agar tidak ikut ter-commit.
    if (Test-Path -LiteralPath $PersistentRoot) {
      Remove-Item -Path $PersistentRoot -Recurse -Force -ErrorAction SilentlyContinue
    }
    if ($result.cloud -and -not $result.cloud.ok) {
      Write-Host "    WARNING: persistent snapshot tersimpan lokal di panel tetapi sinkronisasi COS gagal: $($result.cloud.error)" -ForegroundColor Yellow
    }
    Write-Ok "persistent snapshot uploaded: $($selected.Count) file(s), $([Math]::Round($total / 1MB, 2)) MB (limit $PersistentMaxMB MB)"
    foreach ($label in $skippedBigImportant) {
      Write-Host "    WARNING: important file NOT saved (larger than the $($PersistentFileMax / 1MB) MB per-file limit): $label" -ForegroundColor Yellow
    }
    foreach ($label in $skippedCapImportant) {
      Write-Host "    WARNING: important file NOT saved (snapshot size limit $PersistentMaxMB MB reached): $label" -ForegroundColor Yellow
    }
    if ($skippedCapOther -gt 0 -or $skippedBigOther -gt 0) {
      Write-Host "    WARNING: snapshot incomplete - skipped $skippedCapOther ordinary file(s) ($([Math]::Round($skippedCapOtherBytes / 1MB, 2)) MB) over the total limit and $skippedBigOther oversized file(s). Raise PERSISTENT_MAX_MB if these files matter." -ForegroundColor Yellow
    }
    $script:PersistentFingerprint = Get-PersistentFingerprint
    $script:PersistentLastSync = Get-Date
  } catch {
    Write-Host "    WARNING: persistent snapshot failed and was skipped: $($_.Exception.Message)" -ForegroundColor Yellow
  }
}

function Test-TcpConnect {
  param([string]$HostName, [int]$Port, [int]$TimeoutMs = 5000)
  $client = New-Object System.Net.Sockets.TcpClient
  try {
    $async = $client.BeginConnect($HostName, $Port, $null, $null)
    if (-not $async.AsyncWaitHandle.WaitOne($TimeoutMs)) { return $false }
    $client.EndConnect($async)
    return $true
  } catch {
    return $false
  } finally {
    $client.Close()
  }
}

function Start-FrpcTunnel {
  # Mode gateway: FRPC pada runner ini (mesin yang sama dengan RDP)
  # membuat tunnel keluar ke FRPS pada VPS publik. Token tidak pernah
  # ditulis ke log/echo; konfigurasi hanya ditulis ke file lokal runner.
  if ([string]::IsNullOrWhiteSpace($GatewayHost)) { throw "FRP_SERVER_HOST is empty for gateway mode." }
  if ([string]::IsNullOrWhiteSpace($env:FRP_TOKEN)) { throw "FRP_TOKEN is empty for gateway mode." }
  if ([string]::IsNullOrWhiteSpace($env:FRPC_PROXY_NAME)) { throw "FRPC_PROXY_NAME is empty for gateway mode." }
  if ([string]::IsNullOrWhiteSpace($env:GATEWAY_TUNNEL_TOKEN)) { throw "GATEWAY_TUNNEL_TOKEN is empty for gateway mode." }
  if ($GatewayPort -le 0) { throw "FRPC_REMOTE_PORT is not a valid port for gateway mode." }

  $frpcDir = "C:\ProgramData\Kochengsdex\frpc"
  $frpcExe = Join-Path $frpcDir "frpc.exe"
  if (-not (Test-Path $frpcExe)) {
    $zip = Join-Path $env:TEMP "frp_$FrpVersion`_windows_amd64.zip"
    Invoke-WebRequest -Uri "https://github.com/fatedier/frp/releases/download/v$FrpVersion/frp_${FrpVersion}_windows_amd64.zip" `
      -OutFile $zip -UseBasicParsing
    $hash = (Get-FileHash -Path $zip -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($hash -ne $FrpcZipSha256) { throw "FRP download checksum mismatch; refusing to run frpc." }
    if (-not (Test-Path $frpcDir)) { New-Item -ItemType Directory -Path $frpcDir -Force | Out-Null }
    $extractDir = Join-Path $env:TEMP "frp_extract_$FrpVersion"
    if (Test-Path $extractDir) { Remove-Item -Path $extractDir -Recurse -Force }
    Expand-Archive -Path $zip -DestinationPath $extractDir -Force
    if (-not (Test-Path -LiteralPath $extractDir)) { throw "FRP archive extraction failed; $extractDir was not created." }
    $downloaded = Get-ChildItem -Path $extractDir -Recurse -Filter "frpc.exe" -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $downloaded) { throw "frpc.exe was not found in the downloaded FRP archive." }
    Copy-Item -Path $downloaded.FullName -Destination $frpcExe -Force
    Write-Ok "frpc $FrpVersion downloaded and checksum verified"
  }

  $escapeToml = {
    param([string]$Value)
    return ($Value -replace "\\", "\\\\") -replace '"', '\"'
  }
  $toml = @"
serverAddr = "$( & $escapeToml $GatewayHost )"
serverPort = $([int]$env:FRP_SERVER_PORT)
auth.method = "token"
auth.token = "$( & $escapeToml $env:FRP_TOKEN )"
transport.tls.enable = true
log.to = "console"
log.level = "info"
metadatas.tunnel_token = "$( & $escapeToml $env:GATEWAY_TUNNEL_TOKEN )"
metadatas.tunnel_id = "$( & $escapeToml $env:FRPC_PROXY_NAME )"
start = ["$( & $escapeToml $env:FRPC_PROXY_NAME )"]
[[proxies]]
name = "$( & $escapeToml $env:FRPC_PROXY_NAME )"
type = "tcp"
localIP = "127.0.0.1"
localPort = $RdpPort
remotePort = $GatewayPort
transport.useEncryption = true
"@
  $tomlPath = Join-Path $frpcDir "frpc.toml"
  [System.IO.File]::WriteAllText($tomlPath, $toml, (New-Object System.Text.UTF8Encoding($false)))
  $logPath = Join-Path $frpcDir "frpc.log"
  $errPath = Join-Path $frpcDir "frpc.err.log"
  foreach ($path in @($logPath, $errPath)) {
    if (Test-Path $path) { Remove-Item -Path $path -Force -ErrorAction SilentlyContinue }
  }

  $script:FrpcProcess = Start-Process -FilePath $frpcExe -ArgumentList "-c `"$tomlPath`"" `
    -WorkingDirectory $frpcDir -WindowStyle Hidden -PassThru `
    -RedirectStandardOutput $logPath -RedirectStandardError $errPath

  for ($i = 0; $i -lt 24; $i++) {
    if ($script:FrpcProcess.HasExited) {
      $tail = ""
      if (Test-Path $logPath) { $tail = (Get-Content $logPath -Tail 15 -ErrorAction SilentlyContinue) -join " " }
      throw "FRPC exited during startup (exit code $($script:FrpcProcess.ExitCode)). Log tail: $tail"
    }
    $logText = ""
    if (Test-Path $logPath) { $logText = Get-Content $logPath -Raw -ErrorAction SilentlyContinue }
    if ($logText -match "start proxy success" -and (Test-TcpConnect -HostName $GatewayHost -Port $GatewayPort)) {
      $script:FrpcReady = $true
      Write-Ok "FRPC tunnel connected to VPS gateway port $GatewayPort"
      return
    }
    Start-Sleep -Seconds 5
  }
  throw "FRPC tunnel did not become ready on gateway port $GatewayPort within 120 seconds."
}

function Optimize-RunnerDisk {
  # Audit ringan + pembersihan cache yang dapat dibuat ulang saja.
  # TIDAK menyentuh: Chrome/Edge binary, komponen RDP, driver, runtime
  # Node/Python, toolcache GitHub, data persistent/project pengguna.
  try {
    Write-Step "Optimizing runner disk (safe regenerable caches only)"
    $beforeFree = [long](Get-PSDrive C).Free
    $candidates = @(
      @{ Label = "TEMP"; Path = $env:TEMP },
      @{ Label = "Windows Temp"; Path = "C:\Windows\Temp" },
      @{ Label = "npm cache"; Path = (Join-Path $env:LOCALAPPDATA "npm-cache") },
      @{ Label = "pip cache"; Path = (Join-Path $env:LOCALAPPDATA "pip\cache") }
    )
    foreach ($candidate in $candidates) {
      if ($candidate.Path -and (Test-Path $candidate.Path)) {
        $sizeMb = 0
        try {
          $sizeMb = [Math]::Round(((Get-ChildItem -Path $candidate.Path -Recurse -File -Force -ErrorAction SilentlyContinue | Measure-Object -Property Length -Sum).Sum / 1MB), 1)
        } catch { }
        Write-Ok "cache audit: $($candidate.Label) = $sizeMb MB ($($candidate.Path))"
      }
    }
    foreach ($candidate in $candidates) {
      if ($candidate.Path -and (Test-Path $candidate.Path)) {
        Get-ChildItem -Path $candidate.Path -Force -ErrorAction SilentlyContinue | Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
      }
    }
    $npm = Get-Command npm -ErrorAction SilentlyContinue
    if ($npm) {
      try { & $npm.Source cache clean --force 2>$null | Out-Null } catch { }
    }
    $pythonCmd = Get-Command python -ErrorAction SilentlyContinue
    if ($pythonCmd) {
      try { & $pythonCmd.Source -m pip cache purge 2>$null | Out-Null } catch { }
    }
    $browserRoots = @(
      (Join-Path $env:LOCALAPPDATA "Google\Chrome\User Data"),
      (Join-Path $env:LOCALAPPDATA "Microsoft\Edge\User Data")
    )
    foreach ($root in $browserRoots) {
      if (-not (Test-Path $root)) { continue }
      foreach ($profile in (Get-ChildItem -Path $root -Directory -ErrorAction SilentlyContinue)) {
        foreach ($cacheName in @("Cache", "Code Cache", "GPUCache")) {
          $cachePath = Join-Path $profile.FullName $cacheName
          if (Test-Path $cachePath) {
            Remove-Item -Path $cachePath -Recurse -Force -ErrorAction SilentlyContinue
          }
        }
      }
    }
    $afterFree = [long](Get-PSDrive C).Free
    $freedGb = [Math]::Round(($afterFree - $beforeFree) / 1GB, 2)
    Write-Ok "disk optimization done (C: free before $([Math]::Round($beforeFree/1GB,2)) GB, after $([Math]::Round($afterFree/1GB,2)) GB, freed approx $freedGb GB)"
  } catch {
    Write-Skip "disk optimization skipped: $($_.Exception.Message)"
  }
}

function Install-KochRunner {
  # Instalasi aplikasi Kocheng Runner yang terlihat oleh pengguna:
  # binary agent disalin ke Program Files, shortcut Desktop + Start
  # Menu menunjuk GUI status. Idempotent — dijalankan ulang setiap
  # sesi dengan aman (file ditimpa, shortcut dibuat ulang).
  try {
    $installDir = "C:\Program Files\Kochengsdex\Kocheng Runner"
    if (-not (Test-Path $installDir)) { New-Item -ItemType Directory -Path $installDir -Force | Out-Null }
    $agentSource = Join-Path $RepoRoot "agent\koch-runner.py"
    if (Test-Path $agentSource) { Copy-Item -Path $agentSource -Destination (Join-Path $installDir "koch-runner.py") -Force }
    $guiSource = Join-Path $RepoRoot "agent\show-runner-status.ps1"
    if (Test-Path $guiSource) { Copy-Item -Path $guiSource -Destination (Join-Path $installDir "show-runner-status.ps1") -Force }
    $iconPath = Join-Path $installDir "koch-runner.ico"
    $iconSource = Join-Path $RepoRoot "agent\koch-runner.ico"
    if (Test-Path $iconSource) { Copy-Item -Path $iconSource -Destination $iconPath -Force }
    $version = "1.0.0"
    if (Test-Path $agentSource) {
      $match = [regex]::Match((Get-Content $agentSource -Raw), 'AGENT_VERSION\s*=\s*"([^"]+)"')
      if ($match.Success) { $version = $match.Groups[1].Value }
    }
    Set-Content -Path (Join-Path $installDir "version.txt") -Value $version -Encoding ASCII
    $shell = New-Object -ComObject WScript.Shell
    foreach ($target in @("C:\Users\Public\Desktop\Kocheng Runner.lnk", "C:\ProgramData\Microsoft\Windows\Start Menu\Programs\Kocheng Runner.lnk")) {
      $targetDir = Split-Path -Parent $target
      if (-not (Test-Path $targetDir)) { New-Item -ItemType Directory -Path $targetDir -Force | Out-Null }
      $shortcut = $shell.CreateShortcut($target)
      $shortcut.TargetPath = Join-Path $env:SystemRoot "System32\WindowsPowerShell\v1.0\powershell.exe"
      $shortcut.Arguments = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File ""$(Join-Path $installDir "show-runner-status.ps1")"""
      $shortcut.WorkingDirectory = $installDir
      if (Test-Path $iconPath) { $shortcut.IconLocation = "$iconPath,0" }
      $shortcut.Description = "Kocheng Runner v$version - status agen bot (pengelolaan bot melalui website Kochengsdex)"
      $shortcut.Save()
    }
    Write-Ok "Kocheng Runner installed ($installDir, version $version, Desktop + Start Menu shortcuts)"
    return (Join-Path $installDir "koch-runner.py")
  } catch {
    Write-Skip "Kocheng Runner install step skipped: $($_.Exception.Message)"
    return $null
  }
}

function Get-ExecutableVersion {
  param([string]$Exe, [string]$ToolName)
  try {
    $firstLine = (& $Exe -version 2>$null | Select-Object -First 1)
    if ($firstLine -match "$ToolName version (\d+(?:\.\d+)+)") {
      return [version]$Matches[1]
    }
  } catch { }
  return $null
}

function Test-FfmpegBinDir {
  param([string]$BinDir)
  if ([string]::IsNullOrWhiteSpace($BinDir)) { return $false }
  $ffmpegExe = Join-Path $BinDir "ffmpeg.exe"
  $ffprobeExe = Join-Path $BinDir "ffprobe.exe"
  if (-not (Test-Path -LiteralPath $ffmpegExe) -or -not (Test-Path -LiteralPath $ffprobeExe)) {
    return $false
  }
  $version = Get-ExecutableVersion -Exe $ffmpegExe -ToolName "ffmpeg"
  return ($null -ne $version -and $version -ge [version]$FfmpegVersion)
}

function Add-FfmpegToMachinePath {
  param([string]$BinDir)
  $normalized = $BinDir.Trim().TrimEnd("\")
  # PATH mesin (permanen): proses logon berikutnya, terminal pengguna,
  # dan semua proses anak mewarisi tanpa konfigurasi manual.
  $machinePath = [string][Environment]::GetEnvironmentVariable("Path", "Machine")
  $entries = @($machinePath -split ";" | Where-Object { $_.Trim() })
  $present = $false
  foreach ($entry in $entries) {
    if ($entry.Trim().TrimEnd("\") -ieq $normalized) { $present = $true }
  }
  if (-not $present) {
    $entries += $normalized
    [Environment]::SetEnvironmentVariable("Path", ($entries -join ";"), "Machine")
  }
  # PATH proses setup saat ini: Kocheng Runner yang distart setelah ini
  # (dan restart supervisor-nya) mewarisi direktori yang sama.
  $currentEntries = @($env:Path -split ";" | Where-Object { $_.Trim() })
  $presentNow = $false
  foreach ($entry in $currentEntries) {
    if ($entry.Trim().TrimEnd("\") -ieq $normalized) { $presentNow = $true }
  }
  if (-not $presentNow) { $env:Path = "$normalized;$env:Path" }
}

function Install-FFmpeg {
  # Memastikan ffmpeg + ffprobe tersedia global di sesi ini:
  #  1. instalasi terpin Kochengsdex yang sudah benar dipakai ulang
  #     (tidak ada unduhan berulang dalam satu VM);
  #  2. ffmpeg/ffprobe bawaan image yang versinya memenuhi syarat
  #     dipakai apa adanya (direktorinya dipastikan masuk PATH mesin);
  #  3. selain itu unduh build terpin, verifikasi SHA256, pasang hanya
  #     ffmpeg.exe + ffprobe.exe (ffplay tidak disalin: hemat disk).
  # Kegagalan di sini TIDAK menggagalkan sesi (RDP tetap bisa dipakai,
  # Kocheng Runner punya jalur self-heal yang sama) — tetapi selalu
  # dilaporkan jelas di log, tidak diam-diam.
  try {
    Write-Step "Ensuring FFmpeg $FfmpegVersion (ffmpeg + ffprobe) is available system-wide"

    if (Test-FfmpegBinDir -BinDir $FfmpegBinDir) {
      Add-FfmpegToMachinePath -BinDir $FfmpegBinDir
      $script:FfmpegResolvedBinDir = $FfmpegBinDir
      $script:FfmpegReady = $true
      Write-Ok "ffmpeg $FfmpegVersion already installed at $FfmpegBinDir; download skipped"
      return $true
    }

    $existingFfmpeg = Get-Command ffmpeg -ErrorAction SilentlyContinue
    $existingFfprobe = Get-Command ffprobe -ErrorAction SilentlyContinue
    if ($existingFfmpeg -and $existingFfprobe) {
      $existingDir = Split-Path -Parent $existingFfmpeg.Source
      if ((Test-FfmpegBinDir -BinDir $existingDir) -and
          ($null -ne (Get-ExecutableVersion -Exe $existingFfprobe.Source -ToolName "ffprobe"))) {
        Add-FfmpegToMachinePath -BinDir $existingDir
        $script:FfmpegResolvedBinDir = $existingDir
        $script:FfmpegReady = $true
        $versionLine = (& $existingFfmpeg.Source -version 2>$null | Select-Object -First 1)
        Write-Ok "existing ffmpeg reused ($versionLine) at $existingDir; download skipped"
        return $true
      }
    }

    $zipPath = Join-Path $env:TEMP "ffmpeg-$FfmpegVersion-essentials_build.zip"
    $extractDir = Join-Path $env:TEMP "ffmpeg_extract_$FfmpegVersion"
    try {
      $downloaded = $false
      for ($attempt = 1; $attempt -le 3; $attempt++) {
        try {
          Invoke-WebRequest -Uri $FfmpegZipUrl -OutFile $zipPath -UseBasicParsing -TimeoutSec 600 -ErrorAction Stop | Out-Null
          $downloaded = $true
          break
        } catch {
          Write-Host "    WARNING: FFmpeg download attempt $attempt/3 failed: $($_.Exception.Message)" -ForegroundColor Yellow
          Remove-Item -Path $zipPath -Force -ErrorAction SilentlyContinue
          if ($attempt -lt 3) { Start-Sleep -Seconds (5 * $attempt) }
        }
      }
      if (-not $downloaded) { throw "FFmpeg archive could not be downloaded after 3 attempts." }
      $hash = (Get-FileHash -Path $zipPath -Algorithm SHA256).Hash.ToLowerInvariant()
      if ($hash -ne $FfmpegZipSha256) { throw "FFmpeg download checksum mismatch; refusing to install." }
      if (Test-Path -LiteralPath $extractDir) { Remove-Item -Path $extractDir -Recurse -Force }
      Expand-Archive -Path $zipPath -DestinationPath $extractDir -Force
      $ffmpegSource = Get-ChildItem -Path $extractDir -Recurse -Filter "ffmpeg.exe" -ErrorAction SilentlyContinue | Select-Object -First 1
      if (-not $ffmpegSource) { throw "ffmpeg.exe was not found in the downloaded FFmpeg archive." }
      $ffprobeSource = Join-Path $ffmpegSource.DirectoryName "ffprobe.exe"
      if (-not (Test-Path -LiteralPath $ffprobeSource)) { throw "ffprobe.exe was not found in the downloaded FFmpeg archive." }
      if (-not (Test-Path -LiteralPath $FfmpegBinDir)) { New-Item -ItemType Directory -Path $FfmpegBinDir -Force | Out-Null }
      Copy-Item -LiteralPath $ffmpegSource.FullName -Destination (Join-Path $FfmpegBinDir "ffmpeg.exe") -Force
      Copy-Item -LiteralPath $ffprobeSource -Destination (Join-Path $FfmpegBinDir "ffprobe.exe") -Force
      Write-Ok "ffmpeg + ffprobe $FfmpegVersion installed to $FfmpegBinDir (checksum verified)"
    } finally {
      Remove-Item -Path $zipPath -Force -ErrorAction SilentlyContinue
      Remove-Item -Path $extractDir -Recurse -Force -ErrorAction SilentlyContinue
    }

    if (-not (Test-FfmpegBinDir -BinDir $FfmpegBinDir)) {
      throw "FFmpeg was copied to $FfmpegBinDir but verification (ffmpeg/ffprobe -version) failed."
    }
    Add-FfmpegToMachinePath -BinDir $FfmpegBinDir
    $script:FfmpegResolvedBinDir = $FfmpegBinDir
    $script:FfmpegReady = $true
    $ffmpegLine = (& (Join-Path $FfmpegBinDir "ffmpeg.exe") -version 2>$null | Select-Object -First 1)
    $ffprobeLine = (& (Join-Path $FfmpegBinDir "ffprobe.exe") -version 2>$null | Select-Object -First 1)
    Write-Ok "ffmpeg: $ffmpegLine"
    Write-Ok "ffprobe: $ffprobeLine"
    return $true
  } catch {
    Write-Host "    WARNING: FFmpeg/FFprobe could not be installed this session; bots that need ffmpeg may fail until the next session (Kocheng Runner will retry on bot start): $($_.Exception.Message)" -ForegroundColor Yellow
    return $false
  }
}

function Start-KochRunner {
  if ([string]::IsNullOrWhiteSpace($env:BOT_AGENT_TOKEN) -or [string]::IsNullOrWhiteSpace($env:BOT_AGENT_URL)) {
    Write-Skip "Kocheng Runner not configured for this session (missing BOT_AGENT_TOKEN/BOT_AGENT_URL)."
    return
  }
  try {
    $agentDir = "C:\ProgramData\Kochengsdex\bot-agent"
    if (-not (Test-Path $agentDir)) { New-Item -ItemType Directory -Path $agentDir -Force | Out-Null }
    $pidFile = Join-Path $agentDir "koch-runner.pid"
    if (Test-Path $pidFile) {
      $oldPid = 0
      if ([int]::TryParse((Get-Content $pidFile -Raw -ErrorAction SilentlyContinue), [ref]$oldPid) -and $oldPid -gt 0) {
        $old = Get-Process -Id $oldPid -ErrorAction SilentlyContinue
        if ($old) {
          Write-Skip "Kocheng Runner already running (pid $oldPid); single instance kept."
          $script:BotAgentProcess = $old
          return
        }
      }
    }
    $python = $null
    $pythonArgs = @()
    $pythonCmd = Get-Command python -ErrorAction SilentlyContinue
    if ($pythonCmd) {
      $python = $pythonCmd.Source
    } else {
      $pyCmd = Get-Command py -ErrorAction SilentlyContinue
      if ($pyCmd) { $python = $pyCmd.Source; $pythonArgs = @("-3") }
    }
    if (-not $python) { throw "Python not found for Kocheng Runner." }
    $agentScript = Install-KochRunner
    if (-not $agentScript -or -not (Test-Path $agentScript)) { $agentScript = Join-Path $RepoRoot "agent\koch-runner.py" }
    if (-not (Test-Path $agentScript)) { throw "Kocheng Runner script was not found in the repository." }
    Remove-Item -Path (Join-Path $agentDir "stop") -Force -ErrorAction SilentlyContinue
    $agentConfig = @{
      panel_url   = $env:BOT_AGENT_URL
      token       = $env:BOT_AGENT_TOKEN
      repo_root   = $RepoRoot
      project_dir = "C:\KochengsdexData\bot-project"
      run_id      = $env:GITHUB_RUN_ID
      config_dir  = $agentDir
    }
    [System.IO.File]::WriteAllText(
      (Join-Path $agentDir "config.json"),
      ($agentConfig | ConvertTo-Json),
      (New-Object System.Text.UTF8Encoding($false))
    )
    $script:BotAgentProcess = Start-Process -FilePath $python `
      -ArgumentList (@($pythonArgs) + @("-u", "`"$agentScript`"", "`"$(Join-Path $agentDir "config.json")`"")) `
      -WorkingDirectory $agentDir -WindowStyle Hidden -PassThru `
      -RedirectStandardOutput (Join-Path $agentDir "bot-agent.log") `
      -RedirectStandardError (Join-Path $agentDir "bot-agent.err.log")
    $script:BotAgentStartedAt = Get-Date
    Write-Ok "Kocheng Runner started (pid $($script:BotAgentProcess.Id))"
  } catch {
    Write-Skip "Kocheng Runner could not be started: $($_.Exception.Message)"
  }
}

function Request-DepInstallGrace {
  # Grace period terbatas: bila masa sesi hampir habis TETAPI instalasi
  # dependency masih berjalan menurut status lokal KochRunner (baru saja
  # diperbarui), minta panel memperpanjang expires_at sesi 5 menit.
  # Panel adalah penegak batas totalnya (maks 15 menit per instalasi)
  # dan hanya menyetujui bila instalasinya memang masih aktif menurut
  # laporan panel sendiri, jadi sesi tidak hidup tanpa batas dan masa
  # aktif pengguna tidak diubah diam-diam di luar kebijakan ini.
  if (-not $PersistentApiReady) { return $null }
  $statusPath = "C:\ProgramData\Kochengsdex\bot-agent\deps-status.json"
  if (-not (Test-Path -LiteralPath $statusPath)) { return $null }
  try {
    $deps = Get-Content -LiteralPath $statusPath -Raw -ErrorAction Stop | ConvertFrom-Json
    if ($deps.status -notin @("preparing", "installing", "validating")) { return $null }
    $updated = [datetimeoffset]::Parse([string]$deps.updated_at)
    if ((([datetimeoffset]::UtcNow) - $updated).TotalSeconds -gt 180) { return $null }
  } catch { return $null }
  try {
    $body = @{ minutes = 5 } | ConvertTo-Json
    $result = Invoke-RestMethod -Method Post `
      -Uri ($PersistentPanelUrl + "/api/agent3/deps/grace") `
      -Headers (Get-PersistentApiHeaders) -ContentType "application/json" -Body $body `
      -TimeoutSec 60 -ErrorAction Stop
    if (-not $result.ok -or -not $result.expires_at) { return $null }
    Write-Host "[Kochengsdex] dependency installation still running near expiry; panel granted +5 minute(s) grace (used $($result.grace_used_minutes)/$($result.grace_max_minutes) minutes)"
    return ([datetimeoffset]::Parse([string]$result.expires_at)).UtcDateTime
  } catch {
    Write-Host "    dependency-install grace request failed (session ends as scheduled): $($_.Exception.Message)" -ForegroundColor Yellow
    return $null
  }
}

function Stop-KochRunner {
  try {
    $agentDir = "C:\ProgramData\Kochengsdex\bot-agent"
    $stopFile = Join-Path $agentDir "stop"
    New-Item -ItemType File -Path $stopFile -Force -ErrorAction SilentlyContinue | Out-Null
    if ($script:BotAgentProcess -and -not $script:BotAgentProcess.HasExited) {
      # Runner diberi waktu menutup perintah berjalan secara teratur
      # (payload akhir 'interrupted' untuk instalasi yang terpotong)
      # sebelum dipaksa berhenti.
      $script:BotAgentProcess.WaitForExit(30000) | Out-Null
      if (-not $script:BotAgentProcess.HasExited) {
        Stop-Process -Id $script:BotAgentProcess.Id -Force -ErrorAction SilentlyContinue
      }
    }
  } catch { }
  $script:BotAgentProcess = $null
}

function Stop-FrpcTunnel {
  try {
    if ($script:FrpcProcess -and -not $script:FrpcProcess.HasExited) {
      Stop-Process -Id $script:FrpcProcess.Id -Force -ErrorAction SilentlyContinue
    }
  } catch { }
  $script:FrpcProcess = $null
}

function Get-RunnerMetrics {
  $cpuLoad = $null
  try {
    $processor = Get-CimInstance Win32_Processor -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($processor -and $null -ne $processor.LoadPercentage) { $cpuLoad = [int]$processor.LoadPercentage }
  } catch { }
  if ($null -eq $cpuLoad) {
    # Fallback: LoadPercentage WMI kadang kosong; counter performa 1 sampel.
    try {
      $sample = (Get-Counter '\Processor(_Total)\% Processor Time' -MaxSamples 1 -ErrorAction Stop).CounterSamples[0].CookedValue
      if ($null -ne $sample) { $cpuLoad = [int][Math]::Round([Math]::Min(100, [Math]::Max(0, $sample))) }
    } catch { }
  }
  $ramTotal = [long]0
  $ramFree = [long]0
  try {
    $os = Get-CimInstance Win32_OperatingSystem -ErrorAction SilentlyContinue
    if ($os) {
      $ramTotal = [long]$os.TotalVisibleMemorySize * 1024
      $ramFree = [long]$os.FreePhysicalMemory * 1024
    }
  } catch { }
  $diskTotal = [long]0
  $diskFree = [long]0
  try {
    $disk = Get-CimInstance Win32_LogicalDisk -Filter "DeviceID='C:'" -ErrorAction SilentlyContinue
    if ($disk) {
      $diskTotal = [long]$disk.Size
      $diskFree = [long]$disk.FreeSpace
    }
  } catch { }
  $cpuCount = 0
  [void][int]::TryParse($env:NUMBER_OF_PROCESSORS, [ref]$cpuCount)
  return @{
    cpu_load_percent   = $cpuLoad
    cpu_count          = $cpuCount
    ram_total_bytes    = $ramTotal
    ram_free_bytes     = $ramFree
    disk_total_bytes   = $diskTotal
    disk_free_bytes    = $diskFree
    metrics_at         = (Get-Date).ToUniversalTime().ToString("o")
    run_id             = $env:GITHUB_RUN_ID
  }
}

function Update-RunnerMetrics {
  try {
    $metrics = Get-RunnerMetrics
    $metricsJson = $metrics | ConvertTo-Json
    [System.IO.File]::WriteAllText(
      (Join-Path $RepoRoot "metrics.json"),
      $metricsJson,
      (New-Object System.Text.UTF8Encoding($false))
    )
    Set-Location $RepoRoot
    git add metrics.json
    Push-RepoChanges "${BrandName}: runner metrics" | Out-Null
    Write-Ok "runner metrics published"
  } catch {
    Write-Skip "runner metrics could not be published: $($_.Exception.Message)"
  }
}

function Restore-PersistentData {
  $script:PersistentRestoredFiles = 0
  $script:PersistentRestoredBytes = [long]0
  # Toggle profil mati: HANYA state runtime bot-project (database/session)
  # yang direstore — data bot tidak boleh hilang hanya karena toggle profil
  # tidak aktif. $botOnly dipakai blok restore di bawah.
  $botOnly = (-not $PersistentEnabled) -or (-not $PersistentRestoreEnabled)
  $script:PersistentMergeMode = $botOnly
  if (-not $PersistentRestoreEnabled -and -not $PersistentApiReady) {
    $script:PersistentRestoreStatus = "disabled"
    Write-Skip "auto-restore is disabled by the user; saved data stays in panel storage and is not restored this session."
    return
  }
  $tempRoot = Get-PersistentTempRoot
  $zipPath = Join-Path $tempRoot "persistent-restore-$PID.zip"
  $extractRoot = Join-Path $tempRoot "persistent-restore-$PID"
  $restoreSourceRoot = $null
  if (-not $PersistentApiReady) {
    if (Test-Path -LiteralPath $PersistentRoot) {
      Write-Host "    WARNING: panel archive API is not configured; using the legacy repository snapshot for this session only. Configure BOT_AGENT_URL/BOT_AGENT_TOKEN to persist new changes." -ForegroundColor Yellow
      $restoreSourceRoot = $PersistentRoot
      $script:PersistentRestoreStatus = "legacy"
    } else {
      $script:PersistentRestoreStatus = "no_archive"
      Write-Skip "persistent restore skipped: BOT_AGENT_URL/BOT_AGENT_TOKEN are not configured."
      return
    }
  } else {
    Write-Step "Restoring persistent data from panel storage"
    $downloaded = $false
    $downloadError = $null
    for ($attempt = 1; $attempt -le 3; $attempt++) {
      try {
        $downloaded = Receive-PersistentArchive -Destination $zipPath
        $downloadError = $null
        break
      } catch {
        $downloadError = $_.Exception.Message
        Write-Host "    WARNING: panel archive download attempt $attempt/3 failed: $downloadError" -ForegroundColor Yellow
        Remove-Item -Path $zipPath -Force -ErrorAction SilentlyContinue
        if ($attempt -lt 3) { Start-Sleep -Seconds (5 * $attempt) }
      }
    }
    if ($null -ne $downloadError) {
      # JANGAN lanjut dengan profil kosong: bot akan membuat database baru
      # yang menimpa data sesi ini dan terlihat seperti data lama hilang.
      # Panel adalah sumber restore — bila tidak terjangkau, startup gagal
      # dengan penyebab sebenarnya agar pengguna bisa mencoba lagi.
      throw "panel archive could not be downloaded after 3 attempts; startup aborted so no empty database replaces your saved data: $downloadError"
    }
    if (-not $downloaded) {
      Remove-Item -Path $zipPath -Force -ErrorAction SilentlyContinue
      if (Test-Path -LiteralPath $PersistentRoot) {
        Write-Host "    WARNING: no panel archive yet; using the legacy repository snapshot once. The next snapshot uploads it to the panel." -ForegroundColor Yellow
        $restoreSourceRoot = $PersistentRoot
        $script:PersistentRestoreStatus = "legacy"
      } else {
        $script:PersistentRestoreStatus = "no_archive"
        Write-Skip "no saved persistent data in panel storage yet; starting fresh."
        return
      }
    } else {
      try {
        $entryCount = Assert-PersistentArchiveSafe -ZipPath $zipPath
        if (Test-Path -LiteralPath $extractRoot) { Remove-Item -Path $extractRoot -Recurse -Force -ErrorAction SilentlyContinue }
        [System.IO.Compression.ZipFile]::ExtractToDirectory($zipPath, $extractRoot)
        Write-Ok "panel archive downloaded ($entryCount file(s))"
      } catch {
        # Arsip korup/tidak aman: gagalkan startup dengan penyebab sebenarnya
        # daripada melanjutkan dengan database kosong baru.
        Write-Host "    ERROR: panel archive rejected (unsafe or corrupt); startup aborted: $($_.Exception.Message)" -ForegroundColor Red
        Remove-Item -Path $extractRoot -Recurse -Force -ErrorAction SilentlyContinue
        throw
      } finally {
        Remove-Item -Path $zipPath -Force -ErrorAction SilentlyContinue
      }
      $restoreSourceRoot = Join-Path $extractRoot $PersistentDirName
    }
  }
  try {
    if (-not $restoreSourceRoot -or -not (Test-Path -LiteralPath $restoreSourceRoot)) {
      $script:PersistentRestoreStatus = "no_archive"
      Write-Skip "archive has no $PersistentDirName folder; nothing to restore."
      return
    }
    if ($botOnly) {
      # Hanya subtree bot-project (database/session/config bot) yang direstore.
      foreach ($botFolder in @('bot-project','bot-state')) {
      $savedBot = Join-Path $restoreSourceRoot "kochengsdex-data\$botFolder"
      if (Test-Path -LiteralPath $savedBot) {
        $targetBot = "C:\KochengsdexData\$botFolder"
        if (-not (Test-Path -LiteralPath $targetBot)) { New-Item -ItemType Directory -Path $targetBot -Force | Out-Null }
        & robocopy.exe $savedBot $targetBot /E /XO /XJ /R:1 /W:1 /NFL /NDL /NJH /NJS /XD node_modules .venv | Out-Null
        if ($LASTEXITCODE -ge 8) { throw "robocopy failed for bot-project with exit code $LASTEXITCODE" }
        $restored = @(Get-PersistentFilesResilient -Path $savedBot)
        $script:PersistentRestoredFiles += $restored.Count
        foreach ($file in $restored) { $script:PersistentRestoredBytes += [long]$file.Length }
        if ($botFolder -eq 'bot-project') { Write-Ok "restored bot-project runtime state: $($restored.Count) file(s)" }
        else { Write-Ok "restored bot-state runtime state: $($restored.Count) file(s)" }
      } else {
        Write-Skip "archive has no $botFolder runtime state to restore."
      }
      }
    } else {
    foreach ($source in (Get-PersistentSources)) {
      $saved = Join-Path $restoreSourceRoot $source.Name
      if (-not (Test-Path -LiteralPath $saved)) { continue }
      if (-not (Test-Path -LiteralPath $source.Path)) {
        New-Item -ItemType Directory -Path $source.Path -Force | Out-Null
      }
      # State runtime bot di dalam bot-project (sesi/auth/db) ikut direstore
      # dari arsip panel; Kocheng Runner tetap mengunduh kode project terbaru
      # dari panel saat Deploy dan mempertahankan state ini melewati deploy.
      $extraArgs = @()
      if ($source.Name -eq "kochengsdex-data") { $extraArgs = @("/XO", "/XJ", "/XD", "node_modules", ".venv") }
      & robocopy.exe $saved $source.Path /E /R:1 /W:1 /NFL /NDL /NJH /NJS @extraArgs | Out-Null
      if ($LASTEXITCODE -ge 8) { throw "robocopy failed for $($source.Name) with exit code $LASTEXITCODE" }
      # Walk .NET tahan-error yang sama dengan fingerprint/snapshot:
      # Get-ChildItem rekursif dapat melempar "The system cannot find the
      # file specified" pada junction/reparse rusak di dalam data tersimpan.
      $restored = @(Get-PersistentFilesResilient -Path $saved)
      $script:PersistentRestoredFiles += $restored.Count
      foreach ($file in $restored) { $script:PersistentRestoredBytes += [long]$file.Length }
      Write-Ok "restored $($source.Name): $($restored.Count) file(s)"
    }
    }
    if ($script:PersistentRestoreStatus -eq "legacy") {
      # Sudah direstore dari snapshot repo lama: statusnya tetap jujur.
    } elseif ($script:PersistentRestoredFiles -gt 0) {
      $script:PersistentRestoreStatus = "restored"
    } else {
      $script:PersistentRestoreStatus = "no_archive"
    }
  } catch {
    # Restore tidak lengkap tidak boleh diteruskan seolah berhasil: file
    # yang gagal tersalin bisa berarti database sesi tertinggal. Gagalkan
    # startup dengan penyebab sebenarnya.
    Write-Host "    ERROR: persistent restore was incomplete; startup aborted: $($_.Exception.Message)" -ForegroundColor Red
    throw
  } finally {
    if (Test-Path -LiteralPath $extractRoot) { Remove-Item -Path $extractRoot -Recurse -Force -ErrorAction SilentlyContinue }
  }
}

function Test-IsAdmin {
  $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
  $principal = New-Object Security.Principal.WindowsPrincipal($identity)
  return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function New-RdpPassword {
  $upper = "ABCDEFGHJKLMNPQRSTUVWXYZ"
  $lower = "abcdefghijkmnopqrstuvwxyz"
  $digits = "23456789"
  $symbols = "!@#$%^&*"
  $all = $upper + $lower + $digits + $symbols

  $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
  $nextIndex = {
    param($max)
    $byte = New-Object byte[] 1
    $rng.GetBytes($byte)
    return ([int]$byte[0]) % $max
  }

  $chars = New-Object System.Collections.Generic.List[char]
  foreach ($set in @($upper, $lower, $digits, $symbols)) {
    $chars.Add($set[(& $nextIndex $set.Length)])
  }
  for ($i = 0; $i -lt 16; $i++) {
    $chars.Add($all[(& $nextIndex $all.Length)])
  }
  for ($i = $chars.Count - 1; $i -gt 0; $i--) {
    $j = & $nextIndex ($i + 1)
    $tmp = $chars[$i]
    $chars[$i] = $chars[$j]
    $chars[$j] = $tmp
  }
  return (-join $chars)
}

function New-FallbackWallpaper {
  param([string]$Path)

  Write-Skip "Wallpaper asset was not found, generating a clean fallback."
  Add-Type -AssemblyName System.Drawing

  $width = 1920
  $height = 1080
  $bitmap = New-Object System.Drawing.Bitmap($width, $height)
  $graphics = [System.Drawing.Graphics]::FromImage($bitmap)
  $graphics.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::AntiAlias

  $rect = New-Object System.Drawing.Rectangle(0, 0, $width, $height)
  $brush = New-Object System.Drawing.Drawing2D.LinearGradientBrush(
    $rect,
    [System.Drawing.Color]::FromArgb(10, 15, 26),
    [System.Drawing.Color]::FromArgb(22, 36, 54),
    45
  )
  $graphics.FillRectangle($brush, $rect)

  $font = New-Object System.Drawing.Font("Segoe UI Light", 40)
  $textBrush = New-Object System.Drawing.SolidBrush([System.Drawing.Color]::FromArgb(220, 255, 255, 255))
  $graphics.DrawString($BrandName, $font, $textBrush, 110, 860)
  $textBrush.Dispose()
  $font.Dispose()
  $brush.Dispose()
  $graphics.Dispose()
  $bitmap.Save($Path, [System.Drawing.Imaging.ImageFormat]::Jpeg)
  $bitmap.Dispose()
}

function Disable-ServiceIfPresent {
  param([string]$Name)

  $service = Get-Service -Name $Name -ErrorAction SilentlyContinue
  if (-not $service) { return }

  try {
    if ($service.Status -eq "Running") {
      Stop-Service -Name $Name -Force -ErrorAction Stop
    }
    Set-Service -Name $Name -StartupType Disabled -ErrorAction Stop
    Write-Ok "service disabled: $Name"
  } catch {
    Write-Skip "service left untouched: $Name"
  }
}

function Disable-TaskIfPresent {
  param([string]$Path, [string]$Name)

  try {
    $task = Get-ScheduledTask -TaskPath $Path -TaskName $Name -ErrorAction SilentlyContinue
    if ($task -and $task.State -ne "Disabled") {
      Disable-ScheduledTask -TaskPath $Path -TaskName $Name -ErrorAction SilentlyContinue | Out-Null
      Write-Ok "scheduled task disabled: $Name"
    }
  } catch {
    Write-Skip "scheduled task left untouched: $Name"
  }
}

# ---------------------------------------------------------------------------
# Preflight
# ---------------------------------------------------------------------------
Write-Step "Checking the $BrandName prerequisites"

if (-not (Test-IsAdmin)) {
  throw "The setup must run with administrator rights."
}
if ($ConnectionMode -ne "gateway" -and [string]::IsNullOrWhiteSpace($env:TS_AUTHKEY)) {
  throw "TS_AUTHKEY is empty. Add the Tailscale auth key to GitHub Actions Secrets."
}
if ($ConnectionMode -eq "gateway") {
  Write-Skip "Public VPS Gateway mode: Tailscale is not used for this session."
}

$user = $env:RDP_USER
if ([string]::IsNullOrWhiteSpace($user)) {
  $user = $DefaultUser
  Write-Skip "RDP_USER is not set, using the default account '$user'."
}

$password = $env:RDP_PASSWORD
$generatedPassword = $false
if ([string]::IsNullOrWhiteSpace($password)) {
  $password = New-RdpPassword
  $generatedPassword = $true
  Write-Skip "RDP_PASSWORD is not set, a one-time password was generated."
}

$minutes = $DefaultMinutes
if (-not [string]::IsNullOrWhiteSpace($env:SESSION_MINUTES)) {
  $parsed = 0
  if ([int]::TryParse($env:SESSION_MINUTES, [ref]$parsed) -and $parsed -gt 0) {
    $minutes = $parsed
  } else {
    Write-Skip "SESSION_MINUTES is not a positive number, using $DefaultMinutes minutes."
  }
}
if ($minutes -lt 5) { $minutes = 5 }
if ($minutes -gt $MaxMinutes) {
  Write-Skip "SESSION_MINUTES is above the safe limit, capping at $MaxMinutes minutes."
  $minutes = $MaxMinutes
}

Write-Ok "prerequisites are available"

# ---------------------------------------------------------------------------
# Desktop account
# ---------------------------------------------------------------------------
Write-Step "Creating the desktop account"

$secure = ConvertTo-SecureString $password -AsPlainText -Force

if (-not (Get-LocalUser -Name $user -ErrorAction SilentlyContinue)) {
  New-LocalUser -Name $user -Password $secure -FullName $BrandName `
    -Description "$BrandName remote desktop" -PasswordNeverExpires | Out-Null
  Write-Ok "account '$user' created"
} else {
  Set-LocalUser -Name $user -Password $secure -PasswordNeverExpires $true
  Write-Ok "account '$user' updated"
}

Add-LocalGroupMember -Group "Administrators" -Member $user -ErrorAction SilentlyContinue
Add-LocalGroupMember -Group "Remote Desktop Users" -Member $user -ErrorAction SilentlyContinue
Write-Ok "account '$user' can sign in through Remote Desktop"

# ---------------------------------------------------------------------------
# Remote Desktop
# ---------------------------------------------------------------------------
Write-Step "Turning on Remote Desktop"

$termServer = "HKLM:\System\CurrentControlSet\Control\Terminal Server"
$rdpTcp = Join-Path $termServer "WinStations\RDP-Tcp"
Set-ItemProperty -Path $termServer -Name "fDenyTSConnections" -Value 0 -Type DWord
Set-ItemProperty -Path $rdpTcp -Name "UserAuthentication" -Value 0 -Type DWord
Set-ItemProperty -Path $rdpTcp -Name "PortNumber" -Value $RdpPort -Type DWord

# Remote Desktop hanya boleh dijangkau dari alamat tailnet Tailscale
# (100.64.0.0/10 dan fd7a:115c:a1e0::/48), bukan dari internet publik.
# Mode gateway: hanya dari loopback runner sendiri, tempat FRPC
# meneruskan koneksi — RDP tetap tidak terbuka langsung ke internet.
if ($ConnectionMode -eq "gateway") {
  $tailnetRanges = @("127.0.0.1")
} else {
  $tailnetRanges = @("100.64.0.0/10", "fd7a:115c:a1e0::/48")
}
$builtInRdpRules = Get-NetFirewallRule -DisplayGroup "Remote Desktop" -ErrorAction SilentlyContinue
if ($builtInRdpRules) {
  $builtInRdpRules | Set-NetFirewallRule -Enabled False -ErrorAction SilentlyContinue
}
if (-not (Get-NetFirewallRule -DisplayName "$BrandName RDP" -ErrorAction SilentlyContinue)) {
  New-NetFirewallRule -DisplayName "$BrandName RDP" -Direction Inbound -Protocol TCP `
    -LocalPort $RdpPort -RemoteAddress $tailnetRanges -Action Allow -Profile Any | Out-Null
} else {
  Set-NetFirewallRule -DisplayName "$BrandName RDP" -Enabled True -Action Allow `
    -RemoteAddress $tailnetRanges -ErrorAction SilentlyContinue
}
Enable-NetFirewallRule -DisplayName "$BrandName RDP" -ErrorAction SilentlyContinue
if ($ConnectionMode -eq "gateway") {
  Write-Ok "firewall allows Remote Desktop only from this runner (loopback FRPC)"
} else {
  Write-Ok "firewall allows Remote Desktop only from your Tailscale network"
}

Set-Service -Name TermService -StartupType Automatic
try {
  Restart-Service -Name TermService -Force -ErrorAction Stop
} catch {
  Start-Service -Name TermService
}
Write-Ok "Remote Desktop service is running"

# Keep the machine awake for the whole session.
& powercfg.exe /change standby-timeout-ac 0 2>$null
& powercfg.exe /change hibernate-timeout-ac 0 2>$null

# ---------------------------------------------------------------------------
# Lightweight profile
# ---------------------------------------------------------------------------
Write-Step "Trimming background load (audio, clipboard and RDP stay intact)"

$servicesToDisable = @(
  "DiagTrack",
  "dmwappushservice",
  "WSearch",
  "SysMain",
  "RetailDemo",
  "MapsBroker",
  "Fax",
  "WerSvc",
  "RemoteRegistry",
  "DPS",
  "XblAuthManager",
  "XblGameSave",
  "XboxNetApiSvc",
  "WMPNetworkSvc",
  "wisvc"
)
foreach ($name in $servicesToDisable) {
  Disable-ServiceIfPresent -Name $name
}

$tasksToDisable = @(
  @{ Path = "\Microsoft\Windows\Application Experience\"; Name = "ProgramDataUpdater" },
  @{ Path = "\Microsoft\Windows\Application Experience\"; Name = "StartupAppTask" },
  @{ Path = "\Microsoft\Windows\Autochk\"; Name = "Proxy" },
  @{ Path = "\Microsoft\Windows\Customer Experience Improvement Program\"; Name = "Consolidator" },
  @{ Path = "\Microsoft\Windows\Customer Experience Improvement Program\"; Name = "UsbCeip" },
  @{ Path = "\Microsoft\Windows\DiskDiagnostic\"; Name = "Microsoft-Windows-DiskDiagnosticDataCollector" },
  @{ Path = "\Microsoft\Windows\Feedback\Siuf\"; Name = "DmClient" },
  @{ Path = "\Microsoft\Windows\Feedback\Siuf\"; Name = "DmClientOnScenarioDownload" }
)
foreach ($task in $tasksToDisable) {
  Disable-TaskIfPresent -Path $task.Path -Name $task.Name
}

try {
  $telemetry = "HKLM:\SOFTWARE\Policies\Microsoft\Windows\DataCollection"
  New-Item -Path $telemetry -Force | Out-Null
  Set-ItemProperty -Path $telemetry -Name "AllowTelemetry" -Value 0 -Type DWord

  $cloud = "HKLM:\SOFTWARE\Policies\Microsoft\Windows\CloudContent"
  New-Item -Path $cloud -Force | Out-Null
  Set-ItemProperty -Path $cloud -Name "DisableWindowsConsumerFeatures" -Value 1 -Type DWord
  Write-Ok "telemetry and consumer background content are off"
} catch {
  Write-Skip "some telemetry policies could not be written"
}

Optimize-RunnerDisk

# High performance power plan, without touching sleep behaviour of the guest OS.
& powercfg.exe /setactive 8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c 2>$null

# ---------------------------------------------------------------------------
# Wallpaper
# ---------------------------------------------------------------------------
Write-Step "Applying the $BrandName wallpaper"

$wallpaperSource = [System.IO.Path]::GetFullPath($WallpaperAsset)
if (Test-Path $wallpaperSource) {
  Copy-Item -Path $wallpaperSource -Destination $PublicWallpaper -Force
  Write-Ok "wallpaper copied from the repository asset"
} else {
  New-FallbackWallpaper -Path $PublicWallpaper
}
# Machine-wide personalization policy keeps the wallpaper for every new session.
$csp = "HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\PersonalizationCSP"
New-Item -Path $csp -Force | Out-Null
Set-ItemProperty -Path $csp -Name "DesktopImagePath" -Value $PublicWallpaper -Type String
Set-ItemProperty -Path $csp -Name "DesktopImageUrl" -Value ("file:///" + ($PublicWallpaper -replace "\\", "/")) -Type String
Set-ItemProperty -Path $csp -Name "DesktopImageStatus" -Value 1 -Type DWord

# Apply it to the current session as well.
function Set-CurrentWallpaper {
  param([string]$Path)
  if (-not ("KochengsdexWallpaper" -as [type])) {
    Add-Type -TypeDefinition @"
using System.Runtime.InteropServices;
public class KochengsdexWallpaper {
  [DllImport("user32.dll", CharSet = CharSet.Unicode)]
  public static extern int SystemParametersInfo(int action, int param, string value, int update);
}
"@
  }
  Set-ItemProperty -Path "HKCU:\Control Panel\Desktop" -Name "Wallpaper" -Value $Path
  Set-ItemProperty -Path "HKCU:\Control Panel\Desktop" -Name "WallpaperStyle" -Value "10"
  Set-ItemProperty -Path "HKCU:\Control Panel\Desktop" -Name "TileWallpaper" -Value "0"
  [void][KochengsdexWallpaper]::SystemParametersInfo(20, 0, $Path, 3)
}
Set-CurrentWallpaper -Path $PublicWallpaper
Write-Ok "wallpaper policy is active"

# The desktop account only gets its profile at first sign-in, so a logon task
# applies the wallpaper and the light visual tweaks for that profile.
$wallpaperTaskExists = $false
try {
  $wallpaperTaskExists = [bool](Get-ScheduledTask -TaskName $WallpaperTask -ErrorAction Stop)
} catch {
  $wallpaperTaskExists = $false
}
if (-not $wallpaperTaskExists) {
  $logonScript = @'
$ErrorActionPreference = "SilentlyContinue"

$wallpaper = "__WALLPAPER__"
$taskName = "__TASK__"

Add-Type -TypeDefinition @"
using System.Runtime.InteropServices;
public class KochengsdexWallpaperLogon {
  [DllImport("user32.dll", CharSet = CharSet.Unicode)]
  public static extern int SystemParametersInfo(int action, int param, string value, int update);
}
"@

Set-ItemProperty -Path "HKCU:\Control Panel\Desktop" -Name "Wallpaper" -Value $wallpaper
Set-ItemProperty -Path "HKCU:\Control Panel\Desktop" -Name "WallpaperStyle" -Value "10"
Set-ItemProperty -Path "HKCU:\Control Panel\Desktop" -Name "TileWallpaper" -Value "0"
Set-ItemProperty -Path "HKCU:\Control Panel\Desktop" -Name "MenuShowDelay" -Value "0"
Set-ItemProperty -Path "HKCU:\Software\Microsoft\Windows\CurrentVersion\Themes\Personalize" -Name "EnableTransparency" -Value 0
Set-ItemProperty -Path "HKCU:\Software\Microsoft\Windows\CurrentVersion\Explorer\Advanced" -Name "TaskbarAnimations" -Value 0
Set-ItemProperty -Path "HKCU:\Software\Microsoft\Windows\CurrentVersion\Explorer\Serialize" -Name "StartupDelayInMSec" -Value 0

[void][KochengsdexWallpaperLogon]::SystemParametersInfo(20, 0, $wallpaper, 3)
Start-Process -FilePath "RUNDLL32.EXE" -ArgumentList "user32.dll,UpdatePerUserSystemParameters" -Wait

# The task is only needed once; the registry values above persist after reboot.
Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
'@
  $logonScript = $logonScript.Replace("__WALLPAPER__", $PublicWallpaper).Replace("__TASK__", $WallpaperTask)
  Set-Content -Path $WallpaperScript -Value $logonScript -Encoding UTF8

  try {
    $action = New-ScheduledTaskAction -Execute "powershell.exe" `
      -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$WallpaperScript`""
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:COMPUTERNAME\$user"
    $principal = New-ScheduledTaskPrincipal -UserId "$env:COMPUTERNAME\$user" `
      -LogonType Interactive -RunLevel Highest
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries `
      -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 2)
    Register-ScheduledTask -TaskName $WallpaperTask -Action $action -Trigger $trigger `
      -Principal $principal -Settings $settings -Force | Out-Null
    Write-Ok "wallpaper will be applied automatically at first sign-in"
  } catch {
    Write-Skip "logon wallpaper task could not be registered; the machine policy is still set"
  }
}

# Provision scripts/blender and AI tools under the desktop account before exposing the RDP tunnel or publishing connection.json.
$aiRequired = Test-Path -LiteralPath (Join-Path $PSScriptRoot '..\scripts\ai\required')
if ($aiRequired) {
  Write-Step "Installing AI Development Desktop (Blender, Codex, MarkItDown and OpenCode)"
  & (Join-Path $PSScriptRoot '..\scripts\ai\provision.ps1') -DesktopUser $user -DesktopPassword $secure
} else {
  try { & (Join-Path $PSScriptRoot '..\scripts\blender\install.ps1') -DesktopUser $user }
  catch { Write-Skip "Legacy Blender shortcuts unavailable." }
}

# ---------------------------------------------------------------------------
# Connection tunnel: Tailscale (default) atau FRPC ke VPS Gateway
# ---------------------------------------------------------------------------
$hostName = if ($env:GITHUB_RUN_ID) { "kochengsdex-$env:GITHUB_RUN_ID" } else { "kochengsdex-" + (Get-Date -Format "yyyyMMddHHmmss") }
$ip = $null

if ($ConnectionMode -eq "gateway") {
  Write-Step "Starting FRPC tunnel"
  Start-FrpcTunnel
  $ip = $GatewayHost
  Write-Ok "Gateway address: $ip port $GatewayPort"
} else {
  Write-Step "Joining your Tailscale network"

  $tailscale = "C:\Program Files\Tailscale\tailscale.exe"
  if (-not (Test-Path $tailscale)) {
    $installer = Join-Path $env:TEMP "tailscale-setup.exe"
    Invoke-WebRequest -Uri "https://pkgs.tailscale.com/stable/tailscale-setup-latest.exe" `
      -OutFile $installer -UseBasicParsing
    $install = Start-Process -FilePath $installer -ArgumentList "/quiet" -Wait -PassThru
    if ($install.ExitCode -ne 0) {
      throw "Tailscale installer failed with exit code $($install.ExitCode)."
    }
  }
  if (-not (Test-Path $tailscale)) {
    throw "Tailscale was installed but tailscale.exe was not found."
  }

  $tailscaleService = Get-Service -Name "Tailscale" -ErrorAction SilentlyContinue
  if ($tailscaleService -and $tailscaleService.Status -ne "Running") {
    Start-Service -Name "Tailscale" -ErrorAction SilentlyContinue
  }

  & $tailscale up --authkey $env:TS_AUTHKEY --hostname $hostName --unattended --accept-dns=false 2>&1 | ForEach-Object { Write-Host "    $_" }
  if ($LASTEXITCODE -ne 0) {
    throw "Tailscale could not join your network. Check that the auth key is still valid."
  }

  for ($i = 0; $i -lt 12; $i++) {
    $ip = (& $tailscale ip -4 2>$null | Select-Object -First 1)
    if ($ip) { break }
    Start-Sleep -Seconds 5
  }
  if ($ip) { $ip = ([string]$ip).Trim() }
  if ([string]::IsNullOrWhiteSpace($ip) -or $ip -notmatch "^\d{1,3}(\.\d{1,3}){3}$") {
    throw "Tailscale did not report a usable IPv4 address."
  }
  Write-Ok "Tailnet address: $ip"
}

# Restore persistent data BEFORE the session is declared ready, so the
# desktop is already complete when the user connects. Data comes from the
# panel archive over the authenticated agent API, never from Git.
Restore-PersistentData

# FFmpeg global dipasang SEBELUM Kocheng Runner distart agar proses
# runner (dan seluruh proses bot anaknya) mewarisi PATH mesin yang
# sudah memuat ffmpeg/ffprobe sejak awal.
Install-FFmpeg | Out-Null

# Kocheng Runner (Bot Manager agent): starts after restore so the bot
# project is already on disk; it registers with the panel outbound.
Start-KochRunner

# ---------------------------------------------------------------------------
# Readiness
# ---------------------------------------------------------------------------
Write-Step "Verifying that Remote Desktop is ready"

$rdpReady = $false
for ($i = 0; $i -lt 10; $i++) {
  $listening = Get-NetTCPConnection -LocalPort $RdpPort -State Listen -ErrorAction SilentlyContinue
  $service = Get-Service -Name TermService -ErrorAction SilentlyContinue
  if ($listening -and $service -and $service.Status -eq "Running") {
    $rdpReady = $true
    break
  }
  Start-Sleep -Seconds 3
}
if (-not $rdpReady) {
  throw "Remote Desktop is not listening on port $RdpPort. The connection details were not published."
}
Write-Ok "Remote Desktop is listening on port $RdpPort"

$started = (Get-Date).ToUniversalTime()
$expires = $started.AddMinutes($minutes)

# ---------------------------------------------------------------------------
# Publish connection details
# ---------------------------------------------------------------------------
Write-Step "Publishing connection details"

$runnerMetrics = Get-RunnerMetrics
$displayPort = if ($ConnectionMode -eq "gateway") { $GatewayPort } else { $RdpPort }
$connection = @{
  ai_desktop_required = $aiRequired
  ready      = $true
  brand      = $BrandName
  hostname   = $hostName
  ip         = $ip
  username   = $user
  port       = $displayPort
  started_at = $started.ToString("o")
  expires_at = $expires.ToString("o")
  run_id     = $env:GITHUB_RUN_ID
  connection_mode        = $ConnectionMode
  gateway_host           = if ($ConnectionMode -eq "gateway") { $GatewayHost } else { $null }
  gateway_port           = if ($ConnectionMode -eq "gateway") { $GatewayPort } else { $null }
  gateway_tunnel_id      = if ($ConnectionMode -eq "gateway") { $env:FRPC_PROXY_NAME } else { $null }
  frpc_ready             = [bool]$script:FrpcReady
  persistent_enabled         = [bool]$PersistentEnabled
  persistent_restore_enabled = [bool]$PersistentRestoreEnabled
  persistent_restore_status  = [string]$script:PersistentRestoreStatus
  persistent_restored_files  = [int]$script:PersistentRestoredFiles
  persistent_restored_bytes  = [long]$script:PersistentRestoredBytes
  ffmpeg_ready               = [bool]$script:FfmpegReady
  ffmpeg_bin_dir             = [string]$script:FfmpegResolvedBinDir
}
foreach ($metricKey in $runnerMetrics.Keys) {
  $connection[$metricKey] = $runnerMetrics[$metricKey]
}
$connectionJson = $connection | ConvertTo-Json
[System.IO.File]::WriteAllText(
  (Join-Path $RepoRoot "connection.json"),
  $connectionJson,
  (New-Object System.Text.UTF8Encoding($false))
)

Set-Location $RepoRoot
git add connection.json

$pushed = Push-RepoChanges "${BrandName}: desktop ready on $ip"
if ($pushed) {
  Write-Ok "connection details saved to the repository"
} else {
  $diffCheck = $LASTEXITCODE
  if ($diffCheck -eq 0) {
    Write-Skip "connection.json is already up to date."
  } else {
    Write-Warning "connection details could not be pushed, but the desktop is still usable."
  }
}

# ---------------------------------------------------------------------------
# Connection log
# ---------------------------------------------------------------------------
$passwordDisplay = if ($generatedPassword) { $password } else { "(the value of your RDP_PASSWORD secret)" }
$line = "=" * 56

Write-Host ""
Write-Host $line -ForegroundColor DarkCyan
Write-Host "   KOCHENGSDEX RDP - CONNECTION READY" -ForegroundColor White
Write-Host $line -ForegroundColor DarkCyan
Write-Host "   Hostname : $hostName"
Write-Host "   IP       : $ip"
Write-Host "   Port     : $displayPort"
Write-Host "   Username : $user"
Write-Host "   Password : $passwordDisplay"
Write-Host "   Expires  : $($expires.ToString('u')) (UTC)"
Write-Host "   Status   : Ready - Remote Desktop is listening"
Write-Host $line -ForegroundColor DarkCyan
Write-Host "   Connect with: mstsc /v:${ip}:$displayPort" -ForegroundColor Gray
Write-Host ""

if ($env:GITHUB_STEP_SUMMARY) {
  $passwordCell = if ($generatedPassword) { $password } else { "value of the ``RDP_PASSWORD`` secret" }
  $summary = @"

## Kochengsdex RDP is ready

| Item | Value |
| --- | --- |
| Hostname | ``$hostName`` |
| IP address | ``$ip`` |
| Port | ``$displayPort`` |
| Username | ``$user`` |
| Password | $passwordCell |
| Expires | $($expires.ToString("u")) UTC |
| Status | Ready - Remote Desktop is listening |

Connect with ``mstsc /v:${ip}:$displayPort``.
"@
  $summary | Out-File -FilePath $env:GITHUB_STEP_SUMMARY -Encoding utf8 -Append
}

Write-Step "Desktop is live for $minutes minutes"
# Snapshot awal menangkap file yang dibuat selama setup. Selama sesi
# berjalan, perubahan folder pengguna dideteksi setiap 15 detik dan
# langsung disinkronkan (jeda minimum 45 detik antar-sinkron), sehingga
# file yang baru dibuat tetap tersimpan walaupun sesi segera di-STOP —
# tidak lagi bergantung pada snapshot berkala semata.
Sync-PersistentData
Update-RunnerMetrics
$lastPersistentSync = $script:PersistentLastSync
if ($null -eq $lastPersistentSync) { $lastPersistentSync = Get-Date }
$lastAliveMinute = -1
$depsGraceLastAttempt = $null
while ($true) {
  $remaining = $expires - (Get-Date).ToUniversalTime()
  if ($remaining.TotalSeconds -le 120 -and $remaining.TotalSeconds -gt 0) {
    $dueForGrace = $true
    if ($null -ne $depsGraceLastAttempt -and ((Get-Date) - $depsGraceLastAttempt).TotalSeconds -lt 60) { $dueForGrace = $false }
    if ($dueForGrace) {
      $depsGraceLastAttempt = Get-Date
      $newExpires = Request-DepInstallGrace
      if ($null -ne $newExpires -and $newExpires -gt $expires) { $expires = $newExpires }
    }
    $remaining = $expires - (Get-Date).ToUniversalTime()
  }
  if ($remaining.TotalSeconds -le 0) { break }
  $left = [int][Math]::Ceiling($remaining.TotalMinutes)
  if ($left -ne $lastAliveMinute) {
    Write-Host "[Kochengsdex] session alive, $left minute(s) left"
    $lastAliveMinute = $left
  }
  Start-Sleep -Seconds ([Math]::Min(15, [int][Math]::Max(1, $remaining.TotalSeconds)))
  if ($ConnectionMode -eq "gateway" -and $script:FrpcProcess -and $script:FrpcProcess.HasExited) {
    Write-Host "[Kochengsdex] FRPC exited; restarting the gateway tunnel"
    try { Start-FrpcTunnel } catch { Write-Host "    FRPC restart failed; panel endpoint verification will fail closed" }
  }
  if ($script:BotAgentProcess -and $script:BotAgentProcess.HasExited) {
    $agentExitCode = $null
    try { $agentExitCode = $script:BotAgentProcess.ExitCode } catch { }
    $agentRuntimeSec = $null
    if ($script:BotAgentStartedAt) {
      $agentRuntimeSec = [int]((Get-Date) - $script:BotAgentStartedAt).TotalSeconds
    }
    # Backoff supervisor: restart instan membuat Runner berputar cepat
    # (starting/connected berulang) saat penyebabnya persisten, mis.
    # token ditolak panel (exit code 3). Proses yang hidup sehat >=2
    # menit mereset delay; crash cepat menggandakannya sampai maks 60 dtk.
    if ($agentRuntimeSec -ne $null -and $agentRuntimeSec -ge 120) {
      $script:BotAgentRestartDelaySec = 5
    } elseif ($agentExitCode -eq 3) {
      $script:BotAgentRestartDelaySec = [Math]::Min(60, [Math]::Max(30, $script:BotAgentRestartDelaySec * 2))
    } else {
      $script:BotAgentRestartDelaySec = [Math]::Min(60, $script:BotAgentRestartDelaySec * 2)
    }
    Write-Host "[Kochengsdex] Kocheng Runner exited (exit code $agentExitCode, runtime ${agentRuntimeSec}s); restarting in $($script:BotAgentRestartDelaySec)s"
    Start-Sleep -Seconds $script:BotAgentRestartDelaySec
    Start-KochRunner
  }
  $changed = $false
  try {
    # Deteksi perubahan berlaku juga saat toggle profil mati (mode bot-only):
    # sebelumnya hanya sinkron berkala 5 menit yang berjalan, sehingga data
    # yang dibuat lalu sesi di-stop/cancel dalam <5 menit hilang.
    $changed = ((Get-PersistentFingerprint) -ne $script:PersistentFingerprint)
  } catch {
    Write-Host "    WARNING: persistent change detection failed this cycle (session continues): $($_.Exception.Message)" -ForegroundColor Yellow
    $changed = $false
  }
  $sinceSync = ((Get-Date) - $lastPersistentSync).TotalSeconds
  if (($changed -and $sinceSync -ge 20) -or ($sinceSync -ge ($PersistentSyncMin * 60))) {
    Sync-PersistentData
    Update-RunnerMetrics
    $lastPersistentSync = $script:PersistentLastSync
    if ($null -eq $lastPersistentSync) { $lastPersistentSync = Get-Date }
  }
}
# Snapshot akhir sebelum runner dimatikan (hanya tercapai bila loop habis
# secara wajar; cancel mendadak oleh GitHub tidak menjamin langkah ini).
Stop-KochRunner
Sync-PersistentData
Update-RunnerMetrics
Stop-FrpcTunnel
Write-Step "Session finished. The Kochengsdex desktop is shutting down."
