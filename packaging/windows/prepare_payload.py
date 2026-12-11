"""Valida e extrai a semente compartilhada do instalador Windows."""

import argparse
import json
from pathlib import Path, PurePosixPath
import tarfile


REQUIRED = (
    "release.json",
    "packaging/bootstrap.py",
    "src/launcher.py",
    "src/pia/assets/workspace.js",
    "src/pia/assets/workspace.css",
    "pyproject.toml",
    "uv.lock",
    "README.md",
)


def prepare_payload(archive: Path, target: Path, version: str) -> None:
    with tarfile.open(archive, "r:gz") as payload:
        members = payload.getmembers()
        names = set()
        for member in members:
            path = PurePosixPath(member.name)
            name = str(path).casefold()
            if (
                (not member.isfile() and not member.isdir())
                or path.is_absolute()
                or ".." in path.parts
                or "\\" in member.name
                or ":" in member.name
                or name in names
            ):
                raise ValueError(f"Caminho inválido no pacote: {member.name!r}")
            names.add(name)
        for name in REQUIRED:
            member = payload.getmember(name)
            if not member.isfile() or not member.size:
                raise ValueError(f"Arquivo ausente ou vazio no pacote: {name}")
        with payload.extractfile("release.json") as marker:
            if json.load(marker).get("version") != version:
                raise ValueError("A versão do pacote difere da versão do instalador.")
        payload.extractall(target, members=members, filter="data")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("target", type=Path)
    parser.add_argument("version")
    args = parser.parse_args()
    prepare_payload(args.archive, args.target, args.version)
