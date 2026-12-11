@echo off
rem Start Gold Bot. Usage: run_fxbot.bat [auto|semi_auto|paper]   (default: auto)
rem auto places trades by itself, but only on the DEMO account: the bot refuses a live account
rem unless account_type: live and allow_live: true are set by hand in config\settings.yaml.
rem Keep this window open while the bot runs. Press Ctrl+C to stop it.
cd /d "%~dp0"
set MODE=%1
if "%MODE%"=="" set MODE=auto
echo Starting Gold Bot in %MODE% mode on the DEMO account (paper money; live accounts are refused).
echo Telegram commands work while this window is open.
".venv\Scripts\python.exe" -c "from fxbot.config import load_settings; d = load_settings()[0].dashboard; print('Dashboard: http://%s:%d/' % (d.host, d.port) + ('  (login required)' if d.remote else '') if d.enabled else 'Dashboard: off (dashboard.enabled is false)')" 2>nul
".venv\Scripts\python.exe" -m fxbot.main --mode %MODE%
pause
