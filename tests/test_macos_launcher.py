import http.client
import json
import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
UI_SH = REPO_ROOT / "ui.sh"
MACOS_APP_SH = REPO_ROOT / "scripts" / "macos_app.sh"


def _run_ui(args: list[str], extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    env = {**os.environ, "FINANCE_ETL_PYTHON": sys.executable}
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [str(UI_SH), *args],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )


def _http_get(port: int, path: str) -> tuple[int, http.client.HTTPMessage, bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
    try:
        conn.putrequest("GET", path, skip_host=True, skip_accept_encoding=True)
        conn.putheader("Host", f"127.0.0.1:{port}")
        conn.endheaders()
        resp = conn.getresponse()
        return resp.status, resp.headers, resp.read()
    finally:
        conn.close()


# 1. Cold Start, .runtime Permissions & Readiness
def test_ui_sh_cold_start_permissions_and_readiness(tmp_path: Path):
    try:
        start_time = time.monotonic()
        res = _run_ui(["--repo-root", str(tmp_path), "--no-open", "--idle-timeout", "30"])
        elapsed = time.monotonic() - start_time
        assert res.returncode == 0, f"ui.sh failed: {res.stdout}\n{res.stderr}"
        assert elapsed < 3.0, f"Cold start took too long: {elapsed:.2f}s"

        runtime_file = tmp_path / ".runtime" / "ui_server.json"
        assert runtime_file.is_file()
        assert stat.S_IMODE(os.stat(runtime_file).st_mode) == 0o600

        state = json.loads(runtime_file.read_text(encoding="utf-8"))
        port = state["port"]
        token = state["bootstrap_token"]

        status, _, body = _http_get(port, "/healthz")
        assert status == 200
        assert json.loads(body.decode("utf-8"))["ok"] is True

        status, headers, _ = _http_get(port, f"/launch?token={token}")
        assert status == 302
        assert headers.get("Location") == "/"
    finally:
        _run_ui(["--repo-root", str(tmp_path), "--stop"])


# 2. Single-Instance Reuse (No Duplicate Processes)
def test_ui_sh_single_instance_reuse(tmp_path: Path):
    try:
        res1 = _run_ui(["--repo-root", str(tmp_path), "--no-open", "--idle-timeout", "30"])
        assert res1.returncode == 0, res1.stderr
        runtime_file = tmp_path / ".runtime" / "ui_server.json"
        state1 = json.loads(runtime_file.read_text(encoding="utf-8"))

        res2 = _run_ui(["--repo-root", str(tmp_path), "--no-open", "--idle-timeout", "30"])
        assert res2.returncode == 0, res2.stderr
        state2 = json.loads(runtime_file.read_text(encoding="utf-8"))

        assert state2["pid"] == state1["pid"]
        assert state2["port"] == state1["port"]
    finally:
        _run_ui(["--repo-root", str(tmp_path), "--stop"])


# 3. Status & Clean Idempotent Stop
def test_ui_sh_status_and_idempotent_stop(tmp_path: Path):
    try:
        res_start = _run_ui(["--repo-root", str(tmp_path), "--no-open", "--idle-timeout", "30"])
        assert res_start.returncode == 0, res_start.stderr

        runtime_file = tmp_path / ".runtime" / "ui_server.json"
        pid = json.loads(runtime_file.read_text(encoding="utf-8"))["pid"]

        res_status = _run_ui(["--repo-root", str(tmp_path), "--status"])
        assert res_status.returncode == 0

        res_stop1 = _run_ui(["--repo-root", str(tmp_path), "--stop"])
        assert res_stop1.returncode == 0
        assert not runtime_file.exists()

        # Verify PID is no longer alive
        try:
            os.kill(pid, 0)
            alive = True
        except ProcessLookupError:
            alive = False
        assert not alive

        # Status after stop -> exit 1
        res_status_after = _run_ui(["--repo-root", str(tmp_path), "--status"])
        assert res_status_after.returncode == 1

        # Second --stop is idempotent -> exit 0
        res_stop2 = _run_ui(["--repo-root", str(tmp_path), "--stop"])
        assert res_stop2.returncode == 0
    finally:
        _run_ui(["--repo-root", str(tmp_path), "--stop"])


# 4. Stale .runtime/ui_server.json Recovery
def test_ui_sh_recovers_from_stale_runtime_file(tmp_path: Path):
    runtime_dir = tmp_path / ".runtime"
    runtime_dir.mkdir(mode=0o700)
    runtime_file = runtime_dir / "ui_server.json"
    runtime_file.write_text(
        json.dumps({"pid": 999999, "host": "127.0.0.1", "port": 1, "bootstrap_token": "stale"}),
        encoding="utf-8",
    )

    try:
        res = _run_ui(["--repo-root", str(tmp_path), "--no-open", "--idle-timeout", "30"])
        assert res.returncode == 0, res.stderr
        state = json.loads(runtime_file.read_text(encoding="utf-8"))
        assert state["pid"] != 999999
        assert state["port"] > 1024
        status, _, _ = _http_get(state["port"], "/healthz")
        assert status == 200
    finally:
        _run_ui(["--repo-root", str(tmp_path), "--stop"])


# 5. Automatic Idle Shutdown
def test_ui_sh_automatic_idle_shutdown(tmp_path: Path):
    try:
        res = _run_ui(["--repo-root", str(tmp_path), "--no-open", "--idle-timeout", "0.4"])
        assert res.returncode == 0, res.stderr
        runtime_file = tmp_path / ".runtime" / "ui_server.json"
        assert runtime_file.is_file()

        deadline = time.monotonic() + 2.5
        while runtime_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not runtime_file.exists(), "Idle server did not auto-exit and remove runtime file within 2.5s"
    finally:
        _run_ui(["--repo-root", str(tmp_path), "--stop"])


# 6. macOS .app Bundle Install, plutil Validation, Launcher Execution & Uninstall
def test_macos_app_install_plutil_launch_and_uninstall(tmp_path: Path):
    apps_dest = tmp_path / "Applications"
    isolated_workspace = tmp_path / "workspace"
    isolated_workspace.mkdir()

    env = {
        **os.environ,
        "FINANCE_ETL_PYTHON": sys.executable,
        "FINANCE_ETL_NO_OPEN": "1",
        "FINANCE_ETL_HEADLESS": "1",
        "FINANCE_ETL_REPO_ROOT": str(isolated_workspace),
        "FINANCE_ETL_IDLE_TIMEOUT": "30",
    }

    bundle = apps_dest / "Finance ETL.app"
    plist = bundle / "Contents" / "Info.plist"
    icon = bundle / "Contents" / "Resources" / "AppIcon.icns"
    launcher = bundle / "Contents" / "MacOS" / "finance-etl-launcher"

    try:
        res_install = subprocess.run(
            [str(MACOS_APP_SH), "install", "--dest", str(apps_dest)],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert bundle.is_dir(), res_install.stdout
        assert plist.is_file()
        assert icon.is_file() and icon.stat().st_size > 0
        assert launcher.is_file()
        assert os.access(launcher, os.X_OK)

        plist_text = plist.read_text(encoding="utf-8")
        assert "<key>CFBundleIconFile</key>" in plist_text
        assert "<string>AppIcon</string>" in plist_text

        # Validate Info.plist with macOS plutil
        res_lint = subprocess.run(
            ["/usr/bin/plutil", "-lint", str(plist)],
            capture_output=True,
            text=True,
            check=True,
        )
        assert "OK" in res_lint.stdout

        # Execute the .app launcher headlessly against isolated workspace
        res_launch = subprocess.run(
            [str(launcher)],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert res_launch.returncode == 0, f"Launcher failed: {res_launch.stdout}\n{res_launch.stderr}"

        runtime_file = isolated_workspace / ".runtime" / "ui_server.json"
        assert runtime_file.is_file()
        state = json.loads(runtime_file.read_text(encoding="utf-8"))
        status, _, _ = _http_get(state["port"], "/healthz")
        assert status == 200

        # Status subcommand
        res_status = subprocess.run(
            [str(MACOS_APP_SH), "status", "--dest", str(apps_dest)],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert "Finance ETL.app" in res_status.stdout

        # Uninstall stops server and removes bundle completely
        res_uninstall = subprocess.run(
            [str(MACOS_APP_SH), "uninstall", "--dest", str(apps_dest)],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert not bundle.exists(), res_uninstall.stdout
        assert not runtime_file.exists()
    finally:
        _run_ui(["--repo-root", str(isolated_workspace), "--stop"])


# 7. Bash 3.2 (/bin/bash) Regression: Launcher with Zero Arguments (Empty ARGS)
def test_macos_launcher_bin_bash_zero_args(tmp_path: Path):
    fake_repo = tmp_path / "repo"
    (fake_repo / "scripts").mkdir(parents=True)
    shutil.copy2(MACOS_APP_SH, fake_repo / "scripts" / "macos_app.sh")

    marker = tmp_path / "ui_called.txt"
    fake_ui = fake_repo / "ui.sh"
    fake_ui.write_text(
        f"#!/bin/bash\necho \"argc=$#\" > \"{marker}\"\n",
        encoding="utf-8",
    )
    fake_ui.chmod(0o755)

    apps_dest = tmp_path / "Applications"
    clean_env = {
        "HOME": str(tmp_path),
        "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin"),
        "FINANCE_ETL_HEADLESS": "1",
    }

    subprocess.run(
        ["/bin/bash", str(fake_repo / "scripts" / "macos_app.sh"), "install", "--dest", str(apps_dest)],
        cwd=str(fake_repo),
        env=clean_env,
        capture_output=True,
        text=True,
        check=True,
    )

    launcher = apps_dest / "Finance ETL.app" / "Contents" / "MacOS" / "finance-etl-launcher"
    res = subprocess.run(
        ["/bin/bash", str(launcher)],
        env=clean_env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert res.returncode == 0, f"Launcher failed under /bin/bash: {res.stdout}\n{res.stderr}"
    assert "unbound variable" not in res.stderr
    assert marker.read_text(encoding="utf-8").strip() == "argc=0"


# 8. run.sh Backward Compatibility
def test_run_sh_untouched():
    res = subprocess.run(
        ["git", "diff", "--", "run.sh"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
    )
    assert res.stdout.strip() == ""
