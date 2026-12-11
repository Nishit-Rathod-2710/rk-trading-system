<#
.SYNOPSIS
    Registers (or removes) the "GoldBot DeadMan" Windows scheduled task that runs scripts\deadman.py every 2 minutes.

.DESCRIPTION
    The task runs the dead-man check with the project's own venv Python, from the project folder, as the
    current user, only while that user is logged on, with normal (not elevated) rights. The check only reads
    data\fxbot.db and sends a Telegram alert when the bot heartbeat is stale; it never touches MT5 or orders.

    By default the task uses .venv\Scripts\pythonw.exe so no console window flashes up every 2 minutes. Use
    -Console to run python.exe instead (a window opens briefly each time, handy while testing).

    Nothing here needs an administrator prompt. Run it from a normal PowerShell window:

        powershell -ExecutionPolicy Bypass -File scripts\install_deadman_task.ps1 -WhatIf     # preview only
        powershell -ExecutionPolicy Bypass -File scripts\install_deadman_task.ps1             # install / update
        powershell -ExecutionPolicy Bypass -File scripts\install_deadman_task.ps1 -Uninstall  # remove

.PARAMETER Uninstall
    Remove the task instead of creating it.

.PARAMETER WhatIf
    Show what would be done and change nothing (standard PowerShell -WhatIf).

.PARAMETER IntervalMinutes
    How often the check runs. Default 2.

.PARAMETER MaxAgeSeconds
    Heartbeat age, in seconds, after which deadman.py alerts. Default 120 (the bot writes it every 30 s).

.PARAMETER Console
    Use python.exe (visible console) instead of pythonw.exe.
#>
[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [switch]$Uninstall,
    [ValidateRange(1, 60)][int]$IntervalMinutes = 2,
    [ValidateRange(30, 86400)][int]$MaxAgeSeconds = 120,
    [switch]$Console
)

$ErrorActionPreference = "Stop"
$TaskName = "GoldBot DeadMan"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$Script = Join-Path $ProjectRoot "scripts\deadman.py"
$PythonExe = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
$PythonwExe = Join-Path $ProjectRoot ".venv\Scripts\pythonw.exe"
$User = if ($env:USERDOMAIN) { "$env:USERDOMAIN\$env:USERNAME" } else { $env:USERNAME }

function Write-Step([string]$Text) { Write-Host "  - $Text" }

$existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue

if ($Uninstall) {
    Write-Host "Removing scheduled task '$TaskName'"
    if (-not $existing) {
        Write-Host "Nothing to do: the task is not installed."
        exit 0
    }
    if ($PSCmdlet.ShouldProcess($TaskName, "Unregister scheduled task")) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Host "Removed. The dead-man check no longer runs. (data\deadman_state.txt is left as it is.)"
    }
    exit 0
}

# Checks before installing ------------------------------------------------------------------------
if (-not (Test-Path $Script)) { throw "Not found: $Script. Run this from the Gold Bot project's scripts folder." }
if (-not (Test-Path $PythonExe)) { throw "Not found: $PythonExe. Create the project venv first." }
$Runner = if ($Console -or -not (Test-Path $PythonwExe)) { $PythonExe } else { $PythonwExe }
$Arguments = "`"$Script`" --max-age $MaxAgeSeconds"

$state = if ($existing) { "exists: it will be replaced" } else { "new" }
Write-Host "Scheduled task '$TaskName' ($state)"
Write-Step "Runs:        `"$Runner`" $Arguments"
Write-Step "Start in:    $ProjectRoot"
Write-Step "Every:       $IntervalMinutes minutes, starting 1 minute from now, no end date"
Write-Step "Runs as:     $User, only when logged on, normal rights (not elevated)"
Write-Step "If a run is still going when the next is due, the new one is skipped; each run is stopped after 2 minutes"

$action = New-ScheduledTaskAction -Execute $Runner -Argument $Arguments -WorkingDirectory $ProjectRoot
# No -RepetitionDuration: on Windows 10 / 11 the repetition then never ends.
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes $IntervalMinutes)
$principal = New-ScheduledTaskPrincipal -UserId $User -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
    -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 2)
$task = New-ScheduledTask -Action $action -Trigger $trigger -Principal $principal -Settings $settings `
    -Description "Gold Bot dead-man check: Telegram alert when the bot heartbeat in data\fxbot.db is older than $MaxAgeSeconds s. Reads the database only; never trades."

if ($PSCmdlet.ShouldProcess($TaskName, "Register scheduled task")) {
    if ($existing) { Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false }
    Register-ScheduledTask -TaskName $TaskName -InputObject $task | Out-Null
    $info = Get-ScheduledTask -TaskName $TaskName | Get-ScheduledTaskInfo
    Write-Host "Installed. Next run: $($info.NextRunTime)."
    Write-Host "Check it in Task Scheduler (Task Scheduler Library, '$TaskName'), or run once by hand with:"
    Write-Host "  `"$PythonExe`" `"$Script`" --dry-run"
    Write-Host "Remove it with: powershell -ExecutionPolicy Bypass -File scripts\install_deadman_task.ps1 -Uninstall"
} else {
    Write-Host "WhatIf: nothing was changed."
}
