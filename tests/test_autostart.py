"""Inicialização: o arquivo de login aponta para a bandeja, não para o servidor cru."""

import importlib.util
from pathlib import Path
import unittest
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "autostart_under_test", ROOT / "src/autostart.py"
)
autostart = importlib.util.module_from_spec(spec)
spec.loader.exec_module(autostart)


class AutostartTests(unittest.TestCase):
    def test_linux_entry_runs_the_shell_script(self):
        text = autostart.desktop_contents(ROOT, enabled=True)
        self.assertIn('Exec=bash "', text)
        self.assertIn("start.sh", text.replace("\\", "/"))
        self.assertIn("X-GNOME-Autostart-enabled=true", text)
        self.assertNotIn("python -m server", text)

    def test_disabled_flag_is_explicit(self):
        text = autostart.desktop_contents(ROOT, enabled=False)
        self.assertFalse(autostart.gnome_autostart_is_enabled(text))

    def test_missing_flag_counts_as_enabled(self):
        self.assertTrue(
            autostart.gnome_autostart_is_enabled("[Desktop Entry]\nType=Application\n")
        )

    def test_windows_login_runs_the_same_start_script(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bash = root / "Git/bin/bash.exe"
            bash.parent.mkdir(parents=True)
            bash.touch()
            with (
                patch.object(autostart, "project_dir", return_value=root),
                patch.object(
                    autostart, "windows_startup_dir", return_value=root / "startup"
                ),
                patch.object(autostart, "git_bash", return_value=bash),
                patch.object(autostart.subprocess, "run") as run,
            ):
                self.assertTrue(autostart._set_windows(True))
            command = run.call_args.args[0][-1]
            self.assertIn("bash.exe", command)
            self.assertIn("start.sh", command)
            self.assertNotIn("pia_launcher.py", command)
            self.assertNotIn("PIA Server Python.exe", command)

    def test_windows_installed_login_targets_stable_exe_with_spaces(self):
        with tempfile.TemporaryDirectory(prefix="PIA test ") as directory:
            home = Path(directory) / "Programs for User" / "PIA"
            slot = home / "releases" / "1.2.3"
            slot.mkdir(parents=True)
            (slot / "release.json").write_text('{"version":"1.2.3"}', encoding="utf-8")
            launcher = home / "PIA.exe"
            launcher.touch()
            startup = Path(directory) / "Startup User"

            with (
                patch.object(autostart, "project_dir", return_value=slot),
                patch.object(autostart, "windows_startup_dir", return_value=startup),
                patch.object(autostart, "git_bash") as bash,
                patch.object(autostart.subprocess, "run") as run,
            ):
                self.assertTrue(autostart._set_windows(True))
                command = run.call_args.args[0][-1]
                self.assertIn(f"$link.TargetPath = '{launcher}';", command)
                self.assertIn("$link.Arguments = '';", command)
                self.assertIn(f"$link.WorkingDirectory = '{home}';", command)
                bash.assert_not_called()

                shortcut = startup / "PIA.lnk"
                shortcut.touch()
                run.reset_mock()
                self.assertTrue(autostart._set_windows(False))
                self.assertFalse(shortcut.exists())
                run.assert_not_called()

    def test_linux_installed_login_targets_debian_launcher_and_can_be_disabled(self):
        with tempfile.TemporaryDirectory(prefix="PIA test ") as directory:
            root = Path(directory)
            slot = root / "PIA data" / "releases" / "1.2.3"
            slot.mkdir(parents=True)
            (slot / "release.json").write_text('{"version":"1.2.3"}', encoding="utf-8")
            desktop = root / "Configuracao local" / "autostart" / autostart.DESKTOP_NAME
            launcher = root / "usr" / "bin" / "pia"
            launcher.parent.mkdir(parents=True)
            launcher.touch()

            with (
                patch.dict(
                    autostart.os.environ,
                    {"XDG_CONFIG_HOME": str(desktop.parent.parent)},
                ),
                patch.object(autostart, "project_dir", return_value=slot),
                patch.object(autostart, "LINUX_LAUNCHER", launcher),
                patch.object(autostart.sys, "platform", "linux"),
            ):
                self.assertTrue(autostart.set_enabled(True))
                text = desktop.read_text(encoding="utf-8")
                escaped = str(launcher).replace("\\", "\\\\\\\\")
                self.assertIn(f'Exec="{escaped}"\n', text)
                self.assertNotIn("start.sh", text)
                self.assertNotIn(str(slot), text)
                self.assertTrue(autostart.is_enabled())
                self.assertTrue(autostart.set_enabled(False))
                self.assertFalse(autostart.is_enabled())

    def test_a_clone_named_releases_still_uses_start_sh(self):
        with tempfile.TemporaryDirectory(prefix="Clone PIA ") as directory:
            clone = Path(directory) / "releases" / "snap shot"
            self.assertIsNone(autostart.installed_launcher(clone, windows=True))
            text = autostart.desktop_contents(clone, enabled=True)
            self.assertIn('Exec=bash "', text)
            self.assertIn("snap shot", text)
            self.assertIn('start.sh"', text)

    def test_server_only_launcher_is_gone(self):
        self.assertFalse((ROOT / "startup" / "piaSATServer.sh").exists())


if __name__ == "__main__":
    unittest.main()
