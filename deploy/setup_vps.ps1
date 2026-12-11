<#
.SYNOPSIS
    One-time setup of the Gold Bot on a Windows VPS (Contabo Windows VPS, Windows Server 2019 / 2022 / 2025).

.DESCRIPTION
    Run it once, from a normal PowerShell window on the VPS, inside the project folder:

        powershell -ExecutionPolicy Bypass -File deploy\setup_vps.ps1

    It (1) finds Python 3.12 or newer, or installs Python 3.14 for this user, (2) creates the .venv and installs the
    tested package versions, (3) creates .env from .env.example if it is missing, (4) registers two scheduled tasks:
    "GoldBot" (starts the bot at logon and restarts it if it stops) and "GoldBot DeadMan" (Telegram alert when the
    bot heartbeat goes stale), and (5) prints what is left to do by hand. Safe to run again.

    Nothing here touches MT5 accounts or places orders. The bot itself refuses a live account.
#>
[CmdletBinding()]
param([switch]$SkipPythonInstall)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root
$User = if ($env:USERDOMAIN) { "$env:USERDOMAIN\$env:USERNAME" } else { $env:USERNAME }
function Step([string]$t) { Write-Host ""; Write-Host "== $t" -ForegroundColor Cyan }

Step "1/5 Python"
function Update-PathFromRegistry {
    # A fresh Python install changes PATH for NEW windows only: pull the new value into this one.
    $m = [Environment]::GetEnvironmentVariable("Path", "Machine"); $u = [Environment]::GetEnvironmentVariable("Path", "User")
    $env:Path = (@($m, $u) | Where-Object { $_ }) -join ";"
}
function Test-PythonExe([string]$exe, [string[]]$rest = @()) {
    try {
        $v = & $exe @rest -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null
        return ($LASTEXITCODE -eq 0 -and $v -match "^3\.(\d+)$" -and [int]$Matches[1] -ge 12)
    } catch { return $false }
}
function Find-Python {
    Update-PathFromRegistry
    foreach ($c in @(@("py", "-3.14"), @("py", "-3.13"), @("py", "-3.12"), @("python"))) {
        $rest = @($c | Select-Object -Skip 1)
        if (Test-PythonExe $c[0] $rest) { return (& $c[0] @rest -c "import sys; print(sys.executable)") }
    }
    # Where the installers put it when PATH and the py launcher are not set up yet.
    $dirs = @()
    foreach ($root in @("$env:LOCALAPPDATA\Programs\Python", "$env:LOCALAPPDATA\Python", "$env:ProgramFiles", "C:\")) {
        if (Test-Path $root) { $dirs += Get-ChildItem $root -Directory -ErrorAction SilentlyContinue | Where-Object { $_.Name -like "Python3*" -or $_.Name -like "pythoncore-3*" } }
    }
    foreach ($d in ($dirs | Sort-Object Name -Descending)) {
        $exe = Join-Path $d.FullName "python.exe"
        if ((Test-Path $exe) -and (Test-PythonExe $exe)) { return $exe }
    }
    return $null
}
$Py = Find-Python
if (-not $Py -and -not $SkipPythonInstall) {
    $url = "https://www.python.org/ftp/python/3.14.3/python-3.14.3-amd64.exe"
    $inst = Join-Path $env:TEMP "python-3.14.3-amd64.exe"
    Write-Host "Python 3.12+ not found. Downloading $url"
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    Invoke-WebRequest -Uri $url -OutFile $inst -UseBasicParsing
    Write-Host "Installing Python for this user (no admin needed), log in $env:TEMP\python-install.log ..."
    $p = Start-Process -FilePath $inst -ArgumentList "/quiet", "InstallAllUsers=0", "PrependPath=1", "Include_launcher=1", "/log", "`"$env:TEMP\python-install.log`"" -Wait -PassThru
    Write-Host "Python installer exit code: $($p.ExitCode)"
    $Py = Find-Python
}
if (-not $Py) {
    throw ("Python 3.12 or newer was still not found. Fix: install it by hand (run $env:TEMP\python-3.14.3-amd64.exe, tick 'Add python.exe to PATH', " +
           "Install Now), then CLOSE this window, open a new one and run this script again. Installer log: $env:TEMP\python-install.log")
}
Write-Host "Using $Py"

Step "2/5 Virtual environment and packages"
$VenvPy = Join-Path $Root ".venv\Scripts\python.exe"
if (-not (Test-Path $VenvPy)) { & $Py -m venv (Join-Path $Root ".venv"); if ($LASTEXITCODE -ne 0) { throw "venv failed" } }
& $VenvPy -m pip install --upgrade pip
& $VenvPy -m pip install -r (Join-Path $Root "deploy\requirements-lock.txt")
if ($LASTEXITCODE -ne 0) { Write-Host "Locked versions failed, installing from pyproject.toml instead"; & $VenvPy -m pip install -e $Root }
else { & $VenvPy -m pip install --no-deps -e $Root }
if ($LASTEXITCODE -ne 0) { throw "pip install failed" }
& $VenvPy -c "import fxbot, MetaTrader5; print('fxbot and MetaTrader5 import fine')"
if ($LASTEXITCODE -ne 0) { throw "The packages did not import. Is this a Windows VPS?" }

Step "3/5 .env (your secrets, never committed)"
$EnvFile = Join-Path $Root ".env"
if (-not (Test-Path $EnvFile)) {
    Copy-Item (Join-Path $Root ".env.example") $EnvFile
    Write-Host "Created .env from .env.example. Fill it in now (Notepad opens)."
    Start-Process notepad.exe $EnvFile -Wait
} else { Write-Host ".env already exists, left as it is." }
foreach ($d in "logs", "data") { New-Item -ItemType Directory -Force (Join-Path $Root $d) | Out-Null }

Step "4/5 Scheduled tasks (start at logon, restart if it stops, dead-man alert)"
$Bat = Join-Path $Root "deploy\run_forever.bat"
$action = New-ScheduledTaskAction -Execute "cmd.exe" -Argument "/c `"$Bat`"" -WorkingDirectory $Root
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $User
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
    -RestartCount 99 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId $User -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName "GoldBot" -Action $action -Trigger $trigger -Settings $settings -Principal $principal `
    -Description "Gold Bot: starts at logon and restarts itself (deploy\run_forever.bat)" -Force | Out-Null
Write-Host "Task 'GoldBot' registered for $User."
& powershell -ExecutionPolicy Bypass -File (Join-Path $Root "scripts\install_deadman_task.ps1")

Step "5/5 Done. What is left (by hand, once)"
Write-Host @"
  a) Install MetaTrader 5 (broker: STARTRADER) and log in to the client's demo account once, so the server is known.
     Tools > Options > Expert Advisors: tick 'Allow algorithmic trading'.
  b) Check the connection:   .venv\Scripts\python.exe scripts\check_mt5.py
  c) Start the bot now:      schtasks /run /tn GoldBot       (or just sign out and back in)
  d) Make the VPS sign in by itself after a reboot: run Sysinternals Autologon once (see DEPLOY.md).
  e) STOP the bot on your own PC first: two copies on one Telegram bot token will fight each other.
  Logs: logs\watchdog.log (starts and restarts) and logs\console.log (what the bot prints).
"@
