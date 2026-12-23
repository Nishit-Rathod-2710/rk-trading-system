# Deploy the Gold Bot on a Contabo Windows VPS

The bot talks to MetaTrader 5 through the `MetaTrader5` Python package, which only runs on **Windows**. So order a
**Windows** Contabo VPS (Windows Server, at least 4 GB RAM; Contabo sells Windows as an add-on). A Linux VPS will not work
without Wine.

The bot trades **demo only**: it refuses a live account unless you change two settings by hand.

## A. On your own PC (2 minutes)

1. Stop the bot on your PC (close its window). Two copies on one Telegram bot token fight each other.
2. Make a zip of the committed code (no secrets, no old data). In the project folder:
   `git archive --format=zip -o gold-bot.zip main`
3. Keep these values at hand for the VPS (they live in `.env`, which is NOT in the zip):
   MT5 login `1610124881`, its password, server `STARTRADERFinancial-Demo`, the OpenRouter key, the Telegram bot token
   and your Telegram chat id.

## B. On the VPS (about 20 minutes, once)

1. **Connect** with Remote Desktop (Windows: `mstsc`, Mac: Microsoft Remote Desktop). Use the IP, user and password from
   the Contabo email. Change the Administrator password to a long one.
2. **Copy** `gold-bot.zip` to the VPS (paste it into the Remote Desktop window) and unzip it, for example into
   `C:\GoldBot`.
3. **Install MetaTrader 5** from the STARTRADER website. Open it, then `File > Open an Account`, search
   "STARTRADER Financial", pick `STARTRADERFinancial-Demo`, choose *existing account* and log in with 1610124881.
   Then `Tools > Options > Expert Advisors` and tick **Allow algorithmic trading**. (If you skip the first login, the
   bot cannot connect: it just times out.)
4. **Run the setup script.** Open PowerShell in `C:\GoldBot` and run:
   `powershell -ExecutionPolicy Bypass -File deploy\setup_vps.ps1`
   It installs Python and the packages, opens Notepad on `.env` for you to fill in, and creates the auto-start tasks.
   In `.env` set `MT5_LOGIN`, `MT5_PASSWORD`, `MT5_SERVER`, `OPENROUTER_API_KEY`, `TELEGRAM_BOT_TOKEN`,
   `TELEGRAM_ALLOWED_CHAT_IDS`. Set `MT5_TERMINAL_PATH` to the real `terminal64.exe` of the STARTRADER install
   (right-click the MT5 shortcut > Open file location).
   If it says "Python 3.12 or newer was not found": run the installer it downloaded (`%TEMP%\python-3.14.3-amd64.exe`),
   tick **Add python.exe to PATH**, click Install Now, then **close the window, open a new one** and run the script again
   (a new window is needed so Windows sees the new PATH).
5. **Check MT5:** `.venv\Scripts\python.exe scripts\check_mt5.py` must print the account, `DEMO`, and gold prices.
6. **Start the bot:** `schtasks /run /tn GoldBot`. Within a minute Telegram says "Gold Bot started: mode auto, account
   1610124881 (DEMO)". Send `/status` to check.
7. **Auto sign-in after reboots** (MT5 needs a signed-in desktop): download *Autologon* from Microsoft Sysinternals,
   run it, enter the VPS user and password, click Enable. After a reboot Windows signs in, the `GoldBot` task starts
   the bot, and the bot starts MT5 by itself.
8. **Leave Remote Desktop with the window's X (Disconnect), never "Sign out".** Signing out stops the bot.

## C. Day to day

| What | How |
|---|---|
| See what the bot is doing | Telegram `/status`, `/signals`; or on the VPS open `http://127.0.0.1:8080` |
| Logs | `logs\watchdog.log` (starts and restarts), `logs\console.log` (what the bot prints) |
| Stop for good | create an empty file `deploy\STOP`, then close the bot window or `schtasks /end /tn GoldBot` |
| Start again | delete `deploy\STOP`, then `schtasks /run /tn GoldBot` |
| Update the code | stop the bot, unzip the new version over the folder (keep `.env` and `data\`), run `deploy\setup_vps.ps1` again (adds new packages), start it |
| Stuck or silent | the "GoldBot DeadMan" task sends a Telegram alert when the heartbeat is older than 2 minutes |

By default the dashboard is only reachable on the VPS itself (`127.0.0.1`). To open it from your phone or laptop, follow
section E.

## D. What the bot does now (3 Dec 2026)

- Normal strategies (London breakout, crossover) with the client rules, as before.
- **M5 crossover (24 Dec 2026):** EMA 21 / SMA 50 cross on 5-minute bars, next to the other strategies. Turn it off with
  `strategy.crossover_m5.enabled: false`.
- **Lot size (24 Dec 2026):** the bot trades 0.01 lot (`risk.max_lots`); trades you place by hand may be up to 0.5 lot
  (`risk.manual_max_lots`).
- **Daily minimum trade:** if nothing has opened by 12:00 UTC (server day), the bot places one small trade in the H1
  trend direction (risk 0.5%, stop 1.5 ATR, target 1.5R), retrying every 15 minutes until 20:00 UTC. It skips only
  when something critical applies: paused or kill switch (including the 2-losses-a-day and 5-losses-a-week stops and the
  5% day loss), high-impact news window, wide spread, not enough margin, or Jev rating the news risk high. At 20:00 UTC
  with no trade, Telegram says why.
- Tunable in `config\settings.yaml` under `strategy.daily_min` (`enabled: false` turns it off). Its risk can never
  exceed `daily_min_risk_pct_max` in `config\hard_limits.yaml`.

## E. Open the dashboard from your phone or laptop (HTTPS with a login)

Plain `http://` does not work for a remote login: the login cookie is marked Secure and browsers drop it over plain
HTTP. So the dashboard serves HTTPS with a self-signed certificate. Your browser shows a "not trusted" warning once per
device (nobody vouches for a self-signed certificate), and the connection is still encrypted.

On the VPS, in a cmd window in `C:\gold-bot`:

1. **Update the code and packages.** Make a fresh zip on your PC (`git archive --format=zip -o gold-bot.zip main`),
   copy it to the VPS, unzip it over `C:\gold-bot` (keep `.env` and `data\`), then run
   `powershell -ExecutionPolicy Bypass -File deploy\setup_vps.ps1` again. It is safe to repeat; it only adds the new package.
2. **Make the login password** (at least 12 characters; nothing shows while you type):
   `.venv\Scripts\python.exe scripts\make_dashboard_password.py`
   Add the two lines to `.env` (`notepad .env`): `DASHBOARD_USER=<a user name>` and the `DASHBOARD_PASSWORD_HASH=...` line
   it printed.
3. **Make the certificate.** Use the VPS public IP from the Contabo email:
   `.venv\Scripts\python.exe scripts\make_dashboard_cert.py --ip <VPS public IP>`
4. **Local settings file** (not overwritten by updates): `copy config\settings.local.example.yaml config\settings.local.yaml`
5. **Open port 8080 in Windows Firewall** (cmd run as Administrator):
   `netsh advfirewall firewall add rule name="GoldBot Dashboard" dir=in action=allow protocol=TCP localport=8080`
   If you turned on the Contabo firewall in the customer panel, allow TCP 8080 there too.
6. **Restart the bot** so it reads the new settings: `taskkill /f /im python.exe`. The watchdog starts it again within
   30 seconds. Telegram's start message then shows `https://...:8080/`.
7. **Open `https://<VPS public IP>:8080`** on your phone or laptop. On the warning page choose Advanced, then Proceed
   (Chrome) or Show Details, then visit this website (Safari). Log in with the user and password from step 2.

Safety: the login allows 5 wrong tries per 15 minutes per address, sessions last 12 hours, and a bot restart signs
everyone out. Use a long unique password. The dashboard can stop trading and change settings (within the hard
limits), so anyone with the password controls the demo bot. To close it again, delete `config\settings.local.yaml`,
remove the firewall rule (`netsh advfirewall firewall delete rule name="GoldBot Dashboard"`) and restart the bot.
The certificate lasts 825 days; run step 3 again before it expires.

Tailscale is the alternative with no open port, but it also needs HTTPS for this login, so the steps above would still
apply (use the Tailscale IP instead of the public one).
