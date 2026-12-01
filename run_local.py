"""Local launcher: starts Jarvis on 127.0.0.1:8081 (JARVIS_PORT to change it).

Auto-reload: saving any app .py file restarts the server with the new code. uvicorn's built-in reload can't be used
here - on Windows it stops the worker with a Ctrl+C signal, which never arrives when the server runs without a console
window (background terminals, IDE runners), so it hangs. Instead this launcher watches the files itself and asks the
server to shut down from the inside. JARVIS_RELOAD=0 turns it off.

The process you start stays alive as a small supervisor; the server runs in a child process that it restarts. The
child shuts down if the supervisor goes away, so it never keeps the port busy on its own. If the new code crashes on
start, the supervisor waits for the next save and tries again.
"""
import os
import subprocess
import sys
import threading
from pathlib import Path

os.environ.setdefault("LOCAL_DEV", "true")

ROOT = Path(__file__).resolve().parent
SKIP_DIRS = {".venv", "tests", "skills", "templates", "node_modules", ".git", "__pycache__"}
RELOAD = os.environ.get("JARVIS_RELOAD", "1") != "0"
CHILD_ENV = "JARVIS_RUN_LOCAL_CHILD"     # set in the server process the supervisor starts: the supervisor's pid
RESTART = 3                              # child exit code: "code changed, start me again"


def _is_app_code(path: str) -> bool:
    try:
        rel = Path(path).resolve().relative_to(ROOT)
    except ValueError:
        return False
    return rel.suffix == ".py" and not (set(rel.parts[:-1]) & SKIP_DIRS)


def _watch_then_stop(server, changed: threading.Event) -> None:
    from watchfiles import watch
    for changes in watch(ROOT, watch_filter=lambda _change, path: _is_app_code(path), stop_event=changed):
        names = sorted({str(Path(p).relative_to(ROOT)) for _, p in changes})
        print(f"[run_local] code changed ({', '.join(names)}) - restarting...", flush=True)
        changed.set()
        server.should_exit = True          # graceful shutdown from inside the process - no signals needed
        return


def _parent_alive_check(pid: int):
    """A callable telling whether the supervisor (pid) is still running. Not os.getppid(): on Windows a venv's
    python.exe is a launcher that starts the real interpreter, so our direct parent is that launcher, not the
    supervisor - and the launcher outlives the supervisor."""
    if os.name != "nt":
        def alive() -> bool:
            try:
                os.kill(pid, 0)
                return True
            except ProcessLookupError:
                return False
            except OSError:
                return True                           # exists but not ours to signal
        return alive
    import ctypes
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(0x00100000, False, pid)      # SYNCHRONIZE; holding it means no pid-reuse mix-up
    if not handle:
        return lambda: True                           # can't tell: never shut down on a guess
    return lambda: kernel32.WaitForSingleObject(handle, 0) == 0x102     # WAIT_TIMEOUT = still running


def _stop_with_supervisor(server, stopped: threading.Event, supervisor_pid: int) -> None:
    """Shut down when the supervisor is gone. Polls; never blocks on I/O."""
    alive = _parent_alive_check(supervisor_pid)
    while not stopped.wait(2):
        if not alive():
            print("[run_local] launcher stopped - shutting the server down", flush=True)
            server.should_exit = True
            return


def _serve() -> int:
    import uvicorn

    server = uvicorn.Server(uvicorn.Config(
        "app:app", host="127.0.0.1", port=int(os.environ.get("JARVIS_PORT", "8081")), h11_max_incomplete_event_size=65536,
        timeout_graceful_shutdown=3,       # don't wait on open chat streams forever
    ))
    changed, stopped = threading.Event(), threading.Event()
    if RELOAD:
        threading.Thread(target=_watch_then_stop, args=(server, changed), daemon=True, name="run_local-watch").start()
    if os.environ.get(CHILD_ENV, "").isdigit():
        threading.Thread(target=_stop_with_supervisor, args=(server, stopped, int(os.environ[CHILD_ENV])),
                         daemon=True, name="run_local-parent").start()
    server.run()
    stopped.set()
    return RESTART if changed.is_set() else 0


def _wait_for_change() -> None:
    from watchfiles import watch
    for _ in watch(ROOT, watch_filter=lambda _change, path: _is_app_code(path)):
        return


def _supervise() -> int:
    env = {**os.environ, CHILD_ENV: str(os.getpid())}
    while True:
        # fresh process = fresh imports; the old one has fully exited, so the port is free
        child = subprocess.Popen([sys.executable, *sys.argv], cwd=ROOT, env=env, stdin=subprocess.DEVNULL)
        try:
            rc = child.wait()
        except KeyboardInterrupt:
            return 130                     # the server notices we're gone within ~2 s and shuts down gracefully
        if rc == RESTART:
            continue
        if not RELOAD:
            return rc
        print(f"[run_local] server stopped (exit code {rc}) - fix the code and save; waiting for a change...", flush=True)
        try:
            _wait_for_change()
        except KeyboardInterrupt:
            return 130


if __name__ == "__main__":
    if os.environ.get(CHILD_ENV) or not RELOAD:
        sys.exit(_serve())
    sys.exit(_supervise())