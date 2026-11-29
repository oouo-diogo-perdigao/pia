import importlib.util
import io
import json
import tarfile
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
WINDOWS = ROOT / "packaging" / "windows"
spec = importlib.util.spec_from_file_location(
    "prepare_windows_payload", WINDOWS / "prepare_payload.py"
)
payload = importlib.util.module_from_spec(spec)
spec.loader.exec_module(payload)


class WindowsPayloadTests(unittest.TestCase):
    def write_payload(self, path, version="1.2.3", extra=None, skip=None):
        with tarfile.open(path, "w:gz") as archive:
            for name in payload.REQUIRED:
                if name == skip:
                    continue
                content = (
                    json.dumps({"version": version}).encode()
                    if name == "release.json"
                    else name.encode()
                )
                entry = tarfile.TarInfo(name)
                entry.size = len(content)
                archive.addfile(entry, io.BytesIO(content))
            if extra:
                archive.addfile(extra)

    def test_preserves_prebuilt_bundle_from_c4_in_path_with_spaces(self):
        with tempfile.TemporaryDirectory(prefix="PIA staging ") as directory:
            root = Path(directory)
            archive = root / "pia-update-1.2.3.tar.gz"
            seed = root / "Semente da PIA"
            self.write_payload(archive)
            payload.prepare_payload(archive, seed, "1.2.3")
            bundle = "src/pia/assets/workspace.js"
            self.assertEqual((seed / bundle).read_bytes(), bundle.encode())
            self.assertTrue((seed / "packaging/bootstrap.py").is_file())

    def test_rejects_wrong_version_or_missing_bundle(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive = root / "payload.tar.gz"
            self.write_payload(archive, version="1.2.4")
            with self.assertRaisesRegex(ValueError, "versão"):
                payload.prepare_payload(archive, root / "seed", "1.2.3")
            self.write_payload(archive, skip="src/pia/assets/workspace.js")
            with self.assertRaises(KeyError):
                payload.prepare_payload(archive, root / "seed", "1.2.3")

    def test_rejects_traversal_links_and_case_insensitive_collision(self):
        link = tarfile.TarInfo("ponte")
        link.type = tarfile.SYMTYPE
        link.linkname = "README.md"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for entry in [
                tarfile.TarInfo("../fora.txt"),
                link,
                tarfile.TarInfo("readme.md"),
            ]:
                with self.subTest(entry=entry.name):
                    archive = root / "payload.tar.gz"
                    self.write_payload(archive, extra=entry)
                    with self.assertRaisesRegex(ValueError, "Caminho inválido"):
                        payload.prepare_payload(archive, root / "seed", "1.2.3")
                    self.assertFalse((root / "seed").exists())

    def test_setup_only_manages_its_installation_and_points_shortcuts_to_pia_exe(self):
        script = (WINDOWS / "pia.iss").read_text(encoding="utf-8")
        self.assertIn(r"DefaultDirName={localappdata}\Programs\PIA", script)
        self.assertIn("PrivilegesRequired=lowest", script)
        self.assertIn(r'DestDir: "{app}\releases\{#Version}"', script)
        for folder in ["userprograms", "userdesktop", "userstartup"]:
            self.assertIn(
                f'Name: "{{{folder}}}\\PIA"; Filename: "{{app}}\\PIA.exe"', script
            )
        cleanup = script.split("[UninstallDelete]", 1)[1].split("[Code]", 1)[0]
        self.assertNotIn("{userdocs}", cleanup)
        self.assertNotIn('filesandordirs; Name: "{app}"', cleanup)


if __name__ == "__main__":
    unittest.main()
