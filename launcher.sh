#!/usr/bin/env bash
# Forven launcher for Linux: the counterpart of launcher.ps1 on Windows.
#
#   ./launcher.sh                  the launcher window (terminal menu without a desktop)
#   ./launcher.sh menu             the terminal menu
#   ./launcher.sh status           what is running
#   ./launcher.sh start            start Forven in the background
#   ./launcher.sh restart          stop everything, then start again
#   ./launcher.sh restart-backend  reload the backend on the current code
#   ./launcher.sh restart-frontend restart the dashboard dev server
#   ./launcher.sh stop             stop the services this checkout started
#   ./launcher.sh open             open the dashboard in the browser
#   ./launcher.sh logs             follow the supervisor log
#   ./launcher.sh install          add Forven to the applications menu
#   ./launcher.sh uninstall        remove it again
#   ./launcher.sh autostart on     start Forven by itself after the computer boots
#   ./launcher.sh autostart off    stop doing that
#   ./launcher.sh autostart        say whether it is on
#
# Add -y to skip the confirmation before stop/restart. Needs nothing beyond
# what start_all.sh already uses (bash, curl, and ss on Linux or lsof elsewhere).

if [ -z "${BASH_VERSION:-}" ]; then
	exec /usr/bin/env bash "$0" "$@"
fi

set -uo pipefail

DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" >/dev/null 2>&1 && pwd -P)"
cd "$DIR" || exit 1

if [[ -f "$DIR/.env" ]]; then
	set -a
	# shellcheck disable=SC1091
	source "$DIR/.env"
	set +a
fi

BACKEND_PORT="${FORVEN_PORT:-8003}"
BACKEND_STARTUP_GRACE_SECONDS=2100
FRONTEND_PORT="${FRONTEND_PORT:-5173}"
TMP_DIR="$DIR/.tmp"
LOG_DIR="$TMP_DIR/logs"
SUPERVISOR_LOG="$LOG_DIR/start_all.log"
BACKEND_REQUEST="$TMP_DIR/restart.request"
FRONTEND_REQUEST="$TMP_DIR/restart-frontend.request"
PROBE_HOST="127.0.0.1"
if [[ -n "${FORVEN_BIND_HOST:-${FORVEN_HOST:-}}" && "${FORVEN_BIND_HOST:-${FORVEN_HOST:-}}" != "127.0.0.1" ]]; then
	# The desktop launcher can still stop its supervisor when a new bind
	# setting is invalid. Never probe a different API in that case.
	if addresses="$(python3 -m forven.launcher_bind "$BACKEND_PORT")"; then
		read -r _ PROBE_HOST <<< "$addresses"
	else
		PROBE_HOST=""
	fi
fi
BACKEND_HEALTH_URL="http://${PROBE_HOST}:${BACKEND_PORT}/api/health"
FRONTEND_ROOT_URL="http://${PROBE_HOST}:${FRONTEND_PORT}/"
FRONTEND_HEALTH_URL="http://${PROBE_HOST}:${FRONTEND_PORT}/api/health"
DASHBOARD_URL="http://${PROBE_HOST}:${FRONTEND_PORT}"
DESKTOP_FILE="${XDG_DATA_HOME:-$HOME/.local/share}/applications/forven.desktop"
CONFIG_HOME="${XDG_CONFIG_HOME:-$HOME/.config}"
AUTOSTART_UNIT="forven.service"
AUTOSTART_UNIT_FILE="$CONFIG_HOME/systemd/user/$AUTOSTART_UNIT"
AUTOSTART_DESKTOP_FILE="$CONFIG_HOME/autostart/forven.desktop"
ASSUME_YES=0

info() { echo "[launcher] $*"; }
warn() { echo "[launcher][warn] $*" >&2; }

# Process lookups without lsof on Linux. lsof stats every mount at startup,
# so one frozen FUSE mount (gvfs, 2026-11-28 and 11-30) blocks every call
# forever and with it restart/status. ss and /proc never touch other mounts.
# Other systems (macOS) keep using lsof.
listener_pids() {
	local port="$1"
	if [[ -d /proc/self/fd ]] && command -v ss >/dev/null 2>&1; then
		ss -Hltnp "sport = :$port" 2>/dev/null | grep -o 'pid=[0-9]*' | cut -d= -f2 | sort -u || true
	else
		lsof -t -nP -iTCP:"$port" -sTCP:LISTEN 2>/dev/null || true
	fi
}

# --- Probes -----------------------------------------------------------------

http_ok() { [[ -n "$PROBE_HOST" ]] && curl -fsS --noproxy "*" -m 3 "$1" >/dev/null 2>&1; }

proc_cwd() { readlink "/proc/$1/cwd" 2>/dev/null || true; }

# True when PID is "bash start_all.sh" for THIS checkout's script (not an
# editor or tail that merely mentions the file, and not a second checkout).
is_supervisor() {
	local pid="$1" script
	local -a argv=()
	mapfile -d '' -t argv 2>/dev/null <"/proc/$pid/cmdline" || return 1
	((${#argv[@]} >= 2)) || return 1
	case "${argv[0]##*/}" in
		bash | sh) ;;
		*) return 1 ;;
	esac
	script="${argv[1]}"
	[[ "$script" == /* ]] || script="$(proc_cwd "$pid")/$script"
	[[ "$(readlink -f "$script" 2>/dev/null)" == "$DIR/start_all.sh" ]]
}

# PIDs of start_all.sh supervisors running from this checkout. Its subshells
# share the command line; keep only the top-most process.
supervisor_pids() {
	local -a found=()
	local pid
	for pid in $(pgrep -f 'start_all\.sh' 2>/dev/null); do
		[[ "$pid" == "$$" ]] && continue
		is_supervisor "$pid" && found+=("$pid")
	done
	for pid in "${found[@]:-}"; do
		[[ -z "$pid" ]] && continue
		local ppid
		ppid="$(ps -o ppid= -p "$pid" 2>/dev/null | tr -d ' ')"
		[[ " ${found[*]} " == *" $ppid "* ]] && continue
		echo "$pid"
	done
}

wait_for() {
	local label="$1" seconds="$2"
	shift 2
	local i
	for ((i = 0; i < seconds; i++)); do
		if "$@"; then
			return 0
		fi
		sleep 1
	done
	warn "$label did not happen within ${seconds}s"
	return 1
}

backend_up() { http_ok "$BACKEND_HEALTH_URL"; }
backend_down() { ! http_ok "$BACKEND_HEALTH_URL"; }
frontend_up() { http_ok "$FRONTEND_ROOT_URL"; }
frontend_proxy_up() { http_ok "$FRONTEND_HEALTH_URL"; }
no_supervisor() { [[ -z "$(supervisor_pids)" ]]; }
request_taken() { [[ ! -f "$1" ]]; }

# /api/health also returns HTTP 200 while workers are starting or degraded.
# Keep HTTP availability as the supervisor's liveness check. Show the actual
# status to the operator without printing the raw health response.
backend_health() {
	[[ -n "$PROBE_HOST" ]] || return 1
	curl -fsS --noproxy "*" -m 3 "$BACKEND_HEALTH_URL" 2>/dev/null | python3 -I -S -c '
import json, sys
body = sys.stdin.read().strip()
try:
    health = json.loads(body)
except ValueError:
    health = {"status": "ok"} if body == "ok" else None
if not isinstance(health, dict):
    print("unverified")
elif health.get("status") == "ok" and not health.get("issues"):
    print("healthy")
elif health.get("status") == "degraded":
    issues = health.get("issues")
    waiting = {"api task-worker heartbeat stale", "bot task-worker heartbeat stale", "scheduler heartbeat missing"}
    if isinstance(issues, list) and issues and all(isinstance(i, str) and i in waiting for i in issues):
        print("degraded (waiting for workers)")
    else:
        print("degraded")
else:
    print("unverified")
'
}

# start_all.sh runs this in the foreground before either port can open.
# Match only a direct child of this checkout's verified supervisor.
database_starting() {
	local pid
	for pid in $1; do
		if pgrep -P "$pid" -f '^([^ ]*/)?python3 -m forven db init$' >/dev/null 2>&1; then
			return 0
		fi
	done
	return 1
}

# During a reload uvicorn can spend minutes in startup before binding the
# port. Only recognize a direct child of this checkout's supervisor.
backend_initializing() {
	local pid
	[[ -z "$(listener_pids "$BACKEND_PORT")" ]] || return 1
	for pid in $1; do
		if pgrep -P "$pid" -f '^([^ ]*/)?python3 -m uvicorn .* forven\.api:app ' >/dev/null 2>&1; then
			return 0
		fi
	done
	return 1
}

backend_listeners_owned() {
	local supervisors=" ${1//$'\n'/ } " pid parent
	for pid in $2; do
		parent="$(ps -o ppid= -p "$pid" 2>/dev/null | tr -d ' ' || true)"
		[[ -n "$parent" ]] || return 1
		[[ "$supervisors" == *" $parent "* ]] && continue
		# Uvicorn workers can inherit the listener from the supervisor's child.
		parent="$(ps -o ppid= -p "$parent" 2>/dev/null | tr -d ' ' || true)"
		[[ -n "$parent" && "$supervisors" == *" $parent "* ]] || return 1
	done
}

# Removing a request only acknowledges receipt. A preparation failure may
# keep the previous listener healthy while no replacement has started.
wait_for_replacement() {
	local port="$1" old="$2" url="$3" request="$4" timeout="$5" pid current prior
	local slow_reload=0 began=$SECONDS elapsed next_update=30
	while ((SECONDS - began < timeout)); do
		# Already-running older supervisors write a failure marker after 60s
		# even while the replacement is still preparing the database.
		if [[ "$request" == "${BACKEND_REQUEST:-}" && -f "$request.failed" && "$slow_reload" == 0 ]] &&
			backend_initializing "$(supervisor_pids)"; then
			slow_reload=1
		fi
		if no_supervisor; then
			warn "Restart did not complete. Check $SUPERVISOR_LOG before retrying."
			return 1
		fi
		current="$(listener_pids "$port")"
		prior=""
		for pid in $current; do
			if [[ " $old " == *" $pid "* ]]; then prior=1; break; fi
		done
		if [[ -n "$current" && -z "$prior" ]] &&
			{ [[ ! -f "$request.failed" ]] ||
				{ [[ "$request" == "${BACKEND_REQUEST:-}" ]] &&
					backend_listeners_owned "$(supervisor_pids)" "$current"; }; } &&
			http_ok "$url"; then
			return 0
		fi
		if [[ -f "$request.failed" && "$slow_reload" == 0 ]]; then
			warn "Restart did not complete. Check $SUPERVISOR_LOG before retrying."
			return 1
		fi
		elapsed=$((SECONDS - began))
		if [[ "$request" == "${BACKEND_REQUEST:-}" ]] && ((elapsed >= next_update)); then
			info "Waiting for the replacement backend (${elapsed}s elapsed). A database upgrade can take several minutes."
			next_update=$((elapsed + 30))
		fi
		sleep 1
	done
	warn "No healthy replacement on port $port after ${timeout}s. Check $SUPERVISOR_LOG."
	return 1
}

cmd_status() {
	local sup backend frontend state
	sup="$(supervisor_pids | tr '\n' ' ')"
	backend="stopped"
	frontend="stopped"
	if state="$(backend_health)"; then
		backend="$state"
	elif [[ -n "$(listener_pids "$BACKEND_PORT")" ]]; then
		backend="starting / not answering"
	fi
	if frontend_up; then
		frontend="healthy"
	elif [[ -n "$(listener_pids "$FRONTEND_PORT")" ]]; then
		frontend="starting / not answering"
	fi
	if [[ "$backend" == stopped && "$frontend" == stopped ]] && database_starting "$sup"; then
		backend="preparing database"
		frontend="waiting for backend"
	elif [[ "$backend" == stopped ]] && backend_initializing "$sup"; then
		backend="starting / checking database"
	fi
	echo "Forven at $DIR"
	echo "  Supervisor: ${sup:-not running}"
	echo "  Backend   (:${BACKEND_PORT}): $backend"
	echo "  Dashboard (:${FRONTEND_PORT}): $frontend"
}

confirm() {
	[[ "$ASSUME_YES" == "1" ]] && return 0
	echo "$1 interrupts Forven workers and may briefly interrupt trade monitoring."
	echo "Open exchange positions are NOT closed. In-flight research recovers on startup."
	local answer
	read -r -p "Continue? [y/N] " answer
	[[ "$answer" =~ ^[Yy] ]]
}

# --- Actions ----------------------------------------------------------------

activate_venv() {
	[[ -n "${VIRTUAL_ENV:-}" ]] && return 0
	local candidate
	for candidate in "$DIR/.venv" "$DIR/venv"; do
		if [[ -f "$candidate/bin/activate" ]]; then
			# shellcheck disable=SC1091
			source "$candidate/bin/activate"
			return 0
		fi
	done
	warn "No .venv found in $DIR; using the system python3."
}

cmd_start() {
	local sup
	sup="$(supervisor_pids)"
	if [[ -n "$sup" ]]; then
		if backend_up && frontend_up && frontend_proxy_up; then
			info "Forven is already running. Use restart, restart-backend or restart-frontend."
			return 0
		fi
		info "A Forven supervisor is already running. Waiting for its startup checks."
		wait_for_startup
		return $?
	fi
	local port pids
	for port in "$BACKEND_PORT" "$FRONTEND_PORT"; do
		pids="$(listener_pids "$port" | tr '\n' ' ')"
		if [[ -n "$pids" ]]; then
			warn "Port $port is already in use (PID ${pids% }). Nothing was started."
			return 1
		fi
	done
	mkdir -p "$LOG_DIR"
	rm -f "$BACKEND_REQUEST" "$FRONTEND_REQUEST"
	(
		activate_venv
		echo "===== $(date '+%Y-%m-%d %H:%M:%S') started by launcher =====" >>"$SUPERVISOR_LOG"
		# Own session: closing the launcher or its terminal leaves Forven running.
		setsid nohup "$DIR/start_all.sh" >>"$SUPERVISOR_LOG" 2>&1 </dev/null &
	)
	info "Starting Forven in the background (log: $SUPERVISOR_LOG)..."
	wait_for_startup
}

wait_for_startup() {
	# Cover the pre-upgrade backup, schema work and the final health probes.
	local timeout="${BACKEND_STARTUP_GRACE_SECONDS:-2100}"
	local start=$SECONDS elapsed sup preparing=0 next_update=0
	while ((SECONDS - start < timeout)); do
		sup="$(supervisor_pids)"
		if [[ -n "$sup" ]] && backend_up && frontend_up && frontend_proxy_up; then
			report_backend_health "Forven is ready: $DASHBOARD_URL"
			return $?
		fi
		elapsed=$((SECONDS - start))
		if ((elapsed > 3)) && [[ -z "$sup" ]]; then
			warn "Startup stopped early. Last lines of the log:"
			tail -n 25 "$SUPERVISOR_LOG" >&2
			return 1
		fi
		if database_starting "$sup" || backend_initializing "$sup"; then
			if ((preparing == 0)); then
				info "Preparing the database. A verified backup before an upgrade can take several minutes."
				preparing=1
				next_update=$((elapsed + 30))
			elif ((elapsed >= next_update)); then
				info "Still preparing the database (${elapsed}s elapsed). The dashboard will start after the backend."
				next_update=$((elapsed + 30))
			fi
		elif ((preparing)) && [[ -n "$sup" ]]; then
			info "Waiting for the backend and dashboard to respond..."
			preparing=0
		fi
		sleep 1
	done
	warn "Forven did not become ready within ${timeout}s. Check $SUPERVISOR_LOG for current startup progress."
	return 1
}

report_backend_health() {
	local state began=$SECONDS
	while state="$(backend_health)"; do
		if [[ "$state" == healthy ]]; then
			info "$1"
			return 0
		fi
		if [[ "$state" != "degraded (waiting for workers)" ]] || ((SECONDS - began >= 30)); then
			warn "Backend is responding but health is $state. Check Diagnostics at $DASHBOARD_URL/diagnostics."
			return 0
		fi
		sleep 1
	done
	warn "Backend stopped responding during startup. Check $SUPERVISOR_LOG."
	return 1
}

cmd_stop() {
	local pids pid port grace="${FORVEN_STOP_GRACE_SECONDS:-45}"
	[[ "$grace" =~ ^[1-9][0-9]*$ ]] || { warn "Choose a positive shutdown timeout."; return 1; }
	pids="$(supervisor_pids)"
	if [[ -n "$pids" ]]; then
		info "Stopping the supervisor (PID $(echo $pids))..."
		for pid in $pids; do
			is_supervisor "$pid" && kill -TERM "$pid" 2>/dev/null || true
		done
		wait_for "Supervisor exit" "$((grace + 5))" no_supervisor || return 1
	fi
	# Never target uvicorn workers individually. Their supervisor owns the
	# graceful drain. A listener in this folder might not be a Forven service.
	for port in "$BACKEND_PORT" "$FRONTEND_PORT"; do
		pids="$(listener_pids "$port" | tr '\n' ' ')"
		if [[ -n "$pids" ]]; then
			warn "Port $port is still in use (PID ${pids% }). Verify the owner before restarting."
			return 1
		fi
	done
	info "Forven is stopped."
}

cmd_restart() {
	if database_starting "$(supervisor_pids)" || backend_initializing "$(supervisor_pids)"; then
		info "Startup is already in progress. Waiting for it to finish."
		wait_for_startup
		return $?
	fi
	cmd_stop || return 1
	cmd_start
}

# The supervisor polls for these request files every couple of seconds, so a
# reload works the same whether start_all.sh runs here or in a terminal window.
cmd_restart_backend() {
	if no_supervisor; then
		warn "Forven is not running, so there is no backend to reload. Use start."
		return 1
	fi
	if backend_initializing "$(supervisor_pids)" || database_starting "$(supervisor_pids)"; then
		info "Backend startup is already in progress. Waiting for it to finish."
		wait_for_startup
		return $?
	fi
	mkdir -p "$TMP_DIR"
	local prior
	prior="$(listener_pids "$BACKEND_PORT" | tr '\n' ' ')"
	rm -f "$BACKEND_REQUEST.failed" || return 1
	echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) launcher restart-backend" >"$BACKEND_REQUEST"
	info "Asked the supervisor to reload the backend..."
	if ! wait_for "Supervisor picking up the request" 20 request_taken "$BACKEND_REQUEST"; then
		rm -f "$BACKEND_REQUEST"
		return 1
	fi
	wait_for_replacement "$BACKEND_PORT" "$prior" "$BACKEND_HEALTH_URL" "$BACKEND_REQUEST" "$BACKEND_STARTUP_GRACE_SECONDS" || return 1
	report_backend_health "Backend reloaded and healthy."
}

cmd_restart_frontend() {
	if no_supervisor; then
		warn "Forven is not running. Use start."
		return 1
	fi
	mkdir -p "$TMP_DIR"
	local prior
	prior="$(listener_pids "$FRONTEND_PORT" | tr '\n' ' ')"
	rm -f "$FRONTEND_REQUEST.failed" || return 1
	echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) launcher restart-frontend" >"$FRONTEND_REQUEST"
	info "Asked the supervisor to restart the dashboard..."
	if ! wait_for "Supervisor picking up the request" 20 request_taken "$FRONTEND_REQUEST"; then
		rm -f "$FRONTEND_REQUEST"
		warn "This supervisor is older than the launcher; use restart once to load the new one."
		return 1
	fi
	wait_for_replacement "$FRONTEND_PORT" "$prior" "$FRONTEND_ROOT_URL" "$FRONTEND_REQUEST" 120 || return 1
	info "Dashboard restarted: $DASHBOARD_URL"
}

cmd_open() {
	[[ -n "$PROBE_HOST" ]] || { warn "Check the launcher address before opening the dashboard."; return 1; }
	if command -v xdg-open >/dev/null 2>&1; then
		xdg-open "$DASHBOARD_URL" >/dev/null 2>&1 &
	elif [[ "$(uname -s)" == "Darwin" ]]; then
		open "$DASHBOARD_URL" >/dev/null 2>&1 &
	else
		info "Open $DASHBOARD_URL in your browser."
	fi
}

cmd_logs() {
	info "Following the logs (Ctrl+C to stop following; Forven keeps running)."
	local -a files=()
	local f
	for f in "$SUPERVISOR_LOG" "$LOG_DIR/unified_backend.log"; do
		[[ -f "$f" ]] && files+=("$f")
	done
	if ((${#files[@]} == 0)); then
		info "No logs yet in $LOG_DIR"
		return 0
	fi
	# Ctrl+C ends tail only, not the launcher menu.
	trap 'true' INT
	tail -n 40 -F "${files[@]}"
	trap - INT
}

# The window needs PyGObject from the system Python (preinstalled on GNOME
# desktops such as Ubuntu). A project venv does not see it, so try the system
# interpreter first.
gui_python() {
	[[ -f "$DIR/scripts/launcher_gtk.py" && -r "$DIR/scripts/launcher_gtk.py" ]] || return 1
	[[ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]] || return 1
	local py
	for py in "${FORVEN_GUI_PYTHON:-}" /usr/bin/python3 python3; do
		[[ -n "$py" ]] || continue
		command -v "$py" >/dev/null 2>&1 || continue
		if "$py" -c 'import gi; gi.require_version("Gtk", "3.0"); from gi.repository import Gtk; raise SystemExit(0 if Gtk.init_check()[0] else 1)' >/dev/null 2>&1; then
			echo "$py"
			return 0
		fi
	done
	return 1
}

cmd_gui() {
	local py
	if ! py="$(gui_python)"; then
		warn "GTK 3 or the desktop display is unavailable. Opening the terminal menu."
		menu
		return
	fi
	exec "$py" "$DIR/scripts/launcher_gtk.py"
}

cmd_install() {
	local icon="$DIR/packaging/linux/forven.svg" exec_line terminal entry
	mkdir -p "$(dirname "$DESKTOP_FILE")" || return 1
	if gui_python >/dev/null; then
		exec_line="\"$DIR/launcher.sh\" gui"
		terminal=false
	else
		# The terminal menu also works in source archives without the GUI.
		exec_line="\"$DIR/launcher.sh\" menu"
		terminal=true
	fi
	entry="$(mktemp "$DESKTOP_FILE.XXXXXX")" || return 1
	if ! cat >"$entry" <<EOF
[Desktop Entry]
Type=Application
Name=Forven
Comment=Start, stop and restart Forven
Exec=$exec_line
Path=$DIR
Icon=$icon
Terminal=$terminal
StartupWMClass=forven
Categories=Office;Finance;
EOF
	then
		rm -f "$entry"
		return 1
	fi
	if ! chmod +x "$entry" "$DIR/launcher.sh" || ! mv -f "$entry" "$DESKTOP_FILE"; then
		rm -f "$entry"
		return 1
	fi
	command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database "$(dirname "$DESKTOP_FILE")" >/dev/null 2>&1
	info "Added Forven to your applications menu ($DESKTOP_FILE)."
	[[ "$terminal" == "true" ]] && info "The desktop window is unavailable, so it opens the terminal menu."
	info "Search for \"Forven\" in your apps; right-click it to add it to the dock or favorites."
}

cmd_uninstall() {
	rm -f "$DESKTOP_FILE" || return 1
	info "Removed $DESKTOP_FILE"
}

# --- Start on boot ----------------------------------------------------------
#
# Preferred: a systemd user service that runs "launcher.sh start" when the
# user's service manager starts. With lingering on (loginctl enable-linger,
# which a user may turn on for themselves on Ubuntu/Fedora/Debian), that
# manager starts at boot, before anyone logs in. Without systemd, an XDG
# autostart entry starts Forven when the desktop session starts. Neither needs
# root. The unit records the PATH this was turned on from, so Node, the venv
# tools and the claude CLI are found the same way as from a terminal.

user_systemd_ok() {
	command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1
}

linger_on() {
	command -v loginctl >/dev/null 2>&1 || return 1
	[[ "$(loginctl show-user "$(id -un)" -p Linger --value 2>/dev/null)" == "yes" ]]
}

autostart_mode() {
	case "${FORVEN_AUTOSTART_MODE:-}" in
		systemd | xdg) echo "$FORVEN_AUTOSTART_MODE"; return ;;
	esac
	if user_systemd_ok; then echo systemd; else echo xdg; fi
}

write_autostart_entry() {
	local target="$1" draft
	mkdir -p "$(dirname "$target")" || return 1
	draft="$(mktemp "$target.XXXXXX")" || return 1
	if cat >"$draft" && mv -fT "$draft" "$target"; then
		return 0
	fi
	rm -f "$draft"
	return 1
}

autostart_on() {
	local mode backup=""
	mode="$(autostart_mode)"
	if [[ ! -x "$DIR/launcher.sh" ]] && ! chmod +x "$DIR/launcher.sh"; then
		warn "Could not make the launcher executable. Start on boot was not changed."
		return 1
	fi
	if [[ "$mode" == "systemd" ]]; then
		if [[ -e "$AUTOSTART_UNIT_FILE" || -L "$AUTOSTART_UNIT_FILE" ]]; then
			if [[ -d "$AUTOSTART_UNIT_FILE" ]] || ! backup="$(mktemp "$AUTOSTART_UNIT_FILE.old.XXXXXX")"; then
				warn "Could not preserve the existing startup unit. Start on boot was not changed."
				return 1
			fi
			if ! cp -a "$AUTOSTART_UNIT_FILE" "$backup"; then
				rm -f "$backup"
				warn "Could not preserve the existing startup unit. Start on boot was not changed."
				return 1
			fi
		fi
		if ! write_autostart_entry "$AUTOSTART_UNIT_FILE" <<EOF
# Written by "launcher.sh autostart on"; remove with "launcher.sh autostart off".
[Unit]
Description=Forven (start after boot)

[Service]
Type=oneshot
RemainAfterExit=yes
WorkingDirectory=$DIR
Environment="PATH=${PATH//%/%%}"
# Give the network a moment after boot; startup also retries on its own.
ExecStartPre=/bin/sleep 20
ExecStart="$DIR/launcher.sh" start
# Stop gracefully when the machine shuts down.
ExecStop="$DIR/launcher.sh" -y stop
# "launcher.sh start" leaves Forven running in its own session; keep it
# running when this one-shot unit's start command exits.
KillMode=process
TimeoutStartSec=$((BACKEND_STARTUP_GRACE_SECONDS + 60))
TimeoutStopSec=120

[Install]
WantedBy=default.target
EOF
		then
			[[ -z "$backup" ]] || rm -f "$backup"
			warn "Could not write the startup unit. Start on boot was not changed."
			return 1
		fi
		if ! systemctl --user daemon-reload || ! systemctl --user enable "$AUTOSTART_UNIT" >/dev/null 2>&1; then
			if [[ -n "$backup" ]]; then
				mv -fT "$backup" "$AUTOSTART_UNIT_FILE" || warn "Could not restore the old startup unit from $backup."
			else
				rm -f "$AUTOSTART_UNIT_FILE" || warn "Could not remove the incomplete startup unit."
			fi
			systemctl --user daemon-reload >/dev/null 2>&1 || true
			warn "Could not enable $AUTOSTART_UNIT. Check your user systemd service."
			return 1
		fi
		[[ -z "$backup" ]] || rm -f "$backup"
		if ! rm -f "$AUTOSTART_DESKTOP_FILE"; then
			warn "Systemd startup is enabled, but could not remove the old desktop startup entry."
			return 1
		fi
		info "Forven will start by itself ($AUTOSTART_UNIT_FILE)."
		if linger_on || loginctl --no-ask-password enable-linger "$(id -un)" >/dev/null 2>&1; then
			info "It starts at boot, even before you log in."
		else
			warn "It starts when you log in. To start it at boot before anyone logs in, run: sudo loginctl enable-linger $(id -un)"
		fi
		info "This does not start Forven now; use \"./launcher.sh start\" for that."
	else
		if ! write_autostart_entry "$AUTOSTART_DESKTOP_FILE" <<EOF
[Desktop Entry]
Type=Application
Name=Forven
Comment=Start Forven after logging in (launcher.sh autostart off removes this)
Exec="$DIR/launcher.sh" start
Path=$DIR
Terminal=false
X-GNOME-Autostart-enabled=true
EOF
		then
			warn "Could not write the desktop startup entry. Start on boot was not changed."
			return 1
		fi
		info "Forven will start when you log in to the desktop ($AUTOSTART_DESKTOP_FILE)."
		info "systemd user services are not available here, so it cannot start before you log in."
	fi
}

autostart_off() {
	local removed=0 failed=0
	if [[ -f "$AUTOSTART_UNIT_FILE" ]]; then
		if command -v systemctl >/dev/null 2>&1; then
			systemctl --user disable "$AUTOSTART_UNIT" >/dev/null 2>&1 || true
		fi
		if rm -f "$AUTOSTART_UNIT_FILE"; then
			command -v systemctl >/dev/null 2>&1 && systemctl --user daemon-reload >/dev/null 2>&1
			removed=1
		else
			warn "Could not remove the systemd startup entry at $AUTOSTART_UNIT_FILE."
			failed=1
		fi
	fi
	if [[ -f "$AUTOSTART_DESKTOP_FILE" ]]; then
		if rm -f "$AUTOSTART_DESKTOP_FILE"; then
			removed=1
		else
			warn "Could not remove the desktop startup entry at $AUTOSTART_DESKTOP_FILE."
			failed=1
		fi
	fi
	((failed == 0)) || return 1
	if ((removed)); then
		info "Forven will no longer start by itself. It keeps running now if it is running."
	else
		info "Start on boot was already off."
	fi
	# Lingering is left as it is: other user services may rely on it.
}

autostart_status() {
	if [[ -f "$AUTOSTART_UNIT_FILE" ]]; then
		if linger_on; then
			info "Start on boot: on (systemd user service, starts at boot)."
		else
			info "Start on boot: on (systemd user service, starts when you log in; lingering is off)."
		fi
	elif [[ -f "$AUTOSTART_DESKTOP_FILE" ]]; then
		info "Start on boot: on (starts when you log in to the desktop)."
	else
		info "Start on boot: off. Turn it on with \"./launcher.sh autostart on\"."
	fi
}

cmd_autostart() {
	case "${1:-status}" in
		on | enable) autostart_on ;;
		off | disable) autostart_off ;;
		status) autostart_status ;;
		*)
			warn "Use: ./launcher.sh autostart [on|off|status]"
			return 2
			;;
	esac
}

autostart_is_on() { [[ -f "$AUTOSTART_UNIT_FILE" || -f "$AUTOSTART_DESKTOP_FILE" ]]; }

menu() {
	local choice
	while true; do
		echo
		echo "==== FORVEN LAUNCHER ===="
		cmd_status
		echo
		echo "  1) Open dashboard        5) Restart dashboard"
		echo "  2) Start Forven          6) Stop Forven"
		echo "  3) Restart Forven        7) Follow logs"
		echo "  4) Reload backend        8) Refresh status"
		if autostart_is_on; then
			echo "  9) Start on boot: on (turn off)"
		else
			echo "  9) Start on boot: off (turn on)"
		fi
		echo "  q) Quit (Forven keeps running)"
		read -r -p "> " choice || return 0
		case "$choice" in
			1) cmd_open ;;
			2) cmd_start ;;
			3) confirm "Restarting Forven" && cmd_restart ;;
			4) confirm "Reloading the backend" && cmd_restart_backend ;;
			5) cmd_restart_frontend ;;
			6) confirm "Stopping Forven" && cmd_stop ;;
			7) cmd_logs ;;
			8 | "") ;;
			9) if autostart_is_on; then autostart_off; else autostart_on; fi ;;
			q | Q) return 0 ;;
			*) echo "Pick 1-9 or q." ;;
		esac
	done
}

usage() { sed -n '2,21p' "$DIR/launcher.sh" | sed 's/^# \{0,1\}//'; }

main() {
	if [[ "$(uname -s)" != "Linux" ]]; then
		warn "launcher.sh is for Linux. On Windows use ForvenLauncher.exe; elsewhere run start_all.sh."
		exit 1
	fi
	local -a args=()
	local a
	for a in "$@"; do
		case "$a" in
			-y | --yes) ASSUME_YES=1 ;;
			*) args+=("$a") ;;
		esac
	done
	local default="menu"
	gui_python >/dev/null && default="gui"
	case "${args[0]:-$default}" in
		menu) menu ;;
		gui) cmd_gui ;;
		status) cmd_status ;;
		start) cmd_start ;;
		stop) confirm "Stopping Forven" && cmd_stop ;;
		restart) confirm "Restarting Forven" && cmd_restart ;;
		restart-backend | reload) confirm "Reloading the backend" && cmd_restart_backend ;;
		restart-frontend) cmd_restart_frontend ;;
		open) cmd_open ;;
		logs) cmd_logs ;;
		install) cmd_install ;;
		uninstall) cmd_uninstall ;;
		autostart) cmd_autostart "${args[1]:-status}" ;;
		help | -h | --help) usage ;;
		*)
			usage
			exit 2
			;;
	esac
}

# Finish this revision even when the script changes during startup.
{ main "$@"; exit "$?"; }
