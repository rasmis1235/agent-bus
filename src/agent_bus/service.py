"""Cross-platform detached daemon launcher & always-on laptop login service for AgentBus."""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from agent_bus.utf8 import UTF8_ENV_VARS, utf8_subprocess_env


def _repo_slug(repo_dir: Path) -> str:
    resolved = str(Path(repo_dir).resolve())
    digest = hashlib.sha1(resolved.encode("utf-8")).hexdigest()[:8]
    clean = re.sub(r"[^a-zA-Z0-9_-]+", "-", Path(resolved).name).strip("-") or "repo"
    return f"{clean[:24]}-{digest}"


def resolve_python_background_executable() -> tuple[str, list[str]]:
    """Return a windowless background runner (`pythonw.exe` on Windows, else `sys.executable`) in UTF-8 mode."""
    exe = Path(sys.executable).resolve()
    if os.name == "nt":
        for cand in (
            exe.with_name("pythonw.exe"),
            Path(sys.prefix) / "pythonw.exe",
        ):
            if cand.is_file():
                return str(cand), ["-X", "utf8", "-m", "agent_bus"]
    return str(exe), ["-X", "utf8", "-m", "agent_bus"]


def resolve_agent_bus_cli() -> tuple[str, list[str]]:
    """Return the direct `agent-bus` CLI executable or `python -m agent_bus`."""
    found = shutil.which("agent-bus")
    if found:
        return found, []
    scripts_dir = Path(sys.executable).resolve().parent
    candidate = scripts_dir / ("agent-bus.exe" if os.name == "nt" else "agent-bus")
    if candidate.is_file():
        return str(candidate), []
    return sys.executable, ["-m", "agent_bus"]


def check_running_daemon(repo_dir: Path) -> dict[str, Any] | None:
    """Return daemon manifest dict if an AgentBus HTTP daemon for repo_dir is alive and healthy."""
    manifest_path = Path(repo_dir).resolve() / ".agentbus" / "daemon.json"
    if not manifest_path.is_file():
        return None
    try:
        m = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
        host = str(m.get("host") or "127.0.0.1")
        port = int(m["port"])
        pid = int(m.get("pid") or 0)
        with urllib.request.urlopen(f"http://{host}:{port}/api/health", timeout=1.5) as resp:
            health = json.loads(resp.read().decode("utf-8"))
            if health.get("ok") and (not pid or not health.get("pid") or int(health["pid"]) == pid):
                return m
    except (OSError, ValueError, KeyError, json.JSONDecodeError, http.client.HTTPException, urllib.error.URLError):
        return None
    return None


def _spawn_windows_out_of_job(exec_cmd: list[str], cwd: Path) -> bool:
    """Launch process via WmiPrvSE (`Win32_Process.Create`) so closing any IDE Job Object never kills it."""
    ps_cmd_line = subprocess.list2cmdline(exec_cmd)
    ps_escaped_cmd = ps_cmd_line.replace("'", "''")
    ps_escaped_cwd = str(cwd).replace("'", "''")
    script = (
        f"$r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create "
        f"-Arguments @{{CommandLine='{ps_escaped_cmd}'; CurrentDirectory='{ps_escaped_cwd}'}}; "
        f"exit ([int]$r.ReturnValue)"
    )
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", script],
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=8,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return res.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def start_detached_daemon(
    repo_dir: Path,
    *,
    host: str = "127.0.0.1",
    port: int = 47320,
    auth_token: str | None = None,
    timeout_s: float = 12.0,
) -> dict[str, Any]:
    """Start an AgentBus HTTP daemon completely detached from the caller's IDE/terminal process tree."""
    resolved = Path(repo_dir).resolve()
    existing = check_running_daemon(resolved)
    if existing is not None:
        return {**existing, "alreadyRunning": True}

    runner, base_args = resolve_python_background_executable()
    exec_cmd = [runner, *base_args, "serve", "--repo", str(resolved), "--host", host, "--port", str(port)]
    if auth_token:
        exec_cmd.extend(["--auth-token", auth_token])

    proc: subprocess.Popen[bytes] | None = None
    if os.name == "nt":
        # 1. Try Windows Job breakaway first (fast, zero PowerShell overhead)
        breakaway = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
        new_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        detached = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        spawned = False
        try:
            proc = subprocess.Popen(
                exec_cmd,
                cwd=str(resolved),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=utf8_subprocess_env(),
                creationflags=breakaway | new_group | detached | no_win,
            )
            spawned = True
        except OSError:
            spawned = False

        # 2. IDE Job Objects often deny BREAKAWAY; spawn via WmiPrvSE outside the IDE tree
        if not spawned:
            spawned = _spawn_windows_out_of_job(exec_cmd, resolved)

        # 3. Last fallback
        if not spawned:
            proc = subprocess.Popen(
                exec_cmd,
                cwd=str(resolved),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=new_group | detached | no_win,
            )
    else:
        proc = subprocess.Popen(
            exec_cmd,
            cwd=str(resolved),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        running = check_running_daemon(resolved)
        if running is not None:
            return {**running, "alreadyRunning": False}
        if proc is not None and proc.poll() is not None:
            raise RuntimeError(f"AgentBus background daemon exited unexpectedly (code={proc.returncode})")
        time.sleep(0.2)
    raise TimeoutError(f"Timed out waiting {timeout_s}s for AgentBus daemon startup")


def _windows_startup_vbs_path(repo_dir: Path, home: Path, *, use_env_appdata: bool = True) -> Path:
    slug = _repo_slug(repo_dir)
    # Use standard user Roaming AppData Startup folder (no admin privileges required)
    appdata = Path(os.environ["APPDATA"]) if (use_env_appdata and os.environ.get("APPDATA")) else (home / "AppData" / "Roaming")
    return appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / f"AgentBus-{slug}.vbs"


def _macos_plist_path(repo_dir: Path, home: Path) -> Path:
    slug = _repo_slug(repo_dir)
    return home / "Library" / "LaunchAgents" / f"io.github.rasmis1235.agentbus.{slug}.plist"


def _linux_systemd_path(repo_dir: Path, home: Path) -> Path:
    slug = _repo_slug(repo_dir)
    return home / ".config" / "systemd" / "user" / f"agent-bus-{slug}.service"


def install_autostart_service(
    repo_dir: Path,
    *,
    host: str = "127.0.0.1",
    port: int = 47320,
    home_dir: Path | None = None,
    start_now: bool = True,
) -> dict[str, Any]:
    """Install a non-admin laptop background autostart service and optionally launch it immediately."""
    resolved = Path(repo_dir).resolve()
    home = (home_dir or Path.home()).resolve()
    runner, base_args = resolve_python_background_executable()
    serve_args = [*base_args, "serve", "--repo", str(resolved), "--host", host, "--port", str(port)]

    if os.name == "nt":
        vbs_path = _windows_startup_vbs_path(resolved, home, use_env_appdata=(home_dir is None))
        vbs_path.parent.mkdir(parents=True, exist_ok=True)
        cmd_str = subprocess.list2cmdline([runner, *serve_args]).replace('"', '""')
        cwd_str = str(resolved).replace('"', '""')
        vbs_content = (
            'Set sh = CreateObject("WScript.Shell")\n'
            f'sh.CurrentDirectory = "{cwd_str}"\n'
            f'sh.Run "{cmd_str}", 0, False\n'
        )
        vbs_path.write_text(vbs_content, encoding="utf-8")
        daemon_info = (
            start_detached_daemon(resolved, host=host, port=port)
            if start_now
            else check_running_daemon(resolved)
        )
        return {
            "ok": True,
            "platform": "windows",
            "serviceFile": str(vbs_path),
            "autostart": True,
            "running": daemon_info is not None,
            "daemon": daemon_info,
        }

    if sys.platform == "darwin":
        plist_path = _macos_plist_path(resolved, home)
        plist_path.parent.mkdir(parents=True, exist_ok=True)
        label = plist_path.stem
        plist_obj = {
            "Label": label,
            "ProgramArguments": [runner, *serve_args],
            "WorkingDirectory": str(resolved),
            "EnvironmentVariables": dict(UTF8_ENV_VARS),
            "RunAtLoad": True,
            "KeepAlive": True,
        }
        plist_path.write_bytes(plistlib.dumps(plist_obj))
        if start_now and home_dir is None:
            subprocess.run(["launchctl", "unload", str(plist_path)], capture_output=True, check=False)
            subprocess.run(["launchctl", "load", str(plist_path)], capture_output=True, check=False)
        daemon_info = (
            start_detached_daemon(resolved, host=host, port=port)
            if start_now
            else check_running_daemon(resolved)
        )
        return {
            "ok": True,
            "platform": "macos",
            "serviceFile": str(plist_path),
            "autostart": True,
            "running": daemon_info is not None,
            "daemon": daemon_info,
        }

    unit_path = _linux_systemd_path(resolved, home)
    unit_path.parent.mkdir(parents=True, exist_ok=True)
    exec_line = subprocess.list2cmdline([runner, *serve_args])
    unit_content = (
        "[Unit]\n"
        f"Description=AgentBus Always-On Mediator ({resolved.name})\n"
        "After=network.target\n\n"
        "[Service]\n"
        f"WorkingDirectory={resolved}\n"
        f"Environment=PYTHONUTF8=1\n"
        f"Environment=PYTHONIOENCODING=utf-8\n"
        f"ExecStart={exec_line}\n"
        "Restart=always\n"
        "RestartSec=3\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )
    unit_path.write_text(unit_content, encoding="utf-8")
    if start_now and home_dir is None and shutil.which("systemctl"):
        subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True, check=False)
        subprocess.run(["systemctl", "--user", "enable", "--now", unit_path.name], capture_output=True, check=False)
    daemon_info = (
        start_detached_daemon(resolved, host=host, port=port)
        if start_now
        else check_running_daemon(resolved)
    )
    return {
        "ok": True,
        "platform": "linux",
        "serviceFile": str(unit_path),
        "autostart": True,
        "running": daemon_info is not None,
        "daemon": daemon_info,
    }


def service_status(repo_dir: Path, *, home_dir: Path | None = None) -> dict[str, Any]:
    resolved = Path(repo_dir).resolve()
    home = (home_dir or Path.home()).resolve()
    if os.name == "nt":
        svc_file = _windows_startup_vbs_path(resolved, home, use_env_appdata=(home_dir is None))
    elif sys.platform == "darwin":
        svc_file = _macos_plist_path(resolved, home)
    else:
        svc_file = _linux_systemd_path(resolved, home)
    daemon = check_running_daemon(resolved)
    return {
        "repo": str(resolved),
        "autostartInstalled": svc_file.is_file(),
        "serviceFile": str(svc_file),
        "running": daemon is not None,
        "daemon": daemon,
    }


def stop_daemon(repo_dir: Path) -> dict[str, Any]:
    resolved = Path(repo_dir).resolve()
    daemon = check_running_daemon(resolved)
    if daemon is None:
        return {"ok": True, "stopped": False, "reason": "not running"}
    pid = int(daemon.get("pid") or 0)
    if pid > 0:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, check=False)
        else:
            try:
                os.kill(pid, 15)
            except OSError:
                pass
    manifest = resolved / ".agentbus" / "daemon.json"
    if manifest.exists():
        try:
            manifest.unlink()
        except OSError:
            pass
    return {"ok": True, "stopped": True, "pid": pid}


def uninstall_autostart_service(repo_dir: Path, *, home_dir: Path | None = None, stop_now: bool = False) -> dict[str, Any]:
    resolved = Path(repo_dir).resolve()
    home = (home_dir or Path.home()).resolve()
    if os.name == "nt":
        svc_file = _windows_startup_vbs_path(resolved, home, use_env_appdata=(home_dir is None))
    elif sys.platform == "darwin":
        svc_file = _macos_plist_path(resolved, home)
        if svc_file.is_file() and home_dir is None:
            subprocess.run(["launchctl", "unload", str(svc_file)], capture_output=True, check=False)
    else:
        svc_file = _linux_systemd_path(resolved, home)
        if svc_file.is_file() and home_dir is None and shutil.which("systemctl"):
            subprocess.run(["systemctl", "--user", "disable", "--now", svc_file.name], capture_output=True, check=False)
    removed = False
    if svc_file.is_file():
        svc_file.unlink()
        removed = True
    stopped = stop_daemon(resolved) if stop_now else None
    return {"ok": True, "removed": removed, "serviceFile": str(svc_file), "stopped": stopped}
