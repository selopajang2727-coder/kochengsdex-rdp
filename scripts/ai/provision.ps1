#Requires -Version 7.0
# Invoked synchronously, before either tunnel starts. Only this parent talks to the panel.
param([string]$DesktopUser, [securestring]$DesktopPassword)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$tools = Join-Path $env:ProgramFiles 'Kochengsdex\Blender Tools'
$cli = Join-Path $env:ProgramFiles 'Kochengsdex\CLI'
$account = "$env:COMPUTERNAME\$DesktopUser"
$sid = (Get-LocalUser -Name $DesktopUser).SID.Value
$work = Join-Path $env:ProgramData "Kochengsdex\AI-$sid"
$taskName = 'Kochengsdex-AI-Setup'
$mutex = [Threading.Mutex]::new($false, 'Global\KochengsdexAISetup')
if (!$mutex.WaitOne(0)) { throw 'Another AI setup is in progress.' }

function Send-Report($Report) {
    $body = @{report=$Report} | ConvertTo-Json -Depth 5 -Compress
    for ($i=0; $i -lt 4; $i++) {
        try {
            return Invoke-RestMethod -Uri "$PersistentPanelUrl/api/agent3/ai-desktop" -Method Post `
                -Headers @{'X-Agent-Token'=$PersistentAgentToken} -Body $body -ContentType 'application/json' `
                -MaximumRedirection 0 -TimeoutSec 15
        } catch {
            if ($i -eq 3) { throw 'AI Desktop: panel rejected or did not receive status.' }
            Start-Sleep -Seconds 5
        }
    }
}

function Initialize-Tools {
    $script:failure = 'runtime'
    $script:python = (Get-Command python.exe -CommandType Application | Select-Object -First 1).Source
    $node = (Get-Command node.exe -CommandType Application | Select-Object -First 1).Source
    $npm = (Get-Command npm.cmd -CommandType Application | Select-Object -First 1).Source
    $dirs = @((Split-Path $python), (Join-Path (Split-Path $python) 'Scripts'), (Split-Path $node), (Split-Path $npm), $cli)
    $machine = [Environment]::GetEnvironmentVariable('Path', 'Machine')
    $path = (($dirs + ($machine -split ';')) | Where-Object { $_ } | Select-Object -Unique) -join ';'
    if ($path -ne $machine) { [Environment]::SetEnvironmentVariable('Path', $path, 'Machine') }
    $env:Path = "$path;$env:Path"
    New-Item -ItemType Directory -Force -Path $cli,$work | Out-Null
    foreach ($dir in @($work,'C:\blender-mcp-client')) {
        if ($dir -ne $work -and (Test-Path -LiteralPath $dir)) { continue }
        New-Item -ItemType Directory -Force -Path $dir | Out-Null
        & icacls.exe $dir /grant "*${sid}:(OI)(CI)M" | Out-Null
        if ($LASTEXITCODE) { throw 'Cannot prepare private workspace' }
    }
    $script:failure = 'install'
    $script:stage = 'blender'
    & (Join-Path $PSScriptRoot '..\blender\install.ps1') -DesktopUser $DesktopUser -Preinstall
    [IO.File]::WriteAllText((Join-Path $tools 'machine-path.txt'), $path)
    foreach ($file in 'desktop.py','checks.py','enable.py') {
        Copy-Item -LiteralPath (Join-Path $PSScriptRoot $file) -Destination $tools -Force
    }
    $script:stage = 'codex'
    $installed = Join-Path $cli 'codex.cmd'
    if (!(Test-Path $installed) -or !(Test-Path (Join-Path $cli 'node_modules\@openai\codex\bin\codex.js'))) {
        # Do not pass runner secrets or the checkout's Git credentials to npm.
        $info = [Diagnostics.ProcessStartInfo]::new($env:ComSpec)
        $info.UseShellExecute = $false
        $info.WorkingDirectory = $cli
        $info.Environment.Clear()
        foreach ($key in 'SystemRoot','WINDIR','Path','PATHEXT','TEMP','TMP','ComSpec','ProgramFiles','ProgramData','USERPROFILE','APPDATA','LOCALAPPDATA') {
            $info.Environment[$key] = [Environment]::GetEnvironmentVariable($key)
        }
        $info.Arguments = '/d /s /c ""' + $npm + '" install -g @openai/codex@0.180.0 --ignore-scripts --no-audit --no-fund --registry=https://registry.npmjs.org/ --prefix "' + $cli + '""'
        $p = [Diagnostics.Process]::Start($info)
        if (!$p.WaitForExit(360000)) { $p.Kill($true); $script:failure='timeout'; throw 'npm timed out' }
        if ($p.ExitCode -ne 0) { throw 'npm failed' }
    }
}

function Install-Desktop([int]$Attempt) {
    $script:stage = 'runtime'
    $script:failure = 'worker'
    $versions = @{}
    $file = Join-Path $work ([guid]::NewGuid().ToString() + '.json')
    $registered = $false
    try {
        Initialize-Tools
        $script:stage = 'runtime'
        $script:failure = 'worker'
        $argsText = '-E "' + $tools + '\desktop.py" "' + $file + '" ' + $Attempt
        $action = New-ScheduledTaskAction -Execute $python -Argument $argsText -WorkingDirectory $tools
        $settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 30)
        $cred = [pscredential]::new($account, $DesktopPassword)
        Register-ScheduledTask -TaskName $taskName -User $account -Password $cred.GetNetworkCredential().Password `
            -Action $action -Settings $settings -RunLevel Limited -Force | Out-Null
        $registered = $true
        Start-ScheduledTask -TaskName $taskName
        $clock = [Diagnostics.Stopwatch]::StartNew()
        $last = ''
        while ($clock.Elapsed.TotalMinutes -lt 31) {
            Start-Sleep -Seconds 3
            if (Test-Path -LiteralPath $file) {
                $raw = [IO.File]::ReadAllText($file)
                if ($raw -ne $last) {
                    $data = $raw | ConvertFrom-Json -AsHashtable
                    $script:stage = $data.stage
                    $versions = $data.versions
                    if ($data.done -or $data.error) { return $data }
                    Send-Report $data | Out-Null
                    $last = $raw
                }
            }
            if ($clock.Elapsed.TotalSeconds -gt 15 -and (Get-ScheduledTask $taskName).State -notin 'Running','Queued') {
                if ((Test-Path $file) -and [IO.File]::ReadAllText($file) -ne $last) { continue }
                throw 'Installer exited without a final report'
            }
        }
        $script:failure = 'timeout'
    } catch {
        Write-Warning "AI Desktop: $script:stage / $script:failure (line $($_.InvocationInfo.ScriptLineNumber))"
    } finally {
        if ($registered) {
            Stop-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
            Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
        }
    }
    return @{attempt=$Attempt;stage=$script:stage;error=$script:failure;versions=$versions}
}

try {
    if (!$PersistentApiReady -or $PersistentPanelUrl -notmatch '^https://') { throw 'AI Desktop requires an HTTPS agent endpoint.' }
    $reply = Send-Report $null
    while ($true) {
        $attempt = [int]$reply.attempt
        Send-Report @{attempt=$attempt;stage='runtime';versions=@{}} | Out-Null
        $result = Install-Desktop $attempt
        if ($result.done) {
            try {
                & (Join-Path $PSScriptRoot '..\scripts\blender\install.ps1') -DesktopUser $DesktopUser | Out-Null
            } catch {
                Write-Warning 'Blender logon preparation task could not be registered; binaries remain usable.'
            }
        }
        $reply = Send-Report $result
        if ($result.done -and $reply.state -eq 'ready') { break }
        Write-Warning 'AI Desktop failed. Retry from the panel within 10 minutes.'
        $until = [datetime]::UtcNow.AddMinutes(10)
        while ($reply.attempt -eq $attempt) {
            if ([datetime]::UtcNow -gt $until) { throw 'AI installation failed; retry window expired.' }
            Start-Sleep -Seconds 8
            $reply = Send-Report $null
        }
    }
} finally {
    $mutex.ReleaseMutex()
    $mutex.Dispose()
}
