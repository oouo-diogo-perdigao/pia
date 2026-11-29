"""Build the shared desktop payload and describe the final release assets."""

import argparse
import gzip
import hashlib
import io
import json
import os
import re
import subprocess
import tarfile
import tempfile
from contextlib import ExitStack
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STABLE = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
BUNDLE = "src/pia/assets/workspace.js"
CONTENTS = (
    "src",
    "Plugins",
    "config",
    "packaging/bootstrap.py",
    "packaging/entrypoint.py",
    "README.md",
    "pyproject.toml",
    "uv.lock",
    ".python-version",
)
REQUIRED = {
    BUNDLE,
    "src/pia/assets/workspace.css",
    "src/launcher.py",
    "src/updater.py",
    "packaging/bootstrap.py",
    "README.md",
    "pyproject.toml",
    "uv.lock",
}


def version_for(tag):
    if not STABLE.fullmatch(tag):
        raise ValueError("A tag precisa ter o formato estável vX.Y.Z.")
    return tag[1:]


def asset_names(version):
    return {
        "windows": f"PIA-Setup-{version}.exe",
        "deb": f"pia_{version}_amd64.deb",
        "update": f"pia-update-{version}.tar.gz",
    }


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def build_payload(root, directory, tag):
    version = version_for(tag)
    # Read only tracked paths. For the bundle use the bytes Vite just built.
    listing = subprocess.check_output(
        ["git", "ls-files", "--stage", "-z", "--", *CONTENTS], cwd=root
    )
    modes = {}
    for entry in listing.split(b"\0"):
        if not entry:
            continue
        metadata, name = entry.split(b"\t", 1)
        mode, _, stage = metadata.split()
        if stage != b"0" or mode not in (b"100644", b"100755"):
            raise ValueError("A distribuição requer arquivos regulares no índice Git.")
        modes[os.fsdecode(name)] = int(mode[-3:], 8)
    missing = REQUIRED.difference(modes)
    if missing:
        raise ValueError(
            "Arquivos obrigatórios ausentes: " + ", ".join(sorted(missing))
        )
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / asset_names(version)["update"]
    with tempfile.TemporaryDirectory(dir=directory) as temp:
        archive = Path(temp) / "payload"
        with ExitStack() as stack:
            raw = stack.enter_context(archive.open("wb"))
            gz = stack.enter_context(
                gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=0)
            )
            tar = stack.enter_context(tarfile.open(fileobj=gz, mode="w|"))
            for name in sorted(modes):
                path = root / name
                if not path.is_file() or path.resolve() != path:
                    raise ValueError(f"Arquivo de distribuição inválido: {name}")
                info = tarfile.TarInfo(name)
                info.size = path.stat().st_size
                if name in REQUIRED and not info.size:
                    raise ValueError(f"Arquivo obrigatório vazio: {name}")
                info.mode = modes[name]
                with path.open("rb") as source:
                    tar.addfile(info, source)
            marker = (json.dumps({"version": version}) + "\n").encode()
            info = tarfile.TarInfo("release.json")
            info.size = len(marker)
            tar.addfile(info, io.BytesIO(marker))
        archive.replace(target)
    return target


def release_files(directory, tag, repo, published_at):
    version = version_for(tag)
    assets = {}
    checksums = []
    for kind, name in asset_names(version).items():
        path = directory / name
        if not path.is_file() or not 0 < path.stat().st_size < 2**31:
            raise ValueError(f"Pacote ausente, vazio ou grande demais: {name}")
        digest = sha256(path)
        url = f"https://github.com/{repo}/releases/download/{tag}/{name}"
        assets[kind] = {"name": name, "url": url, "sha256": digest}
        checksums.append(f"{digest}  {name}\n")
    manifest = {
        "version": version,
        "tag": tag,
        "published_at": published_at,
        "assets": assets,
    }
    (directory / "latest.json").write_bytes(
        (json.dumps(manifest, indent=2) + "\n").encode()
    )
    (directory / "SHA256SUMS").write_bytes("".join(checksums).encode())
    return [
        directory / name
        for name in [*asset_names(version).values(), "latest.json", "SHA256SUMS"]
    ]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["version", "payload"])
    parser.add_argument("tag")
    parser.add_argument("--dist", type=Path, default=ROOT / "dist")
    args = parser.parse_args()
    if args.command == "version":
        print(version_for(args.tag))
    else:
        print(build_payload(ROOT, args.dist, args.tag))
