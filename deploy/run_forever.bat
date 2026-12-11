@echo off
rem Keeps the Gold Bot running on the VPS: starts it, and starts it again 30 seconds after any exit or crash.
rem Started at logon by the scheduled task "GoldBot" (see deploy\setup_vps.ps1). To stop it for good, create an
rem empty file named STOP in this folder (deploy\STOP), then stop the bot window. Delete STOP to allow starts again.
cd /d "%~dp0.."
if not exist logs mkdir logs
:loop
if exist "%~dp0STOP" (
    echo [%date% %time%] STOP file found, not starting. >> logs\watchdog.log
    exit /b 0
)
echo [%date% %time%] starting the bot in auto mode (demo only) >> logs\watchdog.log
".venv\Scripts\python.exe" -m fxbot.main --mode auto >> logs\console.log 2>&1
echo [%date% %time%] bot exited with code %errorlevel%, restarting in 30 seconds >> logs\watchdog.log
ping -n 31 127.0.0.1 >nul
goto loop
