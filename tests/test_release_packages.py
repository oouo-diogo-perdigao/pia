"""Exercise the release builder and interrupted uploads without a GitHub account."""

import hashlib
import importlib.util
import json
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def load_script(name):
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "packaging" / f"{name}.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


release = load_script("release")
with patch.dict(sys.modules, release=release):
    publisher = load_script("publish_release")

TAG = "v1.10.0"
REPO = "example/pia"
COMMIT = "a" * 40


class PackageTests(unittest.TestCase):
    def test_release_workflow_builds_only_created_tags_and_limits_write_access(self):
        import yaml

        workflow = yaml.load(
            (ROOT / ".github/workflows/release.yml").read_bytes(),
            Loader=yaml.BaseLoader,
        )
        self.assertEqual(workflow["on"], {"push": {"tags": ["v*"]}})
        jobs = workflow["jobs"]
        self.assertEqual(
            jobs["linux"]["if"], "github.event.created && !github.event.deleted"
        )
        self.assertEqual(jobs["windows"]["needs"], "linux")
        self.assertEqual(set(jobs["publish"]["needs"]), {"linux", "windows"})
        for name, job in jobs.items():
            permissions = job.get("permissions", workflow["permissions"])
            self.assertEqual(
                permissions["contents"], "write" if name == "publish" else "read"
            )

    def test_stable_tag(self):
        self.assertEqual(release.version_for(TAG), "1.10.0")
        for tag in ("v", "v1.01.0", "v1.0.0-rc.1", "v1.0.0/other", "1.2.3"):
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                release.version_for(tag)

    def test_payload_uses_built_bundle_and_only_distributed_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            for name in release.REQUIRED | {
                "Plugins/example/pia.json",
                "config/schema.json",
            }:
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"from checkout")
            subprocess.run(["git", "add", "."], cwd=root, check=True)
            subprocess.run(
                ["git", "update-index", "--chmod=+x", "src/launcher.py"],
                cwd=root,
                check=True,
            )
            (root / release.BUNDLE).write_bytes(b"from build")
            (root / "src" / "local-only.txt").write_bytes(b"local")
            path = release.build_payload(root, root / "dist", TAG)
            with tarfile.open(path) as tar:
                self.assertEqual(tar.extractfile(release.BUNDLE).read(), b"from build")
                self.assertEqual(
                    json.load(tar.extractfile("release.json")), {"version": "1.10.0"}
                )
                self.assertEqual(tar.getmember("src/launcher.py").mode, 0o755)
                self.assertEqual(tar.getmember(release.BUNDLE).mode, 0o644)
                self.assertNotIn("src/local-only.txt", tar.getnames())
                self.assertIn("Plugins/example/pia.json", tar.getnames())
            digest = release.sha256(path)
            self.assertEqual(
                digest, release.sha256(release.build_payload(root, root / "dist", TAG))
            )

    def test_manifest_describes_final_bytes(self):
        with tempfile.TemporaryDirectory() as temp:
            dist = Path(temp)
            names = release.asset_names("1.10.0")
            for name in names.values():
                (dist / name).write_bytes(name.encode())
            paths = release.release_files(dist, TAG, REPO, "2026-01-01T00:00:00Z")
            self.assertEqual(len(paths), 5)
            manifest = json.loads((dist / "latest.json").read_bytes())
            self.assertEqual(manifest["tag"], TAG)
            lines = (dist / "SHA256SUMS").read_text().splitlines()
            for kind, name in names.items():
                digest = hashlib.sha256(name.encode()).hexdigest()
                self.assertIn(f"{digest}  {name}", lines)
                self.assertEqual(
                    manifest["assets"][kind],
                    {
                        "name": name,
                        "url": f"https://github.com/{REPO}/releases/download/{TAG}/{name}",
                        "sha256": digest,
                    },
                )


class PublishTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dist = Path(temp.name)
        for name in release.asset_names("1.10.0").values():
            (self.dist / name).write_bytes(name.encode())
        self.remote = []
        self.writes = []
        self.fail_upload = True
        self.tag_commit = COMMIT
        self.seen_latest = None
        self.mock = patch.object(publisher, "gh", side_effect=self.github)
        self.mock.start()
        self.addCleanup(self.mock.stop)

    def github(self, *args):
        if args[0] == "api":
            if "--paginate" in args:
                return json.dumps([self.remote])
            if "/ref/tags/" in args[-1]:
                return json.dumps(
                    {"object": {"type": "commit", "sha": self.tag_commit}}
                )
            return json.dumps(self.remote[0])
        action = args[1]
        self.writes.append(action)
        if action == "create":
            self.remote.append(
                {
                    "id": 1,
                    "tag_name": TAG,
                    "target_commitish": COMMIT,
                    "draft": True,
                    "prerelease": False,
                    "created_at": "2026-01-01T00:00:00Z",
                    "assets": [],
                }
            )
        elif action == "upload":
            for path in map(Path, args[5:]):
                self.remote[0]["assets"].append(
                    {
                        "name": path.name,
                        "size": path.stat().st_size,
                        "digest": "sha256:" + release.sha256(path),
                        "state": "uploaded",
                    }
                )
                if self.fail_upload:
                    self.fail_upload = False
                    raise RuntimeError("simulated interrupted upload")
        elif action == "edit":
            self.seen_latest = args[-1]
            self.remote[0]["draft"] = False
        else:
            self.fail(f"Operação inesperada: {args}")

    def publish(self):
        publisher.publish(REPO, TAG, COMMIT, self.dist)

    def test_resume_only_matching_draft_and_leave_identical_release_untouched(self):
        with self.assertRaises(RuntimeError):
            self.publish()
        self.assertTrue(self.remote[0]["draft"])
        self.assertEqual(len(self.remote[0]["assets"]), 1)
        self.publish()
        self.assertEqual(len(self.remote[0]["assets"]), 5)
        self.assertEqual(self.seen_latest, "--latest=true")
        self.writes.clear()
        self.publish()
        self.assertEqual(self.writes, [])
        (self.dist / "PIA-Setup-1.10.0.exe").write_bytes(b"altered binary")
        with self.assertRaises(ValueError):
            self.publish()
        self.assertEqual(self.writes, [])

    def test_wrong_commit_or_missing_build_prevents_remote_write(self):
        self.tag_commit = "b" * 40
        with self.assertRaises(ValueError):
            self.publish()
        self.tag_commit = COMMIT
        (self.dist / "pia_1.10.0_amd64.deb").unlink()
        with self.assertRaises(ValueError):
            self.publish()
        self.assertEqual(self.writes, [])

    def test_different_draft_asset_is_preserved(self):
        with self.assertRaises(RuntimeError):
            self.publish()
        self.remote[0]["assets"][0]["digest"] = "sha256:other"
        self.writes.clear()
        with self.assertRaises(ValueError):
            self.publish()
        self.assertEqual(self.writes, [])
        self.assertTrue(self.remote[0]["draft"])

    def test_older_tag_does_not_become_latest(self):
        with self.assertRaises(RuntimeError):
            self.publish()
        self.remote.append({"tag_name": "v2.0.0", "prerelease": False, "draft": False})
        self.publish()
        self.assertEqual(self.seen_latest, "--latest=false")
