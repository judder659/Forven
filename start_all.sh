#!/usr/bin/env bash

if [ -z "${BASH_VERSION:-}" ]; then
	exec /usr/bin/env bash "$0" "$@"
fi

set -euo pipefail

# Read the supervisor as one command before any blocking checks. An in-place
# update during a long backup must not splice new shell code into this run.
{

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" >/dev/null 2>&1 && pwd)"
cd "$DIR"

# Load local env overrides if present.
if [[ -f "$DIR/.env" ]]; then
	set -a
	# shellcheck disable=SC1091
	source "$DIR/.env"
	set +a
fi

export PYTHONPATH="$DIR${PYTHONPATH:+:${PYTHONPATH}}"
UVICORN_APP_DIR="$DIR"

BACKEND_PORT="${FORVEN_PORT:-8003}"
BACKEND_WORKERS="${BACKEND_WORKERS:-2}"
BACKEND_STARTUP_GRACE_SECONDS=2100
FRONTEND_PORT="${FRONTEND_PORT:-5173}"
# Never give Vite a broader listener than the API it proxies.
if ! addresses="$(python3 -m forven.launcher_bind "$BACKEND_PORT")"; then
	echo "[start_all][error] Check Python and the service addresses. No service was started." >&2
	exit 1
fi
read -r BACKEND_HOST PROBE_HOST <<< "$addresses"
[[ -n "$BACKEND_HOST" && -n "$PROBE_HOST" ]] || exit 1
export FORVEN_BIND_HOST="$BACKEND_HOST"
FRONTEND_HOST="$BACKEND_HOST"
START_BOT="${START_BOT:-1}"
FORVEN_ENABLE_REGIME_LAB="${FORVEN_ENABLE_REGIME_LAB:-0}"
case "$(printf '%s' "$FORVEN_ENABLE_REGIME_LAB" | tr '[:upper:]' '[:lower:]')" in
	1|true|yes|on) FORVEN_ENABLE_REGIME_LAB="1" ;;
	*) FORVEN_ENABLE_REGIME_LAB="0" ;;
esac
export FORVEN_ENABLE_REGIME_LAB
export VITE_ENABLE_REGIME_LAB="${VITE_ENABLE_REGIME_LAB:-$FORVEN_ENABLE_REGIME_LAB}"
START_LAB_WORKER="${START_LAB_WORKER:-$FORVEN_ENABLE_REGIME_LAB}"
START_DAEMON="${START_DAEMON:-0}"
FORCE_RESTART="${FORCE_RESTART:-1}"
TMP_DIR="$DIR/.tmp"
LOG_DIR="$TMP_DIR/logs"

mkdir -p "$TMP_DIR" "$LOG_DIR"

BACKEND_LOG="$LOG_DIR/unified_backend.log"
FRONTEND_LOG="$LOG_DIR/unified_frontend.log"
BOT_LOG="$LOG_DIR/forven_bot.log"
LAB_WORKER_LOG="$LOG_DIR/forven_lab_worker.log"
DAEMON_LOG="$LOG_DIR/forven_daemon.log"

BACKEND_HEALTH_URL="http://${PROBE_HOST}:${BACKEND_PORT}/api/health"
FRONTEND_HEALTH_URL="http://${PROBE_HOST}:${FRONTEND_PORT}/api/health"
FRONTEND_ROOT_URL="http://${PROBE_HOST}:${FRONTEND_PORT}/"
FORVEN_HEALTH_URL="http://${PROBE_HOST}:${BACKEND_PORT}/api/health"

export FORVEN_CLIENT_BASE="${FORVEN_CLIENT_BASE:-http://${PROBE_HOST}:${BACKEND_PORT}}"

PIDS=()
BOT_PID=""
LAB_WORKER_PID=""
DAEMON_PID=""

info() { echo "[start_all] $*"; }
warn() { echo "[start_all][warn] $*"; }
die() { echo "[start_all][error] $*" >&2; exit 1; }

# Use a stable advisory lock independent of service ports and DB migration.
# The child inherits the open file description, so the lock stays with the
# supervisor after the check exits. Never unlink the lock file.
claim_supervisor_lock() {
	exec 9<>"$TMP_DIR/supervisor.lock" || die "Could not open the supervisor lock."
	if python3 -c '
import fcntl
import sys

try:
    fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.exit(3)
'; then
		return 0
	elif [[ "$?" == "3" ]]; then
		die "Another Forven supervisor is active or starting for this checkout."
	else
		die "Could not claim the supervisor lock. Check the checkout directory before retrying."
	fi
}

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

# A numeric PID, lock file or listening port is not proof of ownership.
# Only signal a tracked direct child of this supervisor. Its parent process
# owns orderly shutdown of uvicorn workers and the runtime.
is_supervised_child() {
	local pid="$1" parent
	[[ "$pid" =~ ^[1-9][0-9]*$ ]] || return 1
	parent="$(ps -o ppid= -p "$pid" 2>/dev/null | tr -d ' ' || true)"
	[[ "$parent" == "$$" ]]
}

cleanup() {
	local pid running waited=0 grace="${FORVEN_STOP_GRACE_SECONDS:-45}"
	[[ "$grace" =~ ^[1-9][0-9]{0,4}$ ]] || grace=45
	trap '' INT TERM
	for pid in "${PIDS[@]:-}"; do
		if is_supervised_child "$pid"; then
			kill -TERM "$pid" 2>/dev/null || true
		fi
	done
	while ((waited < grace)); do
		running=""
		for pid in "${PIDS[@]:-}"; do
			if is_supervised_child "$pid"; then running=1; break; fi
		done
		[[ -z "$running" ]] && return 0
		sleep 1
		waited=$((waited + 1))
	done
	for pid in "${PIDS[@]:-}"; do
		if is_supervised_child "$pid"; then
			warn "PID $pid is still shutting down. Check its log before restarting."
		fi
	done
}
trap cleanup EXIT
# Exit on Ctrl+C or a stop request (launcher.sh stop); the EXIT trap stops children.
trap 'exit 130' INT
trap 'exit 143' TERM

wait_for_http() {
	local url="${1:?wait_for_http requires a URL}"
	local label="${2:-HTTP check}"
	local timeout="${3:-60}"
	local began=$SECONDS elapsed next_update=30 pid="${BACKEND_PID:-}"
	if [[ "$url" == "$FRONTEND_ROOT_URL" || "$url" == "$FRONTEND_HEALTH_URL" ]]; then
		pid="${FRONTEND_PID:-}"
	fi
	while ((SECONDS - began < timeout)); do
		if ! is_supervised_child "$pid"; then
			warn "$label stopped during startup. Check the service log."
			return 1
		fi
		if curl -fsS --noproxy "*" -m 3 "$url" >/dev/null 2>&1; then
			info "$label is responding ($url)"
			return 0
		fi
		elapsed=$((SECONDS - began))
		if [[ "$url" == "$BACKEND_HEALTH_URL" ]] && ((elapsed >= next_update)); then
			info "Waiting for backend startup (${elapsed}s elapsed). Check $BACKEND_LOG for database preparation progress."
			next_update=$((elapsed + 30))
		fi
		sleep 1
	done
	return 1
}

module_available() {
	python3 -c 'import importlib.util, sys; sys.exit(0 if importlib.util.find_spec(sys.argv[1]) else 1)' "$1"
}

# Keep the previous backend log instead of truncating it, like start_all.ps1's
# Move-LogAside: a reload used to overwrite unified_backend.log and lose the
# evidence of whatever the reload was meant to fix (2026-10-29/30).
move_log_aside() {
	local path="$1" keep="${2:-10}" stamp rotated
	if [[ -s "$path" ]]; then
		stamp="$(date +%Y%m%d-%H%M%S)"
		rotated="${path}.${stamp}"
		[[ -e "$rotated" ]] && rotated="${rotated}-$$"
		mv -f "$path" "$rotated" 2>/dev/null || true
	fi
	# Prune the oldest rotations past $keep (names sort by timestamp).
	local old
	while IFS= read -r old; do
		rm -f "$old" 2>/dev/null || true
	done < <(ls -1 "${path}".* 2>/dev/null | sort -r | awk -v keep="$keep" 'NR > keep')
}

require_free_port() {
	local port="$1"
	if [[ ! "$port" =~ ^[1-9][0-9]{0,4}$ ]] || ((port > 65535)); then
		die "Invalid service port. Choose an integer from 1 to 65535."
	fi
	if [[ -n "$(listener_pids "$port")" ]] || {
		command -v ss >/dev/null 2>&1 && [[ -n "$(ss -Hltn "sport = :$port" 2>/dev/null)" ]];
	}; then
		die "Port $port is in use. Stop the owning service or choose another port. Nothing was stopped."
	fi
}

kill_port_listener() {
	local port="$1" pid waited=0 grace="${FORVEN_STOP_GRACE_SECONDS:-45}"
	if [[ "$port" == "$BACKEND_PORT" ]]; then
		pid="${BACKEND_PID:-}"
	else
		pid="${FRONTEND_PID:-}"
	fi
	if is_supervised_child "$pid"; then
		kill -TERM "$pid" 2>/dev/null || true
		while is_supervised_child "$pid" && ((waited < grace)); do
			sleep 1
			waited=$((waited + 1))
		done
		if is_supervised_child "$pid"; then
			die "PID $pid is still shutting down. Check its log before restarting."
		fi
		if [[ "$port" == "$BACKEND_PORT" ]]; then
			stop_orphaned_backend_workers
		fi
	fi
	require_free_port "$port"
}

# A backend worker whose uvicorn parent is gone (reparented to init, systemd
# --user or launchd) serves nothing and runs old code. Stop any from this
# checkout. Only multiprocessing spawn children and the runtime process
# (forven.runtime_host, which normally exits with its API worker) qualify:
# sandbox strategy workers and bot runners are started with -m and are left alone.
stop_orphaned_backend_workers() {
	local pid ppid cmd parent_name cwd orphans=""
	while read -r pid ppid cmd; do
		[[ -z "$pid" ]] && continue
		case "$cmd" in
			*"multiprocessing.spawn import spawn_main"* | *"-m forven.runtime_host"*) ;;
			*) continue ;;
		esac
		if [[ "$ppid" != "1" ]]; then
			parent_name="$(ps -o comm= -p "$ppid" 2>/dev/null | tr -d ' ')"
			case "$parent_name" in
				*systemd | *launchd | init) ;;
				*) continue ;;
			esac
		fi
		if [[ -d /proc/self/fd ]]; then
			cwd="$(readlink "/proc/$pid/cwd" 2>/dev/null || true)"
		else
			cwd="$(lsof -a -p "$pid" -d cwd -Fn 2>/dev/null | sed -n 's/^n//p' | head -n 1)"
		fi
		[[ "$cwd" == "$DIR" ]] || continue
		orphans="$orphans $pid"
	done < <(ps -ww -eo pid=,ppid=,command= 2>/dev/null)
	[[ -z "$orphans" ]] && return 0
	for pid in $orphans; do
		warn "Stopping orphaned backend worker PID ${pid} (its server had already exited)"
		kill "$pid" 2>/dev/null || true
	done
	# A reparented process is not our child. A later PID lookup cannot
	# confirm identity, so never escalate to SIGKILL on this snapshot.
	sleep 1
	return 0
}

get_lab_worker_status_line() {
	python3 -c 'from forven.lab_worker_service import get_lab_worker_status; s = get_lab_worker_status(); w = s.get("worker") or {}; print("%d|%s" % (bool(s.get("active")), w.get("pid") or ""))'
}

claim_supervisor_lock
startup_restart_request=""
if [[ -f "$TMP_DIR/restart.request" ]]; then
	startup_restart_request="$(python3 -m forven.launcher_restart observe "$TMP_DIR/restart.request")" || startup_restart_request=""
fi
info "Checking service ports..."
[[ "$BACKEND_PORT" != "$FRONTEND_PORT" ]] || die "Choose different API and dashboard ports."
[[ "${FORVEN_STOP_GRACE_SECONDS:-45}" =~ ^[1-9][0-9]{0,4}$ ]] || die "Choose a positive shutdown timeout."
require_free_port "$BACKEND_PORT"
require_free_port "$FRONTEND_PORT"

info "Starting backend on port ${BACKEND_PORT}..."
BACKEND_MODULE="forven.api:app"
if ! module_available "forven.api"; then
	die "Required backend module not found: ${BACKEND_MODULE}"
fi

# Dependency completeness is driven by pyproject (the single source of truth) via
# the preflight module, so a missing lazily-imported dep (feedparser, trafilatura,
# yt-dlp, ...) is caught HERE at boot instead of mid-operation. Self-heal once,
# then re-verify and fail loudly if still unsatisfied.
info "Verifying declared Python dependencies..."
if ! python3 -m forven.preflight; then
	warn "Dependency preflight reported gaps; attempting 'pip install -e .'"
	if ! python3 -m pip install -e . ; then
		die "pip install -e . failed; resolve dependencies and retry."
	fi
	if ! python3 -m forven.preflight; then
		die "Backend dependencies still unsatisfied after install (see preflight output)."
	fi
fi

# Fail once with guidance instead of letting a multi-worker supervisor
# continually respawn children against a rejected bind or incomplete schema.
if ! python3 -c 'from forven.api_security import assert_auth_keys_configured; assert_auth_keys_configured()'; then
	die "Check FORVEN_BIND_HOST and both API keys. No service was started."
fi
if ! python3 -m forven.frontend_deps verify; then
	die "Dashboard preflight failed. No service was started."
fi
info "Preparing the database before starting services. A pre-upgrade backup can take several minutes."
if ! python3 -m forven db init 9>&-; then
	die "Database startup failed. Check storage, permissions and the migration log before retrying."
fi

move_log_aside "$BACKEND_LOG"
python3 -m uvicorn --app-dir "$UVICORN_APP_DIR" "$BACKEND_MODULE" --host "$BACKEND_HOST" --port "$BACKEND_PORT" --workers "$BACKEND_WORKERS" > "$BACKEND_LOG" 2>&1 9>&- &
BACKEND_PID=$!
PIDS+=("$BACKEND_PID")

if ! wait_for_http "$BACKEND_HEALTH_URL" "Backend" "$BACKEND_STARTUP_GRACE_SECONDS"; then
	tail -n 80 "$BACKEND_LOG" || true
	die "Backend failed health check"
fi

info "Waiting 2s for backend warm-up..."
sleep 2

if [[ "$START_BOT" == "1" ]]; then
	# The gateway is optional. A fresh installation has no token yet.
	if python3 -c '
from forven.bot import get_bot_token
try:
    get_bot_token()
except ValueError:
    raise SystemExit(3)
'; then
		:
	elif [[ "$?" == "3" ]]; then
		info "Discord is not connected. Add a token in Settings if you want the optional gateway."
		START_BOT=0
	else
		die "Could not read the Discord configuration. Check profile access or use START_BOT=0."
	fi
fi

if [[ "$START_BOT" == "1" ]]; then
	info "Starting Forven Discord Bot..."
	BOT_MODULE="forven.bot"
	if ! module_available "$BOT_MODULE"; then
		die "Required bot module not found: ${BOT_MODULE}"
	fi
	python3 -m forven bot start > "$BOT_LOG" 2>&1 9>&- &
	BOT_PID=$!
	PIDS+=("$BOT_PID")
	sleep 1
	if ! kill -0 "$BOT_PID" 2>/dev/null; then
		tail -n 80 "$BOT_LOG" || true
		die "Discord bot exited during startup"
	fi
fi

if [[ "$START_LAB_WORKER" == "1" ]]; then
	status_line="$(get_lab_worker_status_line)"
	active="${status_line%%|*}"
	pid="${status_line##*|}"
	if [[ "$active" == "1" && "$pid" =~ ^[1-9][0-9]*$ ]]; then
		if [[ "$FORCE_RESTART" == "1" ]]; then
			die "A Regime Lab worker is already active. Stop it first or set FORCE_RESTART=0 to reuse it."
		fi
		info "Reusing healthy Regime Lab worker (PID $pid)..."
	else
		info "Starting Regime Lab worker..."
		python3 -m forven lab worker > "$LAB_WORKER_LOG" 2>&1 9>&- &
		LAB_WORKER_PID=$!
		PIDS+=("$LAB_WORKER_PID")
		sleep 2
		status_line="$(get_lab_worker_status_line)"
		active="${status_line%%|*}"
		if [[ "$active" != "1" ]]; then
			tail -n 80 "$LAB_WORKER_LOG" || true
			die "Regime Lab worker exited during startup"
		fi
	fi
fi

if [[ "$START_DAEMON" == "1" ]]; then
	info "Starting Forven daemon (data/risk loop)..."
	DAEMON_MODULE="forven"
	if ! module_available "$DAEMON_MODULE"; then
		die "Required daemon module not found: ${DAEMON_MODULE}"
	fi
	python3 -m "$DAEMON_MODULE" daemon start > "$DAEMON_LOG" 2>&1 9>&- &
	DAEMON_PID=$!
	PIDS+=("$DAEMON_PID")
	sleep 2
	if ! kill -0 "$DAEMON_PID" 2>/dev/null; then
		tail -n 80 "$DAEMON_LOG" || true
		die "Daemon exited during startup"
	fi
fi

start_frontend() {
	info "Starting frontend on port ${FRONTEND_PORT}..."
	(
		cd "$DIR/frontend"
		unset FORVEN_API_KEY FORVEN_OPERATOR_KEY
		if [[ ! -f .svelte-kit/tsconfig.json ]]; then
			node node_modules/@sveltejs/kit/svelte-kit.js sync || exit 1
		fi
		# Exec the same dev entry as package.json so Vite itself receives
		# TERM. An npm wrapper can exit first and leave a live dashboard.
		exec node "$DIR/frontend/node_modules/vite/bin/vite.js" dev --config vite.config.ts --host "$FRONTEND_HOST" --port "$FRONTEND_PORT" --strictPort
	) > "$FRONTEND_LOG" 2>&1 9>&- &
	FRONTEND_PID=$!
	PIDS+=("$FRONTEND_PID")
}
start_frontend

if ! wait_for_http "$FRONTEND_ROOT_URL" "Frontend page"; then
	tail -n 80 "$FRONTEND_LOG" || true
	die "Frontend failed health check"
fi

if ! wait_for_http "$FRONTEND_HEALTH_URL" "Frontend->Backend proxy"; then
	tail -n 80 "$FRONTEND_LOG" || true
	die "Frontend cannot reach backend via /api proxy"
fi

if ! wait_for_http "$FORVEN_HEALTH_URL" "Backend"; then
	tail -n 80 "$BACKEND_LOG" || true
	die "Backend is not healthy"
fi

if [[ -n "$startup_restart_request" ]]; then
	python3 -m forven.launcher_restart complete "$TMP_DIR/restart.request" "$startup_restart_request" ||
		warn "Could not reconcile the restart request from before startup. Check the launcher log."
fi
info "Ready:"
info "  Frontend: http://${PROBE_HOST}:${FRONTEND_PORT}"
info "  Backend:  http://${PROBE_HOST}:${BACKEND_PORT}"
[[ "$START_LAB_WORKER" == "1" ]] && info "  Lab Worker: running (Regime Lab queue processor)"
[[ "$START_DAEMON" == "1" ]] && info "  Daemon:   running (data/risk loop)"
info "Press Ctrl+C to stop all started services."

while true; do
	# In-app self-update: the "Update & restart" action fast-forwards the
	# checkout and drops this sentinel. Bounce the backend so it reloads the
	# pulled code. (The frontend dev server hot-reloads source changes itself.)
	if [[ -f "$DIR/.tmp/restart.request" ]]; then
		if ! rm "$DIR/.tmp/restart.request"; then
			warn "Could not claim restart request. Leaving services running."
			sleep 2
			continue
		fi
		if ! python3 -m forven.preflight; then
			: >"$DIR/.tmp/restart.request.failed"
			warn "Restart blocked by Python dependencies. Keep the existing backend running and follow docs/UPGRADE.md."
			continue
		fi
		if ! python3 -m forven.frontend_deps check >/dev/null; then
			if ! python3 -m forven.frontend_deps prepare; then
				: >"$DIR/.tmp/restart.request.failed"
				warn "Dashboard preparation failed. Leaving services running."
				continue
			fi
			if is_supervised_child "$FRONTEND_PID"; then kill -TERM "$FRONTEND_PID" 2>/dev/null || true; fi
			kill_port_listener "$FRONTEND_PORT"
			if ! python3 -m forven.frontend_deps activate; then
				: >"$DIR/.tmp/restart.request.failed"
				warn "Dashboard activation failed. Restarting Vite with the previous packages."
				start_frontend
				continue
			fi
			start_frontend
			if ! wait_for_http "$FRONTEND_ROOT_URL" "Frontend page"; then
				: >"$DIR/.tmp/restart.request.failed"
				warn "Dashboard did not recover. Backend restart deferred."
				continue
			fi
		fi
		info "Restarting backend with verified dependencies..."
		kill_port_listener "$BACKEND_PORT"
		move_log_aside "$BACKEND_LOG"
		python3 -m uvicorn --app-dir "$UVICORN_APP_DIR" "$BACKEND_MODULE" --host "$BACKEND_HOST" --port "$BACKEND_PORT" --workers "$BACKEND_WORKERS" > "$BACKEND_LOG" 2>&1 9>&- &
		BACKEND_PID=$!
		PIDS+=("$BACKEND_PID")
		# Unlike a cold start, the replacement itself runs pending migrations
		# and the verified snapshot before it can answer its first HTTP probe.
		if wait_for_http "$BACKEND_HEALTH_URL" "Backend" "$BACKEND_STARTUP_GRACE_SECONDS"; then
			info "Backend restarted (self-update) as PID ${BACKEND_PID}"
		else
			: >"$DIR/.tmp/restart.request.failed"
			warn "Backend did not pass health check after self-update restart; see ${BACKEND_LOG}"
		fi
		sleep 2
		continue
	fi
	# launcher.sh restart-frontend: restart just the dashboard dev server.
	if [[ -f "$DIR/.tmp/restart-frontend.request" ]]; then
		info "Dashboard restart requested..."
		rm -f "$DIR/.tmp/restart-frontend.request" 2>/dev/null || true
		if is_supervised_child "$FRONTEND_PID"; then kill -TERM "$FRONTEND_PID" 2>/dev/null || true; fi
		kill_port_listener "$FRONTEND_PORT"
		start_frontend
		if ! wait_for_http "$FRONTEND_ROOT_URL" "Frontend page"; then
			: >"$DIR/.tmp/restart-frontend.request.failed"
			warn "Frontend did not come back after the restart. Check $FRONTEND_LOG."
		fi
		continue
	fi
	if ! kill -0 "$BACKEND_PID" 2>/dev/null; then
		die "Backend process exited unexpectedly. See ${BACKEND_LOG}"
	fi
	if ! kill -0 "$FRONTEND_PID" 2>/dev/null; then
		die "Frontend process exited unexpectedly. See ${FRONTEND_LOG}"
	fi
	if [[ "$START_BOT" == "1" ]] && [[ -n "$BOT_PID" ]] && ! kill -0 "$BOT_PID" 2>/dev/null; then
		die "Discord bot process exited unexpectedly. See ${BOT_LOG}"
	fi
	if [[ "$START_LAB_WORKER" == "1" ]] && [[ -n "$LAB_WORKER_PID" ]] && ! kill -0 "$LAB_WORKER_PID" 2>/dev/null; then
		die "Regime Lab worker process exited unexpectedly. See ${LAB_WORKER_LOG}"
	fi
	if [[ "$START_DAEMON" == "1" ]] && [[ -n "$DAEMON_PID" ]] && ! kill -0 "$DAEMON_PID" 2>/dev/null; then
		die "Daemon process exited unexpectedly. See ${DAEMON_LOG}"
	fi
	sleep 2
done
exit 0
}
