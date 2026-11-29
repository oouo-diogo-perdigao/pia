"""No Qt, network, account or installed desktop is used by these probes."""

import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from src import launcher, updater
import src

ROOT = Path(__file__).resolve().parents[1]


class InstalledLauncherTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="pia launcher tests ")
        self.home = Path(self.temp.name)
        self.slot = self.home / "releases/1.10.0"
        self.slot.mkdir(parents=True)
        (self.slot / "release.json").write_text(json.dumps({"version": "1.10.0"}))
        shutil.copyfile(ROOT / "packaging/bootstrap.py", self.home / "bootstrap.py")

    def tearDown(self):
        self.temp.cleanup()

    def test_clone_and_arbitrary_home_are_never_managed(self):
        with patch.dict(os.environ, {"PIA_INSTALL_HOME": str(self.home)}):
            self.assertEqual(updater.managed_home(self.slot), self.home)
            (self.slot / ".git").mkdir()
            self.assertIsNone(updater.managed_home(self.slot))
            self.assertIsNone(updater.managed_home(ROOT))
            self.assertIsNone(updater.managed_home(self.home))
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(updater.managed_home(self.slot))

    def test_background_and_foreground_entry_delegate_to_stable_bootstrap(self):
        with (
            patch.object(updater, "managed_home", return_value=self.home),
            patch.object(updater, "start_installed") as start,
        ):
            launcher.start_background()
            start.assert_called_once_with(self.home)
            start.reset_mock()
            with (
                patch.object(sys, "argv", ["pia", "--foreground"]),
                patch.dict(os.environ, {"PIA_READY_NONCE": ""}),
            ):
                launcher.main()
            start.assert_called_once_with(self.home)

    def test_stable_launch_uses_base_interpreter_and_paths_with_spaces(self):
        with patch.object(updater.subprocess, "Popen") as spawn:
            updater.start_installed(self.home)
        command = spawn.call_args.args[0]
        self.assertEqual(
            command[0], str(getattr(sys, "_base_executable", sys.executable))
        )
        self.assertEqual(
            command[1:], [str(self.home / "bootstrap.py"), "--home", str(self.home)]
        )
        self.assertEqual(spawn.call_args.kwargs["cwd"], self.home)
        self.assertNotIn("shell", spawn.call_args.kwargs)

    def test_readiness_token_is_scoped_to_installation_and_version(self):
        nonce = "synthetic-nonce"
        path = self.home / "logs" / ("ready-" + nonce + ".json")
        with (
            patch.dict(
                os.environ, {"PIA_READY_FILE": str(path), "PIA_READY_NONCE": nonce}
            ),
            patch.object(updater, "__file__", str(self.slot / "src/updater.py")),
        ):
            updater.signal_ready(self.home)
        self.assertEqual(
            json.loads(path.read_text()),
            {"nonce": nonce, "version": "1.10.0", "pid": os.getpid()},
        )
        with patch.dict(
            os.environ,
            {
                "PIA_READY_FILE": str(self.home / "outside.json"),
                "PIA_READY_NONCE": nonce,
            },
        ):
            with self.assertRaisesRegex(RuntimeError, "readiness path"):
                updater.signal_ready(self.home)

    def test_disabled_worker_never_creates_a_thread(self):
        with (
            patch.dict(os.environ, {"PIA_NO_AUTO_UPDATE": "1"}),
            patch.object(updater.threading, "Thread") as thread,
        ):
            self.assertIsNone(updater.start_worker(self.home))
            thread.assert_not_called()

    def test_worker_uses_a_separate_process_and_stops_without_a_real_wait(self):
        stop = Mock()
        stop.wait.side_effect = [False, True]
        stop.is_set.return_value = False
        with (
            patch.dict(os.environ, {"PIA_NO_AUTO_UPDATE": "0"}),
            patch.object(updater.threading, "Thread") as thread,
            patch.object(updater.subprocess, "run") as run,
        ):
            updater.start_worker(self.home, stop=stop)
            thread.call_args.kwargs["target"]()
        self.assertEqual(run.call_args.args[0][-1], "--check")
        self.assertEqual(run.call_args.kwargs["cwd"], self.home)
        self.assertEqual(stop.wait.call_args_list[0].args, (30,))

    def test_gui_loop_and_actual_http_bind_are_both_required(self):
        callbacks = []

        class Timer:
            def __init__(self, app):
                self.timeout = SimpleNamespace(connect=callbacks.append)
                self.stopped = False

            def start(self, interval):
                self.interval = interval

            def stop(self):
                self.stopped = True

        class App:
            @staticmethod
            def instance():
                return object()

        class HTTP:
            def server_activate(self):
                pass

        core, widgets, http = (
            ModuleType("PyQt6.QtCore"),
            ModuleType("PyQt6.QtWidgets"),
            ModuleType("src.HTTPServer"),
        )
        core.QTimer, widgets.QApplication, http.STTThreadingHTTPServer = (
            Timer,
            App,
            HTTP,
        )
        with (
            patch.dict(
                sys.modules,
                {
                    "PyQt6": ModuleType("PyQt6"),
                    "PyQt6.QtCore": core,
                    "PyQt6.QtWidgets": widgets,
                    "src.HTTPServer": http,
                },
            ),
            patch.object(updater, "signal_ready") as signal,
            patch.object(updater, "start_worker") as worker,
            patch.object(src, "HTTPServer", http, create=True),
        ):
            probe = launcher.managed_readiness(None, self.home)
            callbacks[0]()
            signal.assert_not_called()
            worker.assert_not_called()
            http.STTThreadingHTTPServer().server_activate()
            signal.assert_not_called()
            callbacks[0]()
            signal.assert_called_once_with(self.home)
            worker.assert_called_once_with(self.home)
            self.assertTrue(probe[1].stopped)


if __name__ == "__main__":
    unittest.main()
