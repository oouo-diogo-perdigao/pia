"""Extract the release payload to a fresh package staging directory."""

import json
import sys
import tarfile
from pathlib import Path, PurePosixPath


def extract(archive: Path, destination: Path, version: str) -> None:
    def release_member(info: tarfile.TarInfo, dest: str) -> tarfile.TarInfo:
        path = PurePosixPath(info.name)
        if (
            path.is_absolute()
            or ".." in path.parts
            or not (info.isfile() or info.isdir())
        ):
            raise tarfile.FilterError(f"Entrada inválida no payload: {info.name!r}")
        member = tarfile.data_filter(info, dest)
        mode = 0o755 if member.isdir() or (member.mode or 0) & 0o111 else 0o644
        return member.replace(mode=mode)

    with tarfile.open(archive, "r:gz") as payload:
        payload.extractall(destination, filter=release_member)

    required_files = (
        "release.json",
        "README.md",
        "pyproject.toml",
        "uv.lock",
        "packaging/bootstrap.py",
        "src/launcher.py",
        "src/updater.py",
        "src/pia/assets/workspace.js",
        "src/pia/assets/workspace.css",
    )
    for relative in required_files:
        member = destination / relative
        if not member.is_file() or not member.stat().st_size:
            raise ValueError(f"Arquivo ausente ou vazio no payload: {relative}")
    for relative in ("Plugins", "config"):
        if not (destination / relative).is_dir():
            raise ValueError(f"Diretório ausente no payload: {relative}")
    release = json.loads((destination / "release.json").read_text(encoding="utf-8"))
    if not isinstance(release, dict) or release.get("version") != version:
        raise ValueError("A versão de release.json difere do argumento do pacote.")


if __name__ == "__main__":
    try:
        extract(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3])
    except (OSError, tarfile.TarError, ValueError) as error:
        raise SystemExit(f"Payload inválido: {error}") from error
