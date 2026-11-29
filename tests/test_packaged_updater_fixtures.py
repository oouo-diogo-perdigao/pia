"""Fixture integrity and isolation; no desktop, service or real URL is opened."""

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.request import Request
import zipfile

ROOT = Path(__file__).resolve().parents[1]
FILES = ROOT / "tests/fixtures/packaged_updater"


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    value = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(value)
    return value


qa = module("qa_fixture_test", FILES / "qa_updater.py")
transport = module("qa_transport_test", FILES / "qa_transport.py")


def source_dist(root, version):
    root.mkdir()
    contents = {
        name: ((ROOT / name).read_bytes(), 0o644)
        for name in (
            "packaging/bootstrap.py",
            "src/updater.py",
            "src/launcher.py",
            "src/__init__.py",
        )
    }
    for name in (
        "README.md",
        "uv.lock",
        "pyproject.toml",
        "src/pia/assets/workspace.js",
        "src/pia/assets/workspace.css",
    ):
        contents[name] = (b"synthetic unit-test payload\n", 0o644)
    contents["release.json"] = (json.dumps({"version": version}).encode(), 0o644)
    archive = root / f"pia-update-{version}.tar.gz"
    qa.pack(archive, contents)
    (root / f"PIA-Setup-{version}.exe").write_bytes(b"synthetic exe, not executable")
    (root / f"pia_{version}_amd64.deb").write_bytes(b"synthetic deb, not installable")
    assets = {}
    for kind, name in (
        ("update", archive.name),
        ("windows", f"PIA-Setup-{version}.exe"),
        ("deb", f"pia_{version}_amd64.deb"),
    ):
        assets[kind] = {
            "name": name,
            "sha256": qa.sha(root / name),
            "url": "https://example.invalid/unit-test-only",
        }
    qa.write_json(
        root / "latest.json",
        {"version": version, "tag": "v" + version, "assets": assets},
    )
    (root / "SHA256SUMS").write_text(
        "".join(f"{item['sha256']}  {item['name']}\n" for item in assets.values())
    )
    return root


class PackagedFixtureTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="pia-qa-fixtures-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def build(self, version="0.1.988"):
        source = source_dist(self.root / "source", version)
        bundle = self.root / "bundle"
        qa.build(source, bundle, "a" * 40)
        return source, bundle

    def test_candidates_keep_all_source_bytes_except_explicit_injections(self):
        source, bundle = self.build()
        inventory = qa.verify(bundle)
        original = qa.entries(source / "pia-update-0.1.988.tar.gz")
        for case, item in inventory["cases"].items():
            candidate = qa.entries(bundle / item["archive"])
            self.assertEqual(candidate["uv.lock"], original["uv.lock"])
            self.assertEqual(candidate["pyproject.toml"], original["pyproject.toml"])
            self.assertEqual(
                candidate["packaging/bootstrap.py"], original["packaging/bootstrap.py"]
            )
            self.assertEqual(candidate["src/updater.py"], original["src/updater.py"])
            self.assertEqual(
                candidate["src/pia/assets/workspace.js"],
                original["src/pia/assets/workspace.js"],
            )
            self.assertEqual(
                item["actual_sha256"] != item["declared_sha256"], case == "bad-hash"
            )
        with self.assertRaisesRegex(ValueError, "existing material"):
            qa.build(source, bundle)

    def test_new_source_version_uses_021_022_and_requires_its_source_sha(self):
        source = source_dist(self.root / "source", "0.2.0")
        with self.assertRaisesRegex(ValueError, "source-feature"):
            qa.build(source, self.root / "bundle")
        qa.build(source, self.root / "bundle", "b" * 40)
        inventory = qa.verify(self.root / "bundle")
        self.assertEqual(
            {name: item["version"] for name, item in inventory["cases"].items()},
            {"valid": "0.2.1", "bad-hash": "0.2.1", "fail-before-ready": "0.2.2"},
        )
        self.assertEqual(inventory["source_feature"], "b" * 40)

    def test_extracted_bundle_creates_runs_and_keeps_each_execution_separate(self):
        _, bundle = self.build("0.2.0")
        archive = self.root / "portable.zip"
        with zipfile.ZipFile(archive, "w") as output:
            for path in bundle.rglob("*"):
                relative = path.relative_to(bundle)
                if path.is_file() and "runs" not in relative.parts:
                    output.write(path, relative.as_posix())
        extracted = self.root / "extracted"
        with zipfile.ZipFile(archive) as output:
            output.extractall(extracted)
        self.assertFalse((extracted / "runs").exists())
        qa.verify(extracted)
        first, first_root = qa.minimal_home(extracted, "valid")
        sentinel = first_root / "preserved.txt"
        sentinel.write_text("first execution")
        second, second_root = qa.minimal_home(extracted, "valid")
        self.assertNotEqual(first_root, second_root)
        self.assertEqual(sentinel.read_text(), "first execution")
        self.assertTrue(first.home.is_relative_to(extracted / "runs"))
        self.assertTrue(second.home.is_relative_to(extracted / "runs"))
        session = qa.new_session(extracted, first.home, "valid")
        next_session = qa.new_session(extracted, first.home, "valid")
        self.assertNotEqual(session.parent, next_session.parent)
        self.assertTrue(session.exists())
        self.assertTrue(next_session.exists())
        with patch.object(qa.subprocess, "Popen") as spawn:
            with self.assertRaisesRegex(ValueError, "minimal fixture"):
                qa.desktop(extracted, first.home, "valid")
            spawn.assert_not_called()

    def test_source_and_generated_tampering_are_rejected(self):
        source = source_dist(self.root / "source", "0.1.988")
        archive = source / "pia-update-0.1.988.tar.gz"
        original = archive.read_bytes()
        archive.write_bytes(original + b"tampered")
        with self.assertRaisesRegex(ValueError, "mismatch"):
            qa.build(source, self.root / "bundle")
        archive.write_bytes(original)
        qa.build(source, self.root / "bundle")
        manifest = self.root / "bundle/valid/latest.json"
        manifest.write_text(manifest.read_text() + " ")
        with self.assertRaisesRegex(ValueError, "Changed candidate/manifest"):
            qa.verify(self.root / "bundle")

    def test_local_opener_has_no_network_fallback(self):
        data = self.root / "fixture.json"
        data.write_bytes(b"local bytes")
        audit = self.root / "audit.jsonl"
        opener = transport.LocalOpener(
            {
                "bundle": str(self.root),
                "audit": str(audit),
                "routes": {qa.MANIFEST: {"path": data.name, "sha256": qa.sha(data)}},
            }
        )
        with opener.open(Request(qa.MANIFEST)) as response:
            self.assertEqual(response.url, qa.MANIFEST)
            self.assertEqual(response.read(), b"local bytes")
        with self.assertRaisesRegex(RuntimeError, "no network fallback"):
            opener.open(Request("https://example.invalid/unmapped"))
        self.assertEqual(len(audit.read_text().splitlines()), 1)

    def test_adapter_is_inactive_for_unrelated_python_invocations(self):
        with (
            patch.dict(os.environ, {transport.CAPABILITY: "nonexistent"}),
            patch.object(sys, "argv", ["unrelated.py", "--check"]),
        ):
            self.assertFalse(transport.install_for_worker())

    def test_invalid_capability_exits_before_bootstrap_execution(self):
        bundle = self.root / "bundle"
        home, session = bundle / "runs/home", bundle / "runs/session"
        home.mkdir(parents=True)
        session.mkdir()
        marker = home / "executed.txt"
        script = home / "bootstrap.py"
        script.write_text(
            f"from pathlib import Path\nPath({str(marker)!r}).write_text('must not execute')\n"
        )
        qa.write_json(home / ".qa-home.json", {"bundle": str(bundle)})
        capability = session / "session.json"
        qa.write_json(
            capability,
            {
                "kind": "pia-local-updater-fixture",
                "bundle": str(bundle),
                "home": str(home),
                "bootstrap_sha256": "0" * 64,
                "audit": str(session / "transport.jsonl"),
                "routes": {},
            },
        )
        env = {
            **os.environ,
            "PYTHONPATH": str(FILES),
            transport.CAPABILITY: str(capability),
        }
        result = subprocess.run(
            [sys.executable, str(script), "--check"],
            env=env,
            capture_output=True,
            timeout=10,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(marker.exists())

    def test_minimal_runtime_cannot_be_used_to_open_a_real_desktop(self):
        _, bundle = self.build()
        home = bundle / "runs/minimal"
        home.mkdir()
        qa.write_json(
            home / ".qa-home.json",
            {
                "bundle": str(bundle),
                "runtime_kind": "minimal-stdlib-fixture-no-project-dependencies",
            },
        )
        with patch.object(qa.subprocess, "Popen") as spawn:
            with self.assertRaisesRegex(ValueError, "minimal fixture"):
                qa.desktop(bundle, home, "valid")
            spawn.assert_not_called()


if __name__ == "__main__":
    unittest.main()
