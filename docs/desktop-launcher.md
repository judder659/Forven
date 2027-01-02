# Desktop launcher

## Windows

Double-click **ForvenLauncher.exe** in the Forven folder. It opens a native,
dark desktop window without a terminal. No new dependencies are required.
The executable is a small host for the adjacent launcher script; keep it in the
Forven directory. Build it from source using Windows PowerShell and
`scripts/build-launcher.ps1`. **Forven Launcher.vbs** is a script-only fallback.
The launcher is independent of the API. Opening or closing it does not change
running services. Create a Windows shortcut to this file for desktop access.

- **Start Forven** starts the configured services through the existing bootstrap.
- **Stop Forven** records persistent stop intent and stops this installation's
  backend, frontend, separate daemon, bot, lab workers, and supervisor.
- **Restart Forven** stops those processes and requests startup again.
- Backend and frontend rows allow individual control. Backend control does not
  stop a separate daemon; use Stop Forven to stop all managed services.
- **Open Forven** opens the normal application. Status refreshes automatically;
  a successful control request is not itself proof of healthy startup.
- Logs remain under `.tmp/logs`; the launcher includes recent supervisor activity.

Stop and restart interrupt in-flight work and can interrupt trade monitoring.
They do **not** close exchange positions. The launcher explains this before
backend/full-stack stop or restart. These are process stops, not a graceful
drain of every task; startup recovery handles interrupted work where supported.

Windows may ask for administrator approval when operating services started by
the elevated scheduled watchdog. Cancelling approval does not run the action.
Read-only status and opening the launcher need no elevation.

Both supervisors honor `.tmp/launcher.*.stopped` intent markers. Start Forven
clears them. Legacy bootstrap also respects a global stop marker; use the
launcher to start again. Do not delete or edit markers while an action is running.
The existing scheduled watchdog remains installed. A 35-minute startup grace
period allows for a verified backup and migration before retrying startup.

Process controls verify the installation path and process creation time. A
foreign or unverifiable process occupying a service port blocks the action.
The launcher does not kill arbitrary Python processes or adjacent checkouts.

Validation: `powershell -NoProfile -File tests/test_launcher_services.ps1` tests
process isolation and desired-state rules without stopping live services.
`powershell -NoProfile -STA -File launcher.ps1 -SmokeTest` constructs the window
without starting services.

## Linux

`launcher.sh` in the Forven folder is the Linux launcher. Run it once with
`install` to add **Forven** to your applications menu, then open it from there
(right-click it to pin it to the dock):

```bash
./launcher.sh install
```

On a desktop with GTK for Python (preinstalled on Ubuntu and other GNOME
desktops) it opens a window like the Windows launcher: Start, Restart and Stop
Forven, Reload backend, Restart dashboard, Open Forven, live status and an
activity box. Without GTK it opens the same actions as a numbered terminal
menu (`./launcher.sh menu`). Nothing extra is installed either way; the
launcher only uses bash, curl and lsof, which `start_all.sh` already needs.

Every action is also a command: `status`, `start`, `restart`,
`restart-backend` (alias `reload`), `restart-frontend`, `stop`, `open`, `logs`,
`gui`, `menu`, `uninstall`, `autostart [on|off]`. Add `-y` to skip the confirmation before stop and
restart. Run `install` again after updating from an older launcher.

- **Start** runs `start_all.sh` in the background in its own session, so closing
  the menu or its terminal leaves Forven running. Output goes to
  `.tmp/logs/start_all.log`. The folder's `.venv` is activated if present, and
  `.env` is read as usual.
- During **preparing database**, Forven checks for upgrades and makes any
  required backup before opening the API and dashboard. A large database can
  take several minutes. Start and Restart wait for this step if it is already
  running. The launcher reports progress every 30 seconds and waits up to
  35 minutes for both services. If a backup fails, check the latest startup
  log entry and the archive connection before retrying.
- **Reload backend** asks the running supervisor to load the current backend
  code, as the in-app "Update & restart" action does. The dashboard stays up
  unless its dependencies changed. In that case the supervisor prepares the
  packages separately, restarts the dashboard and waits for it to respond
  before restarting the backend. Pending schema changes can trigger a verified backup
  inside the replacement backend before it opens its port. Live monitoring
  pauses during this step. The launcher waits for a new healthy listener
  and reports progress during long reloads. Repeating Reload while that
  worker is starting waits for it to finish.
- **Restart dashboard** restarts only the frontend dev server. A supervisor
  started before this launcher existed does not know this request yet; restart
  Forven once to load the new one.
- **Restart / Stop Forven** ask this folder's supervisor to shut down the
  services it started, including when it runs in a terminal window. If a
  listener remains on either port, the launcher reports its process ID and
  blocks the restart. Check which program owns the port before retrying.

### Start on boot

Forven does not start by itself after a reboot unless you turn it on:

```bash
./launcher.sh autostart on     # or menu option 9
./launcher.sh autostart        # is it on?
./launcher.sh autostart off
```

`autostart on` writes a systemd **user** service
(`~/.config/systemd/user/forven.service`) that runs `launcher.sh start` about
20 seconds after your service manager starts, and stops Forven gracefully at
shutdown. It also turns on lingering for your user (`loginctl enable-linger`),
so it starts at boot, before anyone logs in. If your system does not let you
turn on lingering yourself, it tells you the one `sudo` command that does;
until then Forven starts when you log in. Without systemd it adds an XDG
autostart entry instead, which starts Forven when the desktop session starts.
No root is needed for either. The service records the `PATH` it was turned on
from, so run `autostart on` again if you move Node, the venv or the `claude`
CLI. Rerun `autostart on` after upgrading an older systemd entry to pick up the
current startup timeout. Turning it on or off does not start or stop Forven now.

On Windows, the scheduled watchdog (`watchdog.ps1`, see its header) restarts
Forven when it is down, including after a reboot.

As on Windows, stop and restart do **not** close exchange positions. Only the
supervisor whose `start_all.sh` lives in this folder, and listeners whose working
folder is inside it, are touched; a port held by anything else is reported and
left alone.

Validation: `pytest tests/test_launcher_sh.py` drives the launcher against a
stand-in supervisor on free ports.

## Hyperliquid API wallet reminders

Forven's health monitor checks the separate API wallet saved in **Settings → Exchange**.
It looks up the public approval on the configured network and warns at 30 days,
7 days and 24 hours remaining. The alerts use your existing system warning and
risk notification settings. If Forven misses a deadline it sends the most urgent
current notice. An absent or expired approval triggers a critical alert.

The monitor retains the last known expiry during an outage. A failed lookup
does not establish that approval was revoked. If a check remains unavailable
for a day or the last known deadline passes while offline, verify approval on
Hyperliquid. After replacing the wallet, update the saved address and credentials.
The next check follows the new wallet automatically.

### Optional Linux desktop reminders

These reminders work while logged in to a graphical session even if Forven is
closed. They require `notify-send` and a systemd user manager. The example units
assume a checkout at `~/Projects/forven` and the default profile at `~/.forven`.
Adjust both paths before installing for a different setup.

```bash
mkdir -p "$HOME/.config/systemd/user"
install -m 0600 packaging/linux/forven-wallet-expiry.{service,timer} "$HOME/.config/systemd/user/"
systemctl --user daemon-reload
systemctl --user enable --now forven-wallet-expiry.timer
systemctl --user start forven-wallet-expiry.service
journalctl --user -u forven-wallet-expiry.service -n 5
```

The timer and backend share an hourly lookup and store separate reminder
receipts in `wallet-expiry.json` in the profile. The desktop check opens the
database read-only and uses no signing keys. To stop desktop reminders, run
`systemctl --user disable --now forven-wallet-expiry.timer`.
