"""Managed installs, offline: synthetic payloads, clock, network and processes."""

import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import sys
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "stable_bootstrap_test", ROOT / "packaging/bootstrap.py"
)
boot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(boot)


def payload(root, value):
    root.mkdir(parents=True, exist_ok=True)
    for name in boot.REQUIRED:
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps({"version": value})
            if name == "release.json"
            else "synthetic payload\n",
            encoding="utf-8",
            newline="\n",
        )
    (root / "pia_candidate_probe.py").write_text("VERSION = " + repr(value))
    return root


def archive(value, extras=(), dependency="same"):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz") as package:
        for name in boot.REQUIRED:
            text = (
                json.dumps({"version": value})
                if name == "release.json"
                else "synthetic payload\n"
            )
            if name == "pyproject.toml" and dependency != "same":
                text += dependency
            raw = text.encode()
            entry = tarfile.TarInfo(name)
            entry.size = len(raw)
            package.addfile(entry, io.BytesIO(raw))
        raw = ("VERSION = " + repr(value)).encode()
        entry = tarfile.TarInfo("pia_candidate_probe.py")
        entry.size = len(raw)
        package.addfile(entry, io.BytesIO(raw))
        for name, kind, raw in extras:
            entry = tarfile.TarInfo(name)
            entry.type = kind
            entry.size = len(raw) if kind == tarfile.REGTYPE else 0
            entry.linkname = "../../outside"
            package.addfile(entry, io.BytesIO(raw) if entry.size else None)
    return stream.getvalue()


class OfflineNetwork:
    def __init__(self, value="1.10.0", raw=None):
        self.value, self.raw = value, raw or archive(value)
        self.digest = hashlib.sha256(self.raw).hexdigest()
        self.calls = []
        self.tag, self.url, self.date = "v" + value, None, "2026-01-01T00:00:00Z"

    def download(self, url, path, limit):
        self.calls.append(url)
        if url == boot.MANIFEST_URL:
            asset = {
                "name": f"pia-update-{self.value}.tar.gz",
                "sha256": self.digest,
                "url": self.url
                or f"https://github.com/{boot.REPOSITORY}/releases/download/v{self.value}/pia-update-{self.value}.tar.gz",
            }
            Path(path).write_text(
                json.dumps(
                    {
                        "version": self.value,
                        "tag": self.tag,
                        "published_at": self.date,
                        "assets": {"update": asset},
                    }
                )
            )
        else:
            Path(path).write_bytes(self.raw)


class UpdaterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="pia updater tests ")
        self.root = Path(self.temp.name)
        self.home = self.root / "Installed PIA"
        self.now = 100000.0
        self.syncs, self.spawns, self.fail_versions = [], [], set()
        self.network = OfflineNetwork()
        self.install = boot.Installation(
            self.home,
            run=self.sync,
            spawn=self.spawn,
            network=self.network,
            clock=lambda: self.now,
            sleep=self.sleep,
            profile_lock=self.root / "profile/pia.lock",
        )
        (self.home / ("uv.exe" if os.name == "nt" else "uv")).write_text("fake uv")
        shutil.copyfile(ROOT / "packaging/bootstrap.py", self.home / "bootstrap.py")
        self.env = patch.dict(os.environ, {"PIA_NO_AUTO_UPDATE": "0"})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    def sleep(self, seconds):
        self.now += seconds

    def sync(self, command, **options):
        self.syncs.append((command, options))
        path = boot.Installation.environment_python(
            Path(options["env"]["UV_PROJECT_ENVIRONMENT"])
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("fake managed interpreter")
        return SimpleNamespace(returncode=0)

    def spawn(self, command, **options):
        value = options["cwd"].name
        self.spawns.append((command, options))
        process = SimpleNamespace(
            pid=100 + len(self.spawns),
            poll=lambda: 1 if value in self.fail_versions else None,
        )
        env = options["env"]
        if value not in self.fail_versions:
            boot.atomic_json(
                Path(env["PIA_READY_FILE"]),
                {"nonce": env["PIA_READY_NONCE"], "version": value, "pid": process.pid},
            )
        return process

    def first_install(self, value="1.9.0", preloaded=False):
        source = payload(self.root / ("seed-" + value), value)
        if preloaded:
            payload(self.install.slot(value), value)
        self.install.launch(source)
        return source

    def state(self):
        return self.install.load()

    def test_first_install_preloaded_payload_without_venv_and_older_seed(self):
        source = self.first_install(preloaded=True)
        self.assertEqual(self.state()["current_version"], "1.9.0")
        self.assertTrue(self.install.python(self.install.slot("1.9.0")).is_file())
        command, options = self.syncs[0]
        self.assertIn("--frozen", command)
        self.assertIn("--no-editable", command)
        self.assertIn("--managed-python", command)
        self.assertEqual(command[command.index("--extra") + 1], "podcast")
        self.assertEqual(
            Path(options["env"]["UV_PROJECT_ENVIRONMENT"]),
            self.home / "environments" / boot.descriptor(self.install.slot("1.9.0")),
        )
        self.assertEqual(options["cwd"], self.install.slot("1.9.0"))
        self.assertEqual(self.spawns[0][1]["cwd"], self.install.slot("1.9.0"))
        self.assertTrue(source.is_dir())
        old = payload(self.root / "old-seed", "1.8.0")
        self.assertFalse(self.install.seed(old))
        self.assertEqual(len(self.syncs), 1)
        if os.name == "nt":
            self.assertTrue(
                options["creationflags"] & __import__("subprocess").CREATE_NO_WINDOW
            )

    def test_semver_prepare_only_then_next_launch_preserves_storage(self):
        self.first_install()
        sentinels = [
            self.home / "cache/model.bin",
            self.home / "logs/keep.log",
            self.root / "profile/workspace.sqlite3",
        ]
        for path in sentinels:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("sentinel")
        self.assertTrue(self.install.check())
        self.assertEqual(self.state()["current_version"], "1.9.0")
        self.assertEqual(self.state()["pending_version"], "1.10.0")
        self.assertEqual(len(self.spawns), 1)
        self.assertFalse(self.install.check(force=True))
        self.install.launch()
        self.assertEqual(self.state()["current_version"], "1.10.0")
        self.assertEqual(self.state()["previous_version"], "1.9.0")
        self.assertIsNone(self.state()["pending_version"])
        for path in sentinels:
            self.assertEqual(path.read_text(), "sentinel")
        for value in ("1.9.0", "1.10.0"):
            self.assertEqual(
                (self.install.slot(value) / "cache").resolve(), self.home / "cache"
            )

    def test_equal_old_interval_and_explicit_disable_do_not_download_payload(self):
        self.first_install()
        for value in ("1.9.0", "1.8.9"):
            self.network = self.install.network = OfflineNetwork(value)
            self.assertFalse(self.install.check(force=True))
            self.assertEqual(self.network.calls, [boot.MANIFEST_URL])
        self.network.calls.clear()
        self.assertFalse(self.install.check())
        self.assertFalse(self.network.calls)
        with patch.dict(os.environ, {"PIA_NO_AUTO_UPDATE": "1"}):
            self.assertFalse(self.install.check(force=True))
        self.assertFalse(self.network.calls)

    def test_bad_hash_keeps_valid_pending_and_discards_download(self):
        self.first_install()
        self.assertTrue(self.install.check())
        bad = self.install.network = OfflineNetwork("2.0.0")
        bad.digest = "0" * 64
        self.assertFalse(self.install.check(force=True))
        self.assertEqual(self.state()["pending_version"], "1.10.0")
        self.assertEqual(self.state()["current_version"], "1.9.0")
        self.assertEqual(self.state()["last_error"], "sha256-mismatch")
        self.assertFalse(list((self.home / "staging").glob("update-*")))
        self.assertFalse(self.install.slot("2.0.0").exists())

    def test_sync_failure_keeps_active_and_pending(self):
        self.first_install()
        self.assertTrue(self.install.check())
        self.install.network = OfflineNetwork(
            "2.0.0", raw=archive("2.0.0", dependency="changed")
        )
        self.install.run = lambda *a, **kw: SimpleNamespace(returncode=1)
        self.assertFalse(self.install.check(force=True))
        self.assertEqual(self.state()["pending_version"], "1.10.0")
        self.assertEqual(self.state()["last_error"], "dependency-sync-failed")
        self.assertEqual(self.state()["current_version"], "1.9.0")

    def test_code_only_update_reuses_neutral_env_without_sync_and_imports_candidate(
        self,
    ):
        self.first_install()
        previous_environment = (self.install.slot("1.9.0") / ".venv").resolve()
        with patch.object(self.install, "sync", wraps=self.install.sync) as prepare:
            self.install.run = Mock(
                side_effect=AssertionError("no uv or network needed")
            )
            self.assertTrue(self.install.check())
            self.install.run.assert_not_called()
            prepare.assert_not_called()
        candidate = self.install.slot("1.10.0")
        self.assertEqual((candidate / ".venv").resolve(), previous_environment)
        packages = previous_environment / "Lib/site-packages"
        packages.mkdir(parents=True)
        (packages / "pia_candidate_probe.py").write_text(
            "VERSION = 'old installed wheel'"
        )
        with patch.object(sys, "path", [str(candidate), str(packages), *sys.path]):
            self.assertEqual(
                runpy.run_module("pia_candidate_probe")["VERSION"], "1.10.0"
            )
        self.fail_versions.add("1.10.0")
        self.install.launch()
        self.assertEqual(self.state()["current_version"], "1.9.0")
        self.assertTrue(self.install.environment_python(previous_environment).is_file())

    def test_old_prepared_slot_format_reuses_env_and_pins_owner_during_cleanup(self):
        self.first_install()
        old = self.install.slot("1.9.0")
        neutral = (old / ".venv").resolve()
        if os.name == "nt":
            (old / ".venv").rmdir()
        else:
            (old / ".venv").unlink()
        shutil.copytree(neutral, old / ".venv")
        neutral.rename(self.root / "saved-neutral-environment")
        self.install.run = Mock(
            side_effect=AssertionError("legacy prepared environment must work offline")
        )
        self.assertTrue(self.install.check())
        self.assertEqual(
            (self.install.slot("1.10.0") / ".venv").resolve(), old / ".venv"
        )
        self.install.launch()
        self.install.network = OfflineNetwork("2.0.0")
        self.assertTrue(self.install.check(force=True))
        self.install.launch()
        self.install.run.assert_not_called()
        with patch.object(sys, "path", [str(self.install.slot("2.0.0")), *sys.path]):
            self.assertEqual(
                runpy.run_module("pia_candidate_probe")["VERSION"], "2.0.0"
            )
        # The old slot is an environment anchor, not an eligible obsolete slot.
        self.assertTrue(old.is_dir())
        self.assertTrue(self.install.environment_python(old / ".venv").is_file())
        self.assertEqual(self.state()["current_version"], "2.0.0")

    def test_changed_descriptors_create_separate_env_and_preserve_rollback_env(self):
        self.first_install()
        original = (self.install.slot("1.9.0") / ".venv").resolve()
        self.install.network = OfflineNetwork(
            "2.0.0", raw=archive("2.0.0", dependency="changed")
        )
        self.assertTrue(self.install.check())
        candidate = (self.install.slot("2.0.0") / ".venv").resolve()
        self.assertNotEqual(original, candidate)
        self.assertEqual(len(self.syncs), 2)
        self.fail_versions.add("2.0.0")
        self.install.launch()
        self.assertEqual(self.state()["current_version"], "1.9.0")
        self.assertTrue(self.install.environment_python(original).is_file())

    def test_offline_failure_is_sanitized_and_retry_is_rate_limited(self):
        self.first_install()

        def fail(*args):
            raise RuntimeError("https://example.invalid/?secret=do-not-log")

        self.install.network.download = fail
        self.assertFalse(self.install.check())
        self.assertEqual(self.state()["last_error"], "preparation-failed")
        self.assertNotIn("do-not-log", (self.home / "logs/updater.log").read_text())
        self.assertFalse(self.install.check())

    def test_manifest_tag_origin_and_date_are_checked_before_payload_download(self):
        self.first_install()
        for field, value in (
            ("tag", "v8.0.0"),
            ("url", "https://attacker.invalid/payload"),
            ("date", "yesterday"),
        ):
            network = self.install.network = OfflineNetwork()
            setattr(network, field, value)
            self.assertFalse(self.install.check(force=True))
            self.assertEqual(network.calls, [boot.MANIFEST_URL])
        for url in (
            "http://github.com/a",
            "https://github.com.attacker.invalid/a",
            "https://a:b@github.com/a",
        ):
            with self.assertRaises(boot.UpdateError):
                boot.trusted_url(url)

    def test_unsafe_tar_paths_links_duplicates_and_expansion_limit(self):
        self.first_install()
        for name, kind in (
            ("../outside", tarfile.REGTYPE),
            ("/outside", tarfile.REGTYPE),
            ("C:/outside", tarfile.REGTYPE),
            ("src\\outside", tarfile.REGTYPE),
            ("src/linked", tarfile.SYMTYPE),
            ("src/hard", tarfile.LNKTYPE),
            ("cache/overwrite", tarfile.REGTYPE),
            ("README.md", tarfile.REGTYPE),
        ):
            with self.subTest(name=name):
                self.install.network = OfflineNetwork(
                    raw=archive("1.10.0", [(name, kind, b"x")])
                )
                self.assertFalse(self.install.check(force=True))
                self.assertIsNone(self.state()["pending_version"])
        with patch.object(boot, "MAX_EXPANDED", 1):
            self.install.network = OfflineNetwork()
            self.assertFalse(self.install.check(force=True))
            self.assertEqual(self.state()["last_error"], "expanded-limit")
        self.assertFalse((self.root / "outside").exists())

    def test_payload_version_mismatch_never_syncs_or_becomes_pending(self):
        self.first_install()
        self.install.network = OfflineNetwork("2.0.0", raw=archive("1.10.0"))
        self.assertFalse(self.install.check(force=True))
        self.assertEqual(len(self.syncs), 1)
        self.assertIsNone(self.state()["pending_version"])
        self.assertEqual(self.state()["last_error"], "payload-version-mismatch")

    def test_crashing_candidate_rolls_back_once_and_is_not_offered_again(self):
        self.first_install()
        self.assertTrue(self.install.check())
        self.fail_versions.add("1.10.0")
        self.install.launch()
        self.assertEqual(
            [options["cwd"].name for _, options in self.spawns],
            ["1.9.0", "1.10.0", "1.9.0"],
        )
        self.assertEqual(self.state()["current_version"], "1.9.0")
        self.assertIn("1.10.0", self.state()["failed_versions"])
        self.assertIsNone(self.state()["pending_version"])
        self.assertFalse(self.install.check(force=True))

    def test_interrupted_promotion_and_state_file_recovery(self):
        self.first_install()
        self.assertTrue(self.install.check())
        with self.install.state() as data:
            data["activation"] = {
                "version": "1.10.0",
                "previous_version": "1.9.0",
                "nonce": "interrupted",
            }
        self.install.launch()
        self.assertEqual(self.state()["current_version"], "1.9.0")
        self.assertIn("1.10.0", self.state()["failed_versions"])
        (self.home / "state.json").write_text("{interrupted")
        self.assertEqual(self.state()["current_version"], "1.9.0")
        self.assertTrue(list((self.home / "logs").glob("state-invalid-*")))

    def test_interrupted_ordinary_reopening_keeps_only_confirmed_version(self):
        self.first_install()
        with self.install.state() as data:
            data["activation"] = {
                "version": "1.9.0",
                "previous_version": None,
                "nonce": "interrupted",
                "promotion": False,
            }
        self.install.launch()
        self.assertEqual(self.state()["current_version"], "1.9.0")
        self.assertNotIn("1.9.0", self.state()["failed_versions"])

    def test_atomic_write_failure_preserves_previous_state(self):
        self.first_install()
        before = (self.home / "state.json").read_bytes()
        with patch.object(
            boot.os, "replace", side_effect=OSError("synthetic disk failure")
        ):
            with self.assertRaises(OSError):
                with self.install.state() as data:
                    data["current_version"] = "9.0.0"
        self.assertEqual((self.home / "state.json").read_bytes(), before)
        self.assertEqual(self.state()["current_version"], "1.9.0")

    def test_broken_fallback_is_not_retried_recursively(self):
        self.first_install()
        self.install.check()
        self.fail_versions.update({"1.9.0", "1.10.0"})
        with self.assertRaisesRegex(boot.UpdateError, "fallback-failed"):
            self.install.launch()
        self.assertEqual(len(self.spawns), 3)
        self.assertIsNone(self.state()["activation"])
        self.assertEqual(self.state()["last_error"], "fallback-failed")

    @unittest.skipUnless(os.name == "nt", "Windows Job Object API")
    def test_windows_failed_candidate_scope_terminates_children_and_closes_handle(self):
        process = MagicMock(spec=boot.subprocess.Popen)
        process._handle = 123
        kernel = Mock()
        kernel.CreateJobObjectW.return_value = 789
        kernel.AssignProcessToJobObject.return_value = 1
        with patch("ctypes.WinDLL", return_value=kernel):
            scope = boot.ProcessScope(process)
            scope.terminate()
            scope.close()
        kernel.AssignProcessToJobObject.assert_called_once_with(789, 123)
        kernel.TerminateJobObject.assert_called_once_with(789, 1)
        kernel.CloseHandle.assert_called_once_with(789)

    def test_worker_lock_and_second_click_leave_pending_unmodified(self):
        self.first_install()
        self.assertTrue(self.install.check())
        worker = boot.Lock(self.home / "worker.lock")
        self.assertTrue(worker.acquire())
        try:
            self.assertFalse(self.install.check(force=True))
        finally:
            worker.close()
        launching = boot.Lock(self.home / "launch.lock")
        self.assertTrue(launching.acquire())
        try:
            with self.assertRaisesRegex(boot.UpdateError, "busy"):
                self.install.launch()
        finally:
            launching.close()
        profile = boot.Lock(self.root / "profile/pia.lock")
        self.assertTrue(profile.acquire())
        try:
            self.assertEqual(self.install.launch(), "already-running")
        finally:
            profile.close()
        self.assertEqual(self.state()["pending_version"], "1.10.0")
        self.assertEqual(self.state()["current_version"], "1.9.0")

    def test_readiness_timeout_kills_candidate_before_starting_fallback(self):
        self.first_install()
        self.install.check()
        spawner = self.spawn
        terminated = []

        def no_signal(command, **options):
            if options["cwd"].name != "1.10.0":
                return spawner(command, **options)
            return SimpleNamespace(
                pid=99,
                poll=lambda: None,
                terminate=lambda: terminated.append(True),
                wait=lambda timeout: 1,
            )

        self.install.spawn = no_signal
        self.install.launch(timeout=0.2)
        self.assertEqual(terminated, [True])
        self.assertEqual(self.state()["current_version"], "1.9.0")

    def test_obsolete_slots_are_pruned_without_following_shared_storage(self):
        self.first_install()
        (self.home / "cache/keep").write_text("keep")
        self.install.check()
        self.install.launch()
        self.install.network = OfflineNetwork("2.0.0")
        self.install.check(force=True)
        self.install.launch()
        self.assertFalse(self.install.slot("1.9.0").exists())
        self.assertTrue(self.install.slot("1.10.0").exists())
        self.assertEqual((self.home / "cache/keep").read_text(), "keep")
        self.assertEqual(self.state()["previous_version"], "1.10.0")


if __name__ == "__main__":
    unittest.main()
