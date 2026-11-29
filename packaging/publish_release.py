"""Publish only a complete, verified set. An existing public release is read-only."""

import json
import os
import subprocess
from pathlib import Path

from release import STABLE, asset_names, release_files, sha256, version_for


def gh(*args):
    return subprocess.check_output(["gh", *args], text=True)


def require_tag(repo, tag, commit):
    path = f"repos/{repo}/git"
    obj = json.loads(gh("api", f"{path}/ref/tags/{tag}"))["object"]
    while obj["type"] == "tag":
        obj = json.loads(gh("api", f"{path}/tags/{obj['sha']}"))["object"]
    if obj["type"] != "commit" or obj["sha"] != commit:
        raise ValueError("O commit da tag mudou desde a compilação.")


def releases(repo):
    pages = json.loads(
        gh("api", "--paginate", "--slurp", f"repos/{repo}/releases?per_page=100")
    )
    return [release for page in pages for release in page]


def missing_assets(remote_assets, expected):
    present = set()
    for asset in remote_assets:
        name = asset["name"]
        metadata = expected.get(name)
        if (
            metadata != (asset.get("size"), asset.get("digest"))
            or asset["state"] != "uploaded"
        ):
            raise ValueError(f"Asset remoto incompatível: {name}")
        present.add(name)
    return sorted(expected.keys() - present)


def publish(repo, tag, commit, directory):
    version = version_for(tag)
    # Fail before creating a remote draft when a build artifact is missing.
    for name in asset_names(version).values():
        path = directory / name
        if not path.is_file() or not 0 < path.stat().st_size < 2**31:
            raise ValueError(f"Pacote inválido: {name}")
    require_tag(repo, tag, commit)
    existing = releases(repo)
    release = next((item for item in existing if item["tag_name"] == tag), None)
    if release is None:
        gh(
            "release",
            "create",
            tag,
            "--repo",
            repo,
            "--verify-tag",
            "--draft",
            "--target",
            commit,
            "--title",
            f"PIA {version}",
            "--generate-notes",
        )
        release = next(item for item in releases(repo) if item["tag_name"] == tag)
    if release.get("prerelease") or (
        release["draft"] and release["target_commitish"] != commit
    ):
        raise ValueError(
            "A release existente não corresponde ao build estável deste commit."
        )
    # The server's timestamp for this release is stable across retries.
    paths = release_files(directory, tag, repo, release["created_at"])
    expected = {
        path.name: (path.stat().st_size, "sha256:" + sha256(path)) for path in paths
    }
    missing = missing_assets(release["assets"], expected)
    if not release["draft"]:
        if missing:
            raise ValueError("Release publicada incompleta. Nenhum asset foi alterado.")
        return
    if missing:
        gh(
            "release",
            "upload",
            tag,
            "--repo",
            repo,
            *(str(directory / name) for name in missing),
        )
    verified = json.loads(gh("api", f"repos/{repo}/releases/{release['id']}"))
    if missing_assets(verified["assets"], expected):
        raise ValueError("Upload incompleto. A release permanece em rascunho.")
    require_tag(repo, tag, commit)
    current = tuple(map(int, version.split(".")))
    latest = not any(
        not item["draft"]
        and not item["prerelease"]
        and (match := STABLE.fullmatch(item["tag_name"]))
        and tuple(map(int, match.groups())) > current
        for item in releases(repo)
    )
    gh(
        "release",
        "edit",
        tag,
        "--repo",
        repo,
        "--draft=false",
        f"--latest={str(latest).lower()}",
    )


if __name__ == "__main__":
    publish(
        os.environ["GITHUB_REPOSITORY"],
        os.environ["GITHUB_REF_NAME"],
        os.environ["BUILD_COMMIT"],
        Path("dist"),
    )
