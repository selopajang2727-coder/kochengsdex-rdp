#Requires -Version 7.0
param([Parameter(Mandatory)][string]$DesktopUser, [switch]$Preinstall)
$ErrorActionPreference = 'Stop'
$tools = Join-Path $env:ProgramFiles 'Kochengsdex\Blender Tools'
$desktop = [Environment]::GetFolderPath('CommonDesktopDirectory')
$python = (Get-Command python.exe -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
$launcher = Join-Path $tools 'koch_blender.py'
New-Item -ItemType Directory -Path $tools -Force | Out-Null
foreach ($name in 'koch_blender.py','cube.py','gui_probe.py','blender_mcp.py','README.txt') {
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot $name) -Destination (Join-Path $tools $name) -Force
}

# The Actions service runs outside the RDP display session. Inventory only;
# the interactive account performs graphics validation after it signs in.
try {
    $inventory = [ordered]@{
        os = Get-CimInstance Win32_OperatingSystem | Select-Object Caption,Version,BuildNumber,OSArchitecture
        cpu = @(Get-CimInstance Win32_Processor | Select-Object Name,NumberOfLogicalProcessors)
        ramBytes = (Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory
        video = @(Get-CimInstance Win32_VideoController | Select-Object Name,DriverVersion,DriverDate,Status)
        display = @(Get-CimInstance Win32_PnPSignedDriver -Filter "DeviceClass='DISPLAY'" | Select-Object DeviceName,DriverVersion)
        installed53 = Test-Path -LiteralPath (Join-Path $env:ProgramFiles 'Blender Foundation\Blender 5.3\blender.exe')
        sevenZip = Test-Path -LiteralPath (Join-Path $env:ProgramFiles '7-Zip\7z.exe')
    }
    $inventory | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath (Join-Path $tools 'hardware.json') -Encoding utf8
    Write-Host "[Blender] $($inventory.os.Caption); $($inventory.cpu.Name); RAM $($inventory.ramBytes) bytes; display: $($inventory.video.Name); installed: $($inventory.installed53)"
} catch {
    Write-Warning '[Blender] Hardware inventory incomplete. Check the interactive session.'
}

$shell = New-Object -ComObject WScript.Shell
foreach ($item in @(
    @{Title='Blender 5.3 - Software OpenGL'; Mode='gui'},
    @{Title='Blender 5.3 - CPU Test'; Mode='test'}
)) {
    $link = $shell.CreateShortcut((Join-Path $desktop ($item.Title + '.lnk')))
    $link.TargetPath = $python
    $link.Arguments = "-I `"$launcher`" $($item.Mode)"
    $link.WorkingDirectory = $tools
    $link.Save()
}
$link = $shell.CreateShortcut((Join-Path $desktop 'Blender 5.3 - Panduan.lnk'))
$link.TargetPath = Join-Path $tools 'README.txt'
$link.Save()

if ($Preinstall) { return }

# Do not block RDP readiness or pass workflow secrets to Blender. The logon
# task runs as the interactive user with a limited token, never as SYSTEM.
$account = "$env:COMPUTERNAME\$DesktopUser"
$action = New-ScheduledTaskAction -Execute $python -Argument "-I `"$launcher`" prepare" -WorkingDirectory $tools
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $account
$principal = New-ScheduledTaskPrincipal -UserId $account -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 18)
Register-ScheduledTask -TaskName 'Kochengsdex-Blender53' -Action $action -Trigger $trigger `
    -Principal $principal -Settings $settings -Force | Out-Null
Write-Host '[Blender] Desktop shortcuts ready. Preparation runs at interactive sign-in.'
