"""Thin installed-mode adapter; development clones never prepare updates."""

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import threading


def managed_home(base=None):
    base = Path(base or Path(__file__).resolve().parents[1]).resolve()
    raw = os.environ.get("PIA_INSTALL_HOME")
    if not raw or (base / ".git").exists():
        return None
    home = Path(raw).resolve()
    if base.parent != home / "releases" or not (home / "bootstrap.py").is_file():
        return None
    try:
        value = json.loads((base / "release.json").read_text())["version"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return home if value == base.name else None


def stable_module(home):
    spec = importlib.util.spec_from_file_location(
        "pia_stable_bootstrap", Path(home) / "bootstrap.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def start_installed(home):
    """Run stable recovery using the base interpreter, outside the slot's venv."""
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    return subprocess.Popen(
        [
            str(getattr(sys, "_base_executable", sys.executable)),
            str(Path(home) / "bootstrap.py"),
            "--home",
            str(home),
        ],
        cwd=home,
        creationflags=flags,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=sys.platform != "win32",
    )


def signal_ready(home):
    """Called only once HTTP has bound and the Qt event loop is running."""
    module = stable_module(home)
    raw, nonce = os.environ.get("PIA_READY_FILE"), os.environ.get("PIA_READY_NONCE")
    if not raw or not nonce:
        return
    path = Path(raw)
    if (
        path.resolve().parent != Path(home).resolve() / "logs"
        or path.name != "ready-" + nonce + ".json"
    ):
        raise RuntimeError("Invalid managed readiness path")
    module.atomic_json(
        path,
        {
            "nonce": nonce,
            "version": Path(__file__).resolve().parents[1].name,
            "pid": os.getpid(),
        },
    )


def start_worker(home, *, stop=None):
    if os.environ.get("PIA_NO_AUTO_UPDATE") == "1":
        return None
    stop = stop or threading.Event()

    def work():
        # The supervisor first commits readiness/current_version. Never gate UI on network.
        if stop.wait(30):
            return
        module = stable_module(home)
        while not stop.is_set():
            # The child owns worker.lock independently of the desktop lifetime.
            # Closing PIA must not abandon an ongoing uv sync without its lock.
            subprocess.run(
                [
                    str(getattr(sys, "_base_executable", sys.executable)),
                    str(Path(home) / "bootstrap.py"),
                    "--home",
                    str(home),
                    "--check",
                ],
                cwd=home,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW
                if sys.platform == "win32"
                else 0,
                start_new_session=sys.platform != "win32",
                check=False,
            )
            if stop.wait(module.INTERVAL):
                break

    thread = threading.Thread(target=work, name="pia-updater", daemon=True)
    thread.start()
    return thread
