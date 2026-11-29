"""Liga ou desliga a entrada da PIA no login com o lançador da instalação ou do clone."""

from __future__ import annotations

import os
import subprocess
import shutil
import sys
from pathlib import Path
from src.config_paths import BASE_DIR

DESKTOP_NAME = "piaSAT.desktop"
SHORTCUT_NAME = "PIA.lnk"
LINUX_LAUNCHER = Path("/usr/bin/pia")
# Atalhos antigos que abriam só o servidor, sem a bandeja.
OLD_WINDOWS_SHORTCUTS = ("piaServer.lnk", "piaSATServer.lnk")


def project_dir() -> Path:
    return BASE_DIR


def linux_desktop_file() -> Path:
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    if not config_home.is_absolute():
        config_home = Path.home() / ".config"
    return config_home / "autostart" / DESKTOP_NAME


def windows_startup_dir() -> Path:
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
        ) as key:
            path = Path(os.path.expandvars(winreg.QueryValueEx(key, "Startup")[0]))
            if path.is_absolute():
                return path
    except (ImportError, OSError):
        pass
    appdata = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    return appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"


def git_bash() -> Path:
    candidates = []
    git = shutil.which("git")
    if git:
        candidates.append(Path(git).resolve().parents[1] / "bin" / "bash.exe")
    for name in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        base = os.getenv(name)
        if base:
            candidates.extend(
                (
                    Path(base) / "Git/bin/bash.exe",
                    Path(base) / "Programs/Git/bin/bash.exe",
                )
            )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise RuntimeError("Git Bash não encontrado. Execute install.sh pelo Git Bash.")


def installed_launcher(
    project: Path, *, windows: bool, require_exists: bool = True
) -> Path | None:
    if project.parent.name != "releases" or not (project / "release.json").is_file():
        return None
    launcher = project.parent.parent / "PIA.exe" if windows else LINUX_LAUNCHER
    if require_exists and not launcher.is_file():
        raise RuntimeError(f"Lançador da instalação não encontrado: {launcher}")
    return launcher


def _desktop_exec_arg(path: Path) -> str:
    argument = str(path).replace("\\", "\\\\").replace("%", "%%")
    for character in ('"', "`", "$"):
        argument = argument.replace(character, "\\" + character)
    # A chave Exec aplica o escape geral do Desktop Entry antes das aspas.
    return '"' + argument.replace("\\", "\\\\") + '"'


def desktop_contents(project: Path, *, enabled: bool) -> str:
    launcher = installed_launcher(project, windows=False, require_exists=enabled)
    if launcher:
        command, directory, icon = _desktop_exec_arg(launcher), launcher.parent, "pia"
    else:
        command = "bash " + _desktop_exec_arg(project / "start.sh")
        directory, icon = project, project / "src" / "images" / "pia.png"
    flag = "true" if enabled else "false"
    return (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=PIA\n"
        f"Exec={command}\n"
        f"Path={directory}\n"
        f"Icon={icon}\n"
        "Terminal=false\n"
        f"X-GNOME-Autostart-enabled={flag}\n"
        "X-GNOME-Autostart-Delay=5\n"
    )


def gnome_autostart_is_enabled(text: str) -> bool:
    for line in text.splitlines():
        if line.strip().lower().startswith("x-gnome-autostart-enabled="):
            return line.split("=", 1)[1].strip().lower() == "true"
    return True


def is_enabled() -> bool:
    if sys.platform == "win32":
        return (windows_startup_dir() / SHORTCUT_NAME).is_file()
    desktop = linux_desktop_file()
    if not desktop.is_file():
        return False
    return gnome_autostart_is_enabled(desktop.read_text(encoding="utf-8"))


def set_enabled(enabled: bool) -> bool:
    if sys.platform == "win32":
        return _set_windows(enabled)
    _set_linux(enabled)
    return True


def _set_linux(enabled: bool) -> None:
    desktop = linux_desktop_file()
    desktop.parent.mkdir(parents=True, exist_ok=True)
    desktop.write_text(
        desktop_contents(project_dir(), enabled=enabled),
        encoding="utf-8",
    )


def _set_windows(enabled: bool) -> bool:
    startup = windows_startup_dir()
    startup.mkdir(parents=True, exist_ok=True)
    for name in OLD_WINDOWS_SHORTCUTS:
        (startup / name).unlink(missing_ok=True)

    shortcut = startup / SHORTCUT_NAME
    if not enabled:
        shortcut.unlink(missing_ok=True)
        return True

    project = project_dir()
    exe = installed_launcher(project, windows=True)
    if exe:
        arguments = ""
        working_directory = exe.parent
    else:
        exe = git_bash()
        arguments = '--noprofile --norc "' + (project / "start.sh").as_posix() + '"'
        working_directory = project

    command = (
        "$shell = New-Object -ComObject WScript.Shell; "
        f"$link = $shell.CreateShortcut({_ps(shortcut)}); "
        f"$link.TargetPath = {_ps(exe)}; "
        f"$link.Arguments = {_ps(arguments)}; "
        f"$link.WorkingDirectory = {_ps(working_directory)}; "
        "$link.WindowStyle = 7; "
        "$link.Save()"
    )
    subprocess.run(
        ["powershell", "-NoProfile", "-Command", command],
        check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return True


def _ps(value: Path | str) -> str:
    return "'" + str(value).replace("'", "''") + "'"
