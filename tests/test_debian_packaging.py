import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest


REPO = Path(__file__).resolve().parents[1]
DEB_FILES = REPO / "packaging/deb"
VERSION = "9.8.7"
UV_ARCHIVE = os.environ.get("PIA_DEB_UV_ARCHIVE")
BUNDLE = b"// bundle frontend compilado\n"

# Dublê da interface de C1 para observar os argumentos enviados pelo comando.
BOOTSTRAP = """\
import argparse
import json
import os
from pathlib import Path
import sys

parser = argparse.ArgumentParser()
parser.add_argument("--home", type=Path)
parser.add_argument("--seed", type=Path)
args = parser.parse_args()
print(json.dumps({
    "home": str(args.home),
    "seed": str(args.seed),
    "version": json.loads((args.seed / "release.json").read_text())["version"],
    "runtime": os.environ["UV_PYTHON_INSTALL_DIR"],
    "interpreter": os.environ["UV_PYTHON"],
    "uid": os.getuid(),
    "python": sys.version_info[:2],
}))
"""

FAKE_UV = """\
#!/bin/sh
set -eu
case "$*" in
    '--no-config python find --no-project --managed-python --no-python-downloads 3.12')
        test -z "${UV_PYTHON_PREFERENCE:-}${UV_NO_MANAGED_PYTHON:-}"
        test -f "$UV_PYTHON_INSTALL_DIR/installed" && printf '%s\\n' "$PIA_TEST_PYTHON"
        ;;
    '--no-config python install --no-bin 3.12')
        test -z "${UV_PYTHON_INSTALL_MIRROR:-}${UV_PYTHON_DOWNLOADS_JSON_URL:-}${UV_INSECURE_HOST:-}"
        mkdir -p "$UV_PYTHON_INSTALL_DIR"
        touch "$UV_PYTHON_INSTALL_DIR/installed"
        echo python-installed >> "$PIA_TEST_UV_LOG"
        ;;
    *) exit 99 ;;
esac
"""


def run(*args, env=None, check=True):
    return subprocess.run(
        [str(arg) for arg in args], env=env, text=True, capture_output=True, check=check
    )


def write_payload(path, version=VERSION, *, link=False):
    files = {
        "release.json": json.dumps({"version": version}).encode(),
        "README.md": b"README",
        "pyproject.toml": b"[project]\n",
        "uv.lock": b"version = 1\n",
        "packaging/bootstrap.py": BOOTSTRAP.encode(),
        "src/launcher.py": b"# launch\n",
        "src/updater.py": b"# update\n",
        "src/pia/assets/workspace.js": BUNDLE,
        "src/pia/assets/workspace.css": b"body {}\n",
        "Plugins/sample.txt": b"plugin\n",
        "config/sample.txt": b"config\n",
    }
    with tarfile.open(path, "w:gz") as archive:
        for name, contents in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(contents)
            archive.addfile(member, io.BytesIO(contents))
        if link:
            member = tarfile.TarInfo("escape")
            member.type = tarfile.SYMTYPE
            member.linkname = "../outside"
            archive.addfile(member)


@unittest.skipUnless(sys.platform.startswith("linux"), "usa ferramentas do Ubuntu")
class DebianPackagingTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="pia deb ")
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def test_rejects_foreign_version_and_link_in_payload(self):
        archive = self.directory / "payload.tar.gz"
        target = self.directory / "seed"
        for index, (version, link, expected) in enumerate(
            [
                ("9.8.6", False, "difere do argumento"),
                (VERSION, True, "Entrada inválida"),
            ]
        ):
            with self.subTest(version=version, link=link):
                write_payload(archive, version, link=link)
                destination = target / str(index)
                destination.mkdir(parents=True)
                result = run(
                    sys.executable,
                    DEB_FILES / "extract-payload.py",
                    archive,
                    destination,
                    VERSION,
                    check=False,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(expected, result.stderr)

    @unittest.skipUnless(shutil.which("dpkg-deb"), "dpkg-deb necessário")
    def test_build_rejects_an_unverified_uv_archive(self):
        invalid = self.directory / "uv.tar.gz"
        invalid.write_bytes(b"arquivo adulterado")
        work = self.make_build_tree()
        result = run(
            "bash",
            work / "packaging/deb/build-deb.sh",
            VERSION,
            env={**os.environ, "PIA_DEB_UV_ARCHIVE": str(invalid)},
            check=False,
        )
        self.assertIn("SHA-256 do arquivo do uv inválido", result.stderr)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((work / "dist" / f"pia_{VERSION}_amd64.deb").exists())

    def test_launcher_uses_isolated_homes_and_reuses_existing_managed_python(self):
        if os.geteuid() == 0:
            self.skipTest("o lançador recusa execução como root")
        prefix = self.directory / "installed/usr"
        base = prefix / "share/pia"
        launcher = prefix / "bin/pia"
        launcher.parent.mkdir(parents=True)
        shutil.copyfile(DEB_FILES / "pia", launcher)
        launcher.chmod(0o755)
        (base / "seed").mkdir(parents=True)
        (base / "seed/release.json").write_text(json.dumps({"version": VERSION}))
        (base / "bootstrap.py").write_text(BOOTSTRAP)
        (base / "tools").mkdir()
        (base / "tools/uv").write_text(FAKE_UV)
        (base / "tools/uv").chmod(0o755)
        installs = self.directory / "uv-installs.log"
        owner_a = self.directory / "user one"
        owner_b = self.directory / "user two"
        xdg = owner_a / "xdg path"
        root_a = xdg / "pia"
        root_b = owner_b / ".local/share/pia"
        env = {
            **os.environ,
            "PIA_TEST_PYTHON": sys.executable,
            "PIA_TEST_UV_LOG": str(installs),
            "UV_PYTHON_INSTALL_MIRROR": "https://example.invalid",
            "UV_PYTHON_DOWNLOADS_JSON_URL": "https://example.invalid",
            "UV_INSECURE_HOST": "example.invalid",
            "UV_PYTHON_PREFERENCE": "only-system",
            "UV_NO_MANAGED_PYTHON": "true",
        }
        owned_state = root_a / "state.json"
        for home, data_home, expected in [
            (owner_a, xdg, root_a),
            (owner_a, xdg, root_a),
            (owner_b, "relative", root_b),
        ]:
            result = run(
                launcher,
                env={**env, "HOME": str(home), "XDG_DATA_HOME": str(data_home)},
            )
            observed = json.loads(result.stdout)
            self.assertEqual(observed["home"], str(expected))
            self.assertEqual(observed["seed"], str(base / "seed"))
            self.assertEqual(observed["version"], VERSION)
            self.assertEqual(observed["runtime"], str(expected / "runtime/python"))
            self.assertEqual(observed["interpreter"], sys.executable)
            self.assertEqual(observed["uid"], os.geteuid())
            self.assertEqual((expected / "uv").readlink(), base / "tools/uv")
            self.assertEqual(
                (expected / "bootstrap.py").readlink(), base / "bootstrap.py"
            )
            if not owned_state.exists():
                owned_state.write_text('{"current_version":"10.0.0"}')
        self.assertEqual(installs.read_text().splitlines(), ["python-installed"] * 2)
        self.assertEqual(
            json.loads(owned_state.read_text())["current_version"], "10.0.0"
        )

    def make_build_tree(self):
        work = self.directory / "checkout"
        shutil.copytree(DEB_FILES, work / "packaging/deb")
        (work / "src/images").mkdir(parents=True)
        shutil.copyfile(REPO / "src/images/pia.png", work / "src/images/pia.png")
        (work / "dist").mkdir()
        write_payload(work / "dist" / f"pia-update-{VERSION}.tar.gz")
        return work

    @unittest.skipUnless(
        UV_ARCHIVE and shutil.which("dpkg-deb"),
        "use PIA_DEB_UV_ARCHIVE com o tar oficial",
    )
    def test_real_deb_metadata_and_payload(self):
        work = self.make_build_tree()
        run("bash", work / "packaging/deb/build-deb.sh", VERSION)
        deb = work / "dist" / f"pia_{VERSION}_amd64.deb"
        details = run("dpkg-deb", "-I", deb).stdout
        listing = run("dpkg-deb", "-c", deb).stdout
        for entry in (
            "Package: pia",
            f"Version: {VERSION}",
            "Architecture: amd64",
            "libasound2t64 | libasound2",
            "postinst",
            "prerm",
            "ffmpeg",
        ):
            self.assertIn(entry, details)
        for path in (
            "usr/bin/pia",
            "usr/share/applications/pia.desktop",
            "usr/share/pixmaps/pia.png",
            "usr/share/pia/bootstrap.py",
            "usr/share/pia/seed/release.json",
            "usr/share/pia/seed/src/pia/assets/workspace.js",
        ):
            self.assertIn(f"./{path}", listing)
        self.assertRegex(listing, r"-rwxr-xr-x root/root [^\n]+\./usr/bin/pia\n")
        self.assertRegex(
            listing, r"-rwxr-xr-x root/root [^\n]+\./usr/share/pia/tools/uv\n"
        )
        unpacked = self.directory / "unpacked"
        run("dpkg-deb", "-x", deb, unpacked)
        app = unpacked / "usr/share/pia"
        self.assertEqual(
            hashlib.sha256(
                (app / "seed/src/pia/assets/workspace.js").read_bytes()
            ).digest(),
            hashlib.sha256(BUNDLE).digest(),
        )
        self.assertIn(
            "Exec=/usr/bin/pia",
            (unpacked / "usr/share/applications/pia.desktop").read_text(),
        )
        self.assertIn("uv 0.13.10", run(app / "tools/uv", "--version").stdout)


if __name__ == "__main__":
    unittest.main()
