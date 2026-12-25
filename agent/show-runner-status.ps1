#Requires -Version 5.1
# Jendela status Kocheng Runner (hanya tampil informasi; pengelolaan
# bot tetap melalui website). Dibuka dari shortcut Desktop/Start Menu.
$ErrorActionPreference = "SilentlyContinue"
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing

$AgentDir = "C:\ProgramData\Kochengsdex\bot-agent"
$StatusFile = Join-Path $AgentDir "status.json"
$LogFile = Join-Path $AgentDir "bot-agent.log"

$form = New-Object System.Windows.Forms.Form
$form.Text = "Kocheng Runner"
$form.Size = New-Object System.Drawing.Size(440, 310)
$form.StartPosition = "CenterScreen"
$form.FormBorderStyle = "FixedDialog"
$form.MaximizeBox = $false
$form.BackColor = [System.Drawing.Color]::FromArgb(11, 18, 32)
$form.ForeColor = [System.Drawing.Color]::FromArgb(230, 237, 247)

$title = New-Object System.Windows.Forms.Label
$title.Text = "Kocheng Runner"
$title.Font = New-Object System.Drawing.Font("Segoe UI", 15, [System.Drawing.FontStyle]::Bold)
$title.Location = New-Object System.Drawing.Point(20, 16)
$title.AutoSize = $true
$form.Controls.Add($title)

$lines = @{}
$rows = @(
  @("Status koneksi", "Koneksi"),
  @("Status bot", "Bot"),
  @("Runtime", "Runtime"),
  @("Session ID", "Session"),
  @("Run ID", "Run"),
  @("Versi aplikasi", "Versi"),
  @("Terakhir diperbarui", "Diperbarui")
)
$y = 58
foreach ($row in $rows) {
  $k = New-Object System.Windows.Forms.Label
  $k.Text = $row[0]
  $k.Location = New-Object System.Drawing.Point(20, $y)
  $k.AutoSize = $true
  $k.ForeColor = [System.Drawing.Color]::FromArgb(147, 164, 189)
  $form.Controls.Add($k)
  $v = New-Object System.Windows.Forms.Label
  $v.Text = "-"
  $v.Location = New-Object System.Drawing.Point(170, $y)
  $v.AutoSize = $true
  $v.Font = New-Object System.Drawing.Font("Segoe UI", 9, [System.Drawing.FontStyle]::Bold)
  $form.Controls.Add($v)
  $lines[$row[1]] = $v
  $y += 26
}

$logBtn = New-Object System.Windows.Forms.Button
$logBtn.Text = "Buka Log"
$logBtn.Location = New-Object System.Drawing.Point(20, 235)
$logBtn.Size = New-Object System.Drawing.Size(110, 30)
$logBtn.Add_Click({ if (Test-Path $LogFile) { Start-Process notepad.exe $LogFile } })
$form.Controls.Add($logBtn)

$closeBtn = New-Object System.Windows.Forms.Button
$closeBtn.Text = "Tutup"
$closeBtn.Location = New-Object System.Drawing.Point(140, 235)
$closeBtn.Size = New-Object System.Drawing.Size(110, 30)
$closeBtn.Add_Click({ $form.Close() })
$form.Controls.Add($closeBtn)

function Refresh-Status {
  $status = $null
  if (Test-Path $StatusFile) {
    try { $status = Get-Content $StatusFile -Raw | ConvertFrom-Json } catch { $status = $null }
  }
  $online = $false
  if ($status -and $status.updated_at) {
    try {
      $updated = [DateTimeOffset]::Parse($status.updated_at)
      $online = (([DateTimeOffset]::UtcNow - $updated).TotalSeconds -lt 30)
    } catch { }
  }
  if ($status) {
    $lines["Koneksi"].Text = if ($online) { "Online" } else { "Terputus" }
    $lines["Bot"].Text = if ($status.bot_status) { [string]$status.bot_status } else { "-" }
    $lines["Runtime"].Text = if ($status.bot_runtime) { [string]$status.bot_runtime } else { "-" }
    $lines["Session"].Text = if ($null -ne $status.session_id) { [string]$status.session_id } else { "-" }
    $lines["Run"].Text = if ($status.run_id) { [string]$status.run_id } else { "-" }
    $lines["Versi"].Text = if ($status.version) { [string]$status.version } else { "-" }
    $lines["Diperbarui"].Text = if ($status.updated_at) { [string]$status.updated_at } else { "-" }
  } else {
    $lines["Koneksi"].Text = "Belum terhubung"
  }
}

$timer = New-Object System.Windows.Forms.Timer
$timer.Interval = 2000
$timer.Add_Tick({ Refresh-Status })
Refresh-Status
$timer.Start()
[void]$form.ShowDialog()
$timer.Stop()
