from src.user_paths import user_path

"""Shared desktop launcher used by start.sh, the installer and login."""
import argparse
import os
import subprocess
import sys
import threading
import time

from .config_paths import BASE_DIR
from .profile_migration import initialize_profile
from .instance import InstanceLock
from . import updater

_hotkey_lock = threading.Lock()
_hotkey_listener = None
_hotkey_managed = False


def managed_readiness(server, home):
    """Observe the actual HTTP bind and a callback in the GUI event loop.

    The supervisor times out and restores the old release if either fails.
    Development startup does not import Qt here or install this probe.
    """
    from PyQt6.QtCore import QTimer
    from PyQt6.QtWidgets import QApplication
    from . import HTTPServer

    listening = threading.Event()
    original = HTTPServer.STTThreadingHTTPServer

    class ListeningServer(original):
        def server_activate(self):
            super().server_activate()
            listening.set()

    HTTPServer.STTThreadingHTTPServer = ListeningServer
    app = QApplication.instance() or QApplication(sys.argv)
    timer = QTimer(app)

    def ready():
        if listening.is_set():
            updater.signal_ready(home)
            timer.stop()
            updater.start_worker(home)

    timer.timeout.connect(ready)
    timer.start(100)
    # Keep app/timer alive on the main stack until server.main returns.
    return app, timer, original


def start_hotkey_listener():
    global _hotkey_listener
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    with _hotkey_lock:
        _hotkey_listener = subprocess.Popen(
            [sys.executable, "-m", "src.hotkeys"], cwd=BASE_DIR, creationflags=flags
        )
        return _hotkey_listener


def stop_hotkey_listener():
    global _hotkey_listener
    with _hotkey_lock:
        listener = _hotkey_listener
        _hotkey_listener = None
    if listener is not None and listener.poll() is None:
        listener.terminate()
        try:
            listener.wait(timeout=3)
        except subprocess.TimeoutExpired:
            listener.kill()


def reload_hotkey_listener() -> dict:
    from . import hotkeys

    if hotkeys.current_os() == "linux" and hotkeys.is_gnome():
        try:
            conflicts = hotkeys.install_gnome(hotkeys.load_config()) or []
            return {"ok": True, "mode": "gnome", "conflicts": conflicts}
        except Exception:
            return {"ok": False, "mode": "gnome", "conflicts": []}
    with _hotkey_lock:
        managed = _hotkey_managed or _hotkey_listener is not None
    if not managed:
        return {"ok": True, "mode": "restart-required", "conflicts": []}
    try:
        stop_hotkey_listener()
        start_hotkey_listener()
        return {"ok": True, "mode": "hot-reload", "conflicts": []}
    except Exception:
        return {"ok": False, "mode": "restart-required", "conflicts": []}


def run_desktop():
    global _hotkey_managed
    if legacy_running():
        return
    lock = InstanceLock(user_path("pia.lock"))
    if not lock.acquire():
        print("A PIA já está em execução. Use o ícone na bandeja.")
        return
    try:
        if (
            sys.platform != "win32"
            and os.getenv("WAYLAND_DISPLAY")
            and os.getenv("DISPLAY")
        ):
            os.environ.setdefault("QT_QPA_PLATFORM", "xcb")
        initialize_profile()
        from .cache_paths import migrate

        migrate()
        with _hotkey_lock:
            _hotkey_managed = True
        start_hotkey_listener()
        from . import server

        home = updater.managed_home(BASE_DIR)
        probe = managed_readiness(server, home) if home else None
        try:
            server.main()
        finally:
            if probe:
                from . import HTTPServer

                HTTPServer.STTThreadingHTTPServer = probe[2]
    finally:
        stop_hotkey_listener()
        with _hotkey_lock:
            _hotkey_managed = False
        lock.close()


def start_background():
    home = updater.managed_home(BASE_DIR)
    if home:
        updater.start_installed(home)
        return
    if legacy_running():
        return
    lock = InstanceLock(user_path("pia.lock"))
    if not lock.acquire():
        print("A PIA já está em execução. Use o ícone na bandeja.")
        return
    lock.close()
    logs = BASE_DIR / "logs"
    logs.mkdir(exist_ok=True)
    flags = (
        (subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP)
        if sys.platform == "win32"
        else 0
    )
    with (logs / "launcher.log").open("ab") as output:
        process = subprocess.Popen(
            [sys.executable, "-u", "-m", "src.launcher", "--foreground"],
            cwd=BASE_DIR,
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            creationflags=flags,
            start_new_session=(sys.platform != "win32"),
        )
    time.sleep(0.5)
    if process.poll() not in (None, 0):
        raise RuntimeError(
            "Não foi possível iniciar a PIA. Consulte logs/launcher.log."
        )
    print("PIA iniciada em segundo plano. Logs: logs/launcher.log")


def legacy_running(quiet=False):
    legacy = BASE_DIR / "data/pia.lock"
    if not legacy.exists():
        return False
    lock = InstanceLock(legacy)
    if not lock.acquire():
        if not quiet:
            print(
                "A versão anterior da PIA ainda está em execução. Encerre-a pela bandeja antes de iniciar a migração."
            )
        return True
    lock.close()
    return False


def main():
    parser = argparse.ArgumentParser(description="Iniciar PIA")
    parser.add_argument(
        "--foreground",
        action="store_true",
        help="Executar no terminal para diagnóstico",
    )
    parser.add_argument("--restart-pid", type=int)
    parser.add_argument(
        "--dry-run", action="store_true", help="Exibir o comando sem iniciar"
    )
    options = parser.parse_args()
    if options.restart_pid:
        for _ in range(600):
            lock = InstanceLock(user_path("pia.lock"))
            if lock.acquire():
                lock.close()
                if not legacy_running(quiet=True):
                    break
            time.sleep(0.25)
        else:
            raise RuntimeError("A instância anterior não encerrou; reinício cancelado.")
        start_background()
        return
    if options.dry_run:
        print(
            f"Python: {sys.executable}\nProjeto: {BASE_DIR}\nComando: python -m src.launcher --foreground"
        )
        return
    home = updater.managed_home(BASE_DIR)
    if home and not os.environ.get("PIA_READY_NONCE"):
        updater.start_installed(home)
        return
    if options.foreground:
        run_desktop()
    else:
        start_background()


if __name__ == "__main__":
    main()
