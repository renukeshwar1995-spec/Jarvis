"""Jarvis desktop launcher - the program the installer's Start-menu shortcut runs.

1. Applies the shipped settings (jarvis_config.json) and keeps all data in %LOCALAPPDATA%\\Jarvis.
2. Starts the Jarvis server on this PC only (localhost, a free port from 8081 up).
3. Opens Jarvis in its own window (Microsoft Edge "app" window - no tabs or address bar; Edge ships with Windows).
4. Stops the server when that window is closed.

Starting Jarvis a second time just brings up another window on the server that is already running.
Logs: %LOCALAPPDATA%\\Jarvis\\logs\\jarvis.log
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from logging.handlers import RotatingFileHandler
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:                      # running from source: make app.py / services importable
    sys.path.insert(0, str(ROOT))

from common import app_config  # noqa: E402

PORTS = range(8081, 8100)
log = logging.getLogger("jarvis.desktop")


def _setup_logging(data: Path) -> None:
    logs = data / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(logs / "jarvis.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    if sys.stdout is None or sys.stderr is None:   # windowed build: no console, so print() would crash
        stream = open(logs / "console.log", "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stdout or stream
        sys.stderr = sys.stderr or stream


def _healthy(port: int, timeout: float = 1.0) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def _free_port() -> int:
    for port in PORTS:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    raise RuntimeError("No free port between 8081 and 8099 for Jarvis.")


def _running_instance(data: Path) -> int | None:
    try:
        info = json.loads((data / "running.json").read_text(encoding="utf-8"))
        return info["port"] if _healthy(info["port"]) else None
    except (OSError, ValueError, KeyError):
        return None


def _find_edge() -> str | None:
    candidates = [shutil.which("msedge")]
    for base in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles"), os.environ.get("LOCALAPPDATA")):
        if base:
            candidates.append(str(Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe"))
    return next((c for c in candidates if c and Path(c).is_file()), None)


def open_window(url: str, data: Path, wait: bool) -> None:
    """Open Jarvis in an Edge app window. With wait=True, return only when that window is closed."""
    if os.environ.get("JARVIS_NO_WINDOW"):         # headless (smoke tests): serve until the process is stopped
        log.info("JARVIS_NO_WINDOW set - serving %s without a window", url)
        if wait:
            threading.Event().wait()
        return
    edge = _find_edge()
    if not edge:
        log.warning("Microsoft Edge not found; opening the default browser")
        webbrowser.open(url)
        if wait:
            threading.Event().wait()               # no window to watch: keep serving until Windows signs out
        return
    profile = data / "window-profile"              # Jarvis's own window settings, separate from the user's Edge
    args = [edge, f"--app={url}", f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check",
            "--disable-features=msEdgeSidebarV2,msHubApps", "--window-size=1440,920"]
    proc = subprocess.Popen(args, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if wait:
        proc.wait()


def main() -> int:
    app_config.load()
    data = app_config.data_dir()
    _setup_logging(data)

    port = _running_instance(data)
    if port:                                       # already running: just open another window
        open_window(f"http://localhost:{port}/", data, wait=False)
        return 0

    port = _free_port()
    os.environ["JARVIS_PORT"] = str(port)
    os.environ["APP_PUBLIC_URL"] = f"http://localhost:{port}"
    log.info("Starting Jarvis on port %d (data: %s)", port, data)

    import uvicorn
    from app import app as fastapi_app             # imported after settings are applied

    server = uvicorn.Server(uvicorn.Config(fastapi_app, host="127.0.0.1", port=port, log_config=None,
                                           access_log=False))
    thread = threading.Thread(target=server.run, name="jarvis-server", daemon=True)
    thread.start()
    for _ in range(200):                           # up to ~20 s on a slow first start
        if _healthy(port, 0.5):
            break
        if not thread.is_alive():
            log.error("Jarvis server stopped during start-up")
            return 1
        time.sleep(0.1)
    (data / "running.json").write_text(json.dumps({"port": port, "pid": os.getpid()}), encoding="utf-8")
    try:
        open_window(f"http://localhost:{port}/", data, wait=True)
    finally:
        log.info("Window closed - stopping Jarvis")
        try:
            (data / "running.json").unlink()
        except OSError:
            pass
        server.should_exit = True
        thread.join(timeout=10)
    return 0


if __name__ == "__main__":
    sys.exit(main())
