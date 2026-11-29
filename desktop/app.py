"""comuse as a desktop program: one process, one window.

    uv run --extra desktop python -m desktop          # from the repository
    comuse.app / comuse.exe                            # built with comuse.spec

The six services run here as with RUN_MODE=single, in uvicorn on a thread (main's port
as the launcher picks it: runtime.json and DATA_DIR/api_token work as usual, so the dev
server or a script can reach the same agent). The window shows the built web page
through its own small server (desktop/shell.py). Closing the window stops everything.

Files: the folder of the program's data (macOS ~/Library/Application Support/comuse,
Windows %LOCALAPPDATA%\\comuse, Linux ~/.local/share/comuse) holds data/ and an optional
.env (LLM_*, KEYRING_*…: as in the repository's). The working folder is
~/Documents/comuse until the user picks another in the settings.

Nothing from the project is imported before the environment is set: the settings read
it when they load."""

from __future__ import annotations

import asyncio
import html
import os
import secrets
import signal
import sys
import threading
import time
import urllib.request
from pathlib import Path


APP = "comuse"
_READY_TIMEOUT_SEC = 90
_STOP_TIMEOUT_SEC = 20

_LOADING = """<!doctype html><meta charset="utf-8"><title>comuse</title>
<body style="margin:0;display:flex;align-items:center;justify-content:center;height:100vh;
font:15px -apple-system,Segoe UI,sans-serif;background:#141414;color:#bbb">Запускаю comuse…</body>"""


def run() -> None:
    _quiet_streams()

    home = _home()
    home.mkdir(parents=True, exist_ok=True)
    _environment(home)

    # The environment is set: the project's modules may load now.
    import webview

    from common.settings import path_coercion
    from launcher import _InstanceLock, _free_port, _main_port, _read_runtime, _write_runtime

    data_dir = path_coercion(os.environ["DATA_DIR"])
    data_dir.mkdir(parents=True, exist_ok=True)
    window_file = data_dir / "window_url"

    lock = _InstanceLock(data_dir / "launcher.lock")
    if not lock.acquire():
        # Already running (this program, or the launcher on the same DATA_DIR): another
        # window onto it, if it is this program.
        url = _read_private(window_file)
        if url:
            webview.create_window(APP, url, width=1280, height=820, min_size=(800, 560))
        else:
            webview.create_window(APP, html=_message("comuse уже запущен из репозитория (launcher.py) с этой папкой данных."))
        webview.start(private_mode=False, storage_path=str(data_dir / "webview"))
        return

    api_port = _main_port(data_dir, dict(os.environ))
    host = "127.0.0.1"
    main_url = f"http://{host}:{api_port}"
    os.environ.update({"RUN_MODE": "single", "PORT": str(api_port), "MAIN_URL": main_url})
    os.environ.pop("SELF_URL", None)
    os.environ.pop("SERVICE_NAME", None)

    import uvicorn

    from desktop import shell
    from main.main import app as main_app
    from single_app import app as api

    key = secrets.token_urlsafe(32)
    window_port = _free_port({"SERVICE_HOST": host})
    window_url = f"http://{host}:{window_port}/open?key={key}"

    servers = [
        uvicorn.Server(uvicorn.Config(api, host=host, port=api_port, access_log=False, timeout_graceful_shutdown=10)),
        uvicorn.Server(uvicorn.Config(
            shell.build(api, _web_dir(), key, lambda: main_app.state.api_token),
            host=host, port=window_port, lifespan="off", access_log=False, timeout_graceful_shutdown=2,
        )),
    ]
    thread = threading.Thread(target=lambda: asyncio.run(_serve(servers)), name="servers", daemon=True)
    thread.start()

    log_dir = path_coercion(os.environ["LOG_DIR"]) if os.environ.get("LOG_DIR") else data_dir / "logs"
    runtime = {"main_url": main_url, "port": api_port, "pid": os.getpid(), "token_file": str(data_dir / "api_token"), "log_dir": str(log_dir)}

    def started(window) -> None:
        if not _wait_healthy(main_url, thread):
            window.load_html(_message(f"comuse не запустился. Журналы: {log_dir}"))
            return

        _first_start(home)
        _write_runtime(data_dir, runtime)
        _write_private(window_file, window_url)
        window.load_url(window_url)

    stopped = threading.Event()

    def stop() -> None:
        """The services stop as with the launcher (a run in progress finishes its step,
        the scheduler lets go). On «Quit» from the macOS menu the process ends right
        after the window's closing event: the stop happens there, not after start()."""
        if stopped.is_set():
            return
        stopped.set()

        # handle_exit as on Ctrl+C: open event streams (sse-starlette listens to it) end
        # instead of being cut off.
        for server in servers:
            server.handle_exit(signal.SIGTERM, None)

        thread.join(_STOP_TIMEOUT_SEC)
        window_file.unlink(missing_ok=True)
        if _read_runtime(data_dir).get("pid") == os.getpid():
            _write_runtime(data_dir, {**runtime, "main_url": None, "pid": None})
        lock.release()

    webview.settings["ALLOW_DOWNLOADS"] = True
    window = webview.create_window(APP, html=_LOADING, width=1280, height=820, min_size=(800, 560), background_color="#141414")
    window.events.closing += stop

    try:
        # Returns when the last window closes. The page's own storage (theme, the events
        # already seen) is kept in DATA_DIR/webview.
        webview.start(started, window, private_mode=False, storage_path=str(data_dir / "webview"))

    finally:
        stop()


async def _serve(servers) -> None:
    await asyncio.gather(*(server.serve() for server in servers))


def _home() -> Path:
    if os.environ.get("COMUSE_HOME"):
        return Path(os.environ["COMUSE_HOME"]).expanduser()

    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP

    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / APP

    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / APP


def _environment(home: Path) -> None:
    """The program's .env under the shell's variables; relative paths from `home`."""
    os.environ["COMUSE_HOME"] = str(home)

    from common.settings import load_dotenv

    for name, value in load_dotenv(home / ".env").items():
        os.environ.setdefault(name, value)

    os.environ.setdefault("DATA_DIR", "data")
    os.environ.setdefault("INTERNAL_TOKEN", secrets.token_urlsafe(24))
    os.environ.setdefault("PYTHONUNBUFFERED", "1")


def _first_start(home: Path) -> None:
    """The working folder: ~/Documents/comuse until the user picks another (the default of
    the setting, a folder in the program's data, is no place for the user's documents)."""
    from common import tunables
    from common.storage.db import session
    from common.storage.models import Setting

    if tunables.locked("workspace_dir"):
        return

    with session() as db:
        if db.get(Setting, "workspace_dir") is not None:
            return

        folder = Path.home() / "Documents" / APP
        folder.mkdir(parents=True, exist_ok=True)
        db.add(Setting(key="workspace_dir", value=str(folder)))
        db.commit()


def _web_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys._MEIPASS) / "web"

    from common.settings import ROOT_DIR

    built = ROOT_DIR / "web" / "dist"
    if not (built / "index.html").is_file():
        raise SystemExit("Нет собранного веба: cd web && npm run build")

    return built


def _wait_healthy(main_url: str, thread: threading.Thread) -> bool:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + _READY_TIMEOUT_SEC

    while time.monotonic() < deadline and thread.is_alive():
        try:
            with opener.open(f"{main_url}/health", timeout=1) as response:
                if response.status == 200:
                    return True

        except OSError:
            time.sleep(0.3)

    return False


def _write_private(path: Path, text: str) -> None:
    # Readable by the user only: it opens the window without a password.
    path.unlink(missing_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        file.write(text)


def _read_private(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8").strip() or None

    except OSError:
        return None


def _message(text: str) -> str:
    return _LOADING.replace("Запускаю comuse…", html.escape(text))


def _quiet_streams() -> None:
    # A windowed program on Windows has no console: logging to None would fail.
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
