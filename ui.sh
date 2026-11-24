#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
TARGET_ROOT="$SCRIPT_DIR"
PORT="0"
IDLE_TIMEOUT="900"
NO_OPEN="0"
MODE="start"

while [ $# -gt 0 ]; do
    case "$1" in
        --no-open)
            NO_OPEN="1"
            shift
            ;;
        --status)
            MODE="status"
            shift
            ;;
        --stop)
            MODE="stop"
            shift
            ;;
        --port)
            PORT="${2:?--port requires a value}"
            shift 2
            ;;
        --idle-timeout)
            IDLE_TIMEOUT="${2:?--idle-timeout requires a value}"
            shift 2
            ;;
        --repo-root)
            TARGET_ROOT="${2:?--repo-root requires a value}"
            shift 2
            ;;
        -h|--help)
            echo "Usage: ./ui.sh [--no-open] [--status] [--stop] [--port N] [--idle-timeout SEC] [--repo-root DIR]"
            exit 0
            ;;
        *)
            echo "Unknown option: $1" >&2
            exit 2
            ;;
    esac
done

TARGET_ROOT="$(cd "$TARGET_ROOT" && pwd)"

if [ -n "${FINANCE_ETL_PYTHON:-}" ] && [ -x "${FINANCE_ETL_PYTHON}" ]; then
    PYTHON_BIN="$FINANCE_ETL_PYTHON"
elif [ -x "$SCRIPT_DIR/venv/bin/python" ]; then
    PYTHON_BIN="$SCRIPT_DIR/venv/bin/python"
elif [ -x "$TARGET_ROOT/venv/bin/python" ]; then
    PYTHON_BIN="$TARGET_ROOT/venv/bin/python"
else
    echo "Error: Virtual environment Python not found at $SCRIPT_DIR/venv/bin/python." >&2
    echo "Please set up the environment first: python3 -m venv venv && ./venv/bin/pip install -r requirements.txt" >&2
    exit 1
fi

RUNTIME_FILE="$TARGET_ROOT/.runtime/ui_server.json"

probe_server() {
    "$PYTHON_BIN" - "$RUNTIME_FILE" <<'PY'
import http.client
import json
import os
import sys

runtime_file = sys.argv[1]
if not os.path.isfile(runtime_file):
    sys.exit(1)

try:
    with open(runtime_file, "r", encoding="utf-8") as f:
        data = json.load(f)
    pid = int(data["pid"])
    port = int(data["port"])
    token = str(data["bootstrap_token"])
except Exception:
    sys.exit(1)

try:
    os.kill(pid, 0)
except OSError:
    sys.exit(1)

conn = None
try:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1.0)
    conn.putrequest("GET", "/healthz", skip_host=True, skip_accept_encoding=True)
    conn.putheader("Host", f"127.0.0.1:{port}")
    conn.endheaders()
    resp = conn.getresponse()
    body = resp.read()
    if resp.status != 200:
        sys.exit(1)
    payload = json.loads(body.decode("utf-8"))
    if not payload.get("ok") or int(payload.get("pid", -1)) != pid:
        sys.exit(1)
except Exception:
    sys.exit(1)
finally:
    if conn is not None:
        conn.close()

print(f"{pid} {port} {token}")
PY
}

if [ "$MODE" = "status" ]; then
    if INFO="$(probe_server)"; then
        read -r LIVE_PID LIVE_PORT _ <<<"$INFO"
        echo "Finance ETL UI running (PID $LIVE_PID) at http://127.0.0.1:$LIVE_PORT"
        exit 0
    else
        echo "Finance ETL UI server is stopped."
        exit 1
    fi
fi

if [ "$MODE" = "stop" ]; then
    "$PYTHON_BIN" - "$RUNTIME_FILE" <<'PY'
import json
import os
import signal
import sys
import time

runtime_file = sys.argv[1]
if not os.path.isfile(runtime_file):
    print("Finance ETL UI server is already stopped.")
    sys.exit(0)

pid = None
try:
    with open(runtime_file, "r", encoding="utf-8") as f:
        data = json.load(f)
    pid = int(data.get("pid", 0))
except Exception:
    pid = None

if pid and pid > 0:
    try:
        os.kill(pid, 0)
        os.kill(pid, signal.SIGTERM)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
                time.sleep(0.05)
            except ProcessLookupError:
                break
    except ProcessLookupError:
        pass
    except PermissionError:
        pass

if os.path.exists(runtime_file):
    try:
        os.unlink(runtime_file)
    except OSError:
        pass

print("Finance ETL UI server stopped.")
PY
    exit 0
fi

# Start or reuse existing live server
if INFO="$(probe_server)"; then
    read -r LIVE_PID LIVE_PORT LIVE_TOKEN <<<"$INFO"
else
    rm -f "$RUNTIME_FILE"
    "$PYTHON_BIN" - "$PYTHON_BIN" "$SCRIPT_DIR" "$TARGET_ROOT" "$PORT" "$IDLE_TIMEOUT" <<'PY'
import os
import subprocess
import sys

python_bin, script_dir, target_root, port, idle_timeout = sys.argv[1:6]
env = {**os.environ, "PYTHONPATH": script_dir}
subprocess.Popen(
    [
        python_bin,
        "-m",
        "src.ui.server",
        "--repo-root",
        target_root,
        "--port",
        port,
        "--idle-timeout",
        idle_timeout,
    ],
    cwd=script_dir,
    env=env,
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
    start_new_session=True,
    close_fds=True,
)
PY

    READY="0"
    for _ in $(seq 1 80); do
        if INFO="$(probe_server)"; then
            read -r LIVE_PID LIVE_PORT LIVE_TOKEN <<<"$INFO"
            READY="1"
            break
        fi
        sleep 0.05
    done

    if [ "$READY" != "1" ]; then
        echo "Error: Finance ETL UI server failed to start within 4 seconds. Check pipeline.log for details." >&2
        exit 1
    fi
fi

LAUNCH_URL="http://127.0.0.1:${LIVE_PORT}/launch?token=${LIVE_TOKEN}"

if [ "$NO_OPEN" != "1" ]; then
    /usr/bin/open "$LAUNCH_URL"
fi

echo "Finance ETL UI ready (PID $LIVE_PID) at http://127.0.0.1:$LIVE_PORT"
