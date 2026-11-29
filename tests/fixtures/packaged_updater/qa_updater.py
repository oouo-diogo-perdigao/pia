"""Build and exercise local-only QA updates derived from the packaged 0.1.988.

Production sources are read, copied and hashed, never rewritten in the checkout.
The only worker substitution is the scoped local-file urllib adapter beside us.
"""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import gzip
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import threading
import time
import uuid
import venv

BASE = "0.1.988"
FEATURE = "58792763b6d7126e719269bac33ce94b1618b618"
BOOTSTRAP_SHA256 = "f6f5be11deb06bd204cf4c5b4c65675b61bd56666c32fe765953f58d4afa407a"
UPDATER_SHA256 = "1842ca0c33dfbc77b07da2d09ae84fd13db1416f2e126ed115aee93df29c685c"
REPO = "oouo-diogo-perdigao/pia"
MANIFEST = f"https://github.com/{REPO}/releases/latest/download/latest.json"
CASES = {"valid": "0.1.989", "bad-hash": "0.1.990", "fail-before-ready": "0.1.991"}
FAILURE = b'raise RuntimeError("PIA_QA_CONTROLLED_FAILURE_BEFORE_READINESS")\n'


def case_versions(base):
    if not isinstance(base, str) or not re.fullmatch(
        r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", base
    ):
        raise ValueError("Expected stable X.Y.Z source version")
    if base == BASE:
        return CASES.copy()  # Keep the already-generated 0.1.988 kit unchanged.
    major, minor, patch = map(int, base.split("."))
    newer = f"{major}.{minor}.{patch + 1}"
    return {
        "valid": newer,
        "bad-hash": newer,
        "fail-before-ready": f"{major}.{minor}.{patch + 2}",
    }


def sha(path):
    with Path(path).open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def write_json(path, data):
    Path(path).write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def entries(path):
    result = {}
    with tarfile.open(path, "r:gz") as package:
        for item in package:
            if (
                not item.isfile()
                or item.name in result
                or item.name.startswith(("/", "\\"))
                or ".." in Path(item.name).parts
            ):
                raise ValueError(
                    "Source payload must contain unique relative regular files"
                )
            result[item.name] = (package.extractfile(item).read(), item.mode)
    return result


def pack(path, contents):
    with Path(path).open("xb") as output:
        with gzip.GzipFile(
            fileobj=output, mode="wb", filename="", mtime=0
        ) as compressed:
            with tarfile.open(fileobj=compressed, mode="w|") as package:
                for name, (raw, mode) in sorted(contents.items()):
                    info = tarfile.TarInfo(name)
                    info.size, info.mode = len(raw), mode
                    package.addfile(info, io.BytesIO(raw))


def build(source_dist, destination, source_feature=None):
    source_dist, destination = Path(source_dist).resolve(), Path(destination).resolve()
    if destination.exists():
        raise ValueError(
            "Choose a new output directory; existing material is preserved"
        )
    source_manifest = json.loads((source_dist / "latest.json").read_text())
    base = source_manifest["version"]
    versions = case_versions(base)
    if source_manifest["tag"] != "v" + base or set(source_manifest["assets"]) != {
        "windows",
        "deb",
        "update",
    }:
        raise ValueError("Expected matching tag and all three source assets")
    source_feature = source_feature or (FEATURE if base == BASE else None)
    if not source_feature or not re.fullmatch(r"[0-9a-f]{40}", source_feature):
        raise ValueError(
            "A new source version requires --source-feature with its full SHA"
        )
    checksums = dict(
        line.split(None, 1)[::-1]
        for line in (source_dist / "SHA256SUMS").read_text().splitlines()
    )
    source_hashes = {}
    for asset in source_manifest["assets"].values():
        name = asset["name"]
        if Path(name).name != name:
            raise ValueError("Invalid source asset")
        actual = sha(source_dist / name)
        if actual != asset["sha256"] or checksums.get(name) != actual:
            raise ValueError("Source package/manifest/checksum mismatch")
        source_hashes[name] = actual
    original_tar = source_dist / source_manifest["assets"]["update"]["name"]
    original = entries(original_tar)
    if json.loads(original["release.json"][0])["version"] != base:
        raise ValueError("Source release.json mismatch")
    if (
        hashlib.sha256(original["packaging/bootstrap.py"][0]).hexdigest()
        != BOOTSTRAP_SHA256
        or hashlib.sha256(original["src/updater.py"][0]).hexdigest() != UPDATER_SHA256
    ):
        raise ValueError("Source updater/bootstrap differ from the specified feature")
    destination.mkdir(parents=True)
    (destination / "runs").mkdir()
    shutil.copy2(original_tar, destination / original_tar.name)
    (destination / "bootstrap-production.py").write_bytes(
        original["packaging/bootstrap.py"][0]
    )
    for name in ("qa_updater.py", "qa_transport.py", "sitecustomize.py", "README.md"):
        shutil.copy2(Path(__file__).with_name(name), destination / name)
    inventory = {
        "kind": "local-qa-not-a-release",
        "source_feature": source_feature,
        "source_version": base,
        "source_assets": source_hashes,
        "bootstrap_sha256": sha(destination / "bootstrap-production.py"),
        "updater_sha256": hashlib.sha256(original["src/updater.py"][0]).hexdigest(),
        "bundle_sha256": hashlib.sha256(
            original["src/pia/assets/workspace.js"][0]
        ).hexdigest(),
        "cases": {},
    }
    published = datetime.now(timezone.utc).isoformat()
    for case, value in versions.items():
        directory = destination / case
        directory.mkdir()
        candidate = dict(original)
        candidate["release.json"] = (
            (json.dumps({"version": value}) + "\n").encode(),
            0o644,
        )
        candidate["qa-fixture.json"] = (
            (
                json.dumps(
                    {
                        "kind": "local-qa-not-a-release",
                        "case": case,
                        "source_version": base,
                        "source_tar_sha256": sha(original_tar),
                    }
                )
                + "\n"
            ).encode(),
            0o644,
        )
        if case == "fail-before-ready":
            candidate["src/launcher.py"] = (
                FAILURE + original["src/launcher.py"][0],
                original["src/launcher.py"][1],
            )
        name = f"pia-update-{value}.tar.gz"
        archive = directory / name
        pack(archive, candidate)
        actual = sha(archive)
        declared = (
            ("1" if actual[0] == "0" else "0") + actual[1:]
            if case == "bad-hash"
            else actual
        )
        url = f"https://github.com/{REPO}/releases/download/v{value}/{name}"
        write_json(
            directory / "latest.json",
            {
                "version": value,
                "tag": "v" + value,
                "published_at": published,
                "assets": {"update": {"name": name, "url": url, "sha256": declared}},
                "qa_fixture": True,
            },
        )
        inventory["cases"][case] = {
            "version": value,
            "archive": case + "/" + name,
            "manifest": case + "/latest.json",
            "actual_sha256": actual,
            "declared_sha256": declared,
            "manifest_sha256": sha(directory / "latest.json"),
            "changed_members": sorted(
                name
                for name in candidate
                if name not in original or candidate[name] != original[name]
            ),
        }
    write_json(destination / "inventory.json", inventory)
    (destination / "SHA256SUMS-QA").write_text(
        "".join(
            f"{item['actual_sha256']}  {item['archive']}\n"
            for item in inventory["cases"].values()
        ),
        encoding="utf-8",
    )
    verify(destination)
    return inventory


def verify(bundle):
    bundle = Path(bundle).resolve()
    inventory = json.loads((bundle / "inventory.json").read_text())
    base = inventory["source_version"]
    expected_versions = case_versions(base)
    original = entries(bundle / f"pia-update-{base}.tar.gz")
    if (
        sha(bundle / f"pia-update-{base}.tar.gz")
        != inventory["source_assets"][f"pia-update-{base}.tar.gz"]
    ):
        raise ValueError("Changed source tar")
    if (
        sha(bundle / "bootstrap-production.py") != BOOTSTRAP_SHA256
        or inventory["bootstrap_sha256"] != BOOTSTRAP_SHA256
    ):
        raise ValueError("Changed production bootstrap")
    boot = load(bundle / "bootstrap-production.py", "qa_verify_bootstrap")
    for case, item in inventory["cases"].items():
        archive = bundle / item["archive"]
        manifest_file = bundle / item["manifest"]
        if (
            sha(archive) != item["actual_sha256"]
            or sha(manifest_file) != item["manifest_sha256"]
        ):
            raise ValueError("Changed candidate/manifest")
        manifest = json.loads(manifest_file.read_text())
        value, asset = boot.checked_manifest(manifest)
        if (
            value != expected_versions[case]
            or item["version"] != value
            or asset["sha256"] != item["declared_sha256"]
        ):
            raise ValueError("Manifest does not describe the QA case")
        candidate = entries(archive)
        allowed = {"release.json", "qa-fixture.json"} | (
            {"src/launcher.py"} if case == "fail-before-ready" else set()
        )
        changed = {
            name
            for name in candidate
            if name not in original or candidate[name] != original[name]
        }
        if changed != allowed or set(original) - set(candidate):
            raise ValueError("Unexpected package code change")
        if (
            case == "fail-before-ready"
            and candidate["src/launcher.py"][0]
            != FAILURE + original["src/launcher.py"][0]
        ):
            raise ValueError("Unexpected failure injection")
        if (sha(archive) != asset["sha256"]) != (case == "bad-hash"):
            raise ValueError("Incorrect hash outcome")
        # Origin validation remains real and refuses an untrusted URL.
        invalid = json.loads(json.dumps(manifest))
        invalid["assets"]["update"]["url"] = "https://example.invalid/payload"
        try:
            boot.checked_manifest(invalid)
        except boot.UpdateError:
            pass
        else:
            raise AssertionError("Production origin validation was bypassed")
    return inventory


def register_home(bundle, home, runtime_kind):
    bundle, home = Path(bundle).resolve(), Path(home).resolve()
    if not home.is_relative_to(bundle / "runs"):
        raise ValueError("QA homes must stay below this bundle's runs directory")
    inventory = verify(bundle)
    if sha(home / "bootstrap.py") != inventory["bootstrap_sha256"]:
        raise ValueError("Home bootstrap differs from the packaged source")
    write_json(
        home / ".qa-home.json", {"bundle": str(bundle), "runtime_kind": runtime_kind}
    )


def new_run(bundle, prefix):
    runs = Path(bundle).resolve() / "runs"
    runs.mkdir(exist_ok=True)
    directory = runs / (prefix + "-" + uuid.uuid4().hex[:10])
    directory.mkdir()
    return directory


def new_session(bundle, home, case):
    bundle, home = Path(bundle).resolve(), Path(home).resolve()
    inventory = verify(bundle)
    marker = json.loads((home / ".qa-home.json").read_text())
    if marker["bundle"] != str(bundle) or not home.is_relative_to(bundle / "runs"):
        raise ValueError("Unregistered QA home")
    item = inventory["cases"][case]
    manifest = json.loads((bundle / item["manifest"]).read_text())
    directory = new_run(bundle, "s")
    data = {
        "kind": "pia-local-updater-fixture",
        "bundle": str(bundle),
        "home": str(home),
        "case": case,
        "bootstrap_sha256": inventory["bootstrap_sha256"],
        "audit": str(directory / "transport.jsonl"),
        "routes": {
            MANIFEST: {"path": item["manifest"], "sha256": item["manifest_sha256"]},
            manifest["assets"]["update"]["url"]: {
                "path": item["archive"],
                "sha256": item["actual_sha256"],
            },
        },
    }
    write_json(directory / "session.json", data)
    return directory / "session.json"


@contextmanager
def fixture_environment(bundle, capability):
    values = {
        "PIA_QA_FIXTURE_SESSION": str(capability),
        "PYTHONPATH": str(bundle),
        "PIA_NO_AUTO_UPDATE": "0",
        "PYTHONNOUSERSITE": "1",
    }
    previous = {key: os.environ.get(key) for key in values}
    os.environ.update(values)
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def worker(bundle, home, case, scheduler=False):
    bundle, home = Path(bundle).resolve(), Path(home).resolve()
    capability = new_session(bundle, home, case)
    candidate_version = verify(bundle)["cases"][case]["version"]
    started = time.monotonic()
    with fixture_environment(bundle, capability):
        if scheduler:
            state = json.loads((home / "state.json").read_text())
            updater_path = (
                home / "releases" / state["current_version"] / "src/updater.py"
            )
            if sha(updater_path) != verify(bundle)["updater_sha256"]:
                raise ValueError("Packaged scheduler changed")
            updater = load(updater_path, "qa_real_packaged_updater")
            stop = threading.Event()
            thread = updater.start_worker(home, stop=stop)
            try:
                deadline = time.monotonic() + 75
                while time.monotonic() < deadline:
                    time.sleep(0.1)
                    audit = capability.with_name("transport.jsonl")
                    current = json.loads((home / "state.json").read_text())
                    if audit.exists() and (
                        current.get("pending_version") == candidate_version
                        or current.get("last_error")
                    ):
                        break
                else:
                    raise RuntimeError(
                        "Real scheduled worker did not finish in 75 seconds"
                    )
            finally:
                stop.set()
                thread.join(timeout=5)
                if thread.is_alive():
                    raise RuntimeError("Scheduled worker has not stopped")
        else:
            result = subprocess.run(
                [
                    sys.executable,
                    str(home / "bootstrap.py"),
                    "--home",
                    str(home),
                    "--check",
                ],
                cwd=home,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=75,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            if result.returncode:
                raise RuntimeError(
                    "Scoped worker failed: "
                    + result.stderr.decode(errors="replace")[-1000:]
                )
    audit_file = capability.with_name("transport.jsonl")
    audit = [json.loads(line) for line in audit_file.read_text().splitlines()]
    if [entry["url"] for entry in audit] != list(
        json.loads(capability.read_text())["routes"]
    ):
        raise AssertionError(
            "Worker did not use exactly the local manifest and candidate"
        )
    return {
        "scheduler": scheduler,
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "audit": str(audit_file.relative_to(bundle)),
        "worker_pids": sorted({entry["pid"] for entry in audit}),
        "state": json.loads((home / "state.json").read_text()),
    }


def minimal_home(bundle, case):
    if sys.version_info[:2] != (3, 12):
        raise ValueError("Use Python 3.12 for this fixture runtime")
    bundle = Path(bundle).resolve()
    base = verify(bundle)["source_version"]
    root = new_run(bundle, case[:1])
    home, seed = root / "h", root / "s"
    seed.mkdir()
    boot = load(bundle / "bootstrap-production.py", "qa_minimal_bootstrap")
    boot.extract_payload(bundle / f"pia-update-{base}.tar.gz", seed)
    home.mkdir()
    shutil.copyfile(bundle / "bootstrap-production.py", home / "bootstrap.py")
    installation = boot.Installation(home, profile_lock=root / "profile/pia.lock")
    fingerprint = boot.descriptor(seed)
    environment = home / "environments" / fingerprint
    venv.EnvBuilder(with_pip=False, symlinks=False).create(environment)
    # Deliberate fixture precondition. NOT proof of a production dependency sync:
    # the interpreter is real, but project wheels are intentionally not installed.
    boot.atomic_json(
        environment / ".pia-environment.json",
        {"descriptor": fingerprint, "non_editable": True},
    )
    installation.seed(seed)
    with installation.state() as state:
        state.update(current_version=base, previous_version=None, pending_version=None)
    boot.atomic_json(
        installation.slot(base) / ".pia-activated.json",
        {"version": base, "qa_synthetic_activation": True},
    )
    register_home(bundle, home, "minimal-stdlib-fixture-no-project-dependencies")
    (home / "cache/sentinel.txt").write_text("synthetic cache")
    (home / "logs/sentinel.txt").write_text("synthetic log")
    (root / "profile").mkdir(exist_ok=True)
    (root / "profile/sentinel.txt").write_text(
        "synthetic profile; no OS vault accessed"
    )
    return installation, root


def selfcheck(bundle):
    bundle = Path(bundle).resolve()
    inventory = verify(bundle)
    base = inventory["source_version"]
    results = {
        "kind": "real-worker-with-minimal-fixture-runtime",
        "source_feature": inventory["source_feature"],
        "production_bootstrap_sha256": inventory["bootstrap_sha256"],
        "cases": {},
        "limits": [
            "Base activation is synthetic; no project dependencies installed",
            "No GUI, OS login, keyring, installer or successful readiness/promotion exercised",
            "Only fail-before-ready candidate is executed as a real application subprocess",
            "No real HTTP, DNS, TLS or host traffic interception",
        ],
    }
    for case, item in inventory["cases"].items():
        candidate_version = item["version"]
        installation, root = minimal_home(bundle, case)
        result = worker(bundle, installation.home, case, scheduler=case == "valid")
        state = result["state"]
        assert state["current_version"] == base
        if case == "bad-hash":
            assert (
                state["pending_version"] is None
                and state["last_error"] == "sha256-mismatch"
            )
            assert not installation.slot(candidate_version).exists()
        else:
            assert state["pending_version"] == candidate_version
            assert (
                state["releases"][candidate_version]["sha256"]
                == inventory["cases"][case]["actual_sha256"]
            )
        if case == "valid":
            assert result["elapsed_seconds"] >= 29
        if case == "fail-before-ready":
            path = installation.slot(candidate_version) / "src/launcher.py"
            assert path.read_bytes().startswith(FAILURE)
            expected_error = installation.launch_process.__globals__["UpdateError"]
            try:
                installation.launch_process(
                    candidate_version, timeout=15, previous=base
                )
            except expected_error as error:
                assert str(error) == "startup-failed", str(error)
            else:
                raise AssertionError(
                    "Controlled failure unexpectedly signalled readiness"
                )
            assert not list((installation.home / "logs").glob("ready-*.json"))
            assert (
                "PIA_QA_CONTROLLED_FAILURE_BEFORE_READINESS"
                in (installation.home / "logs/launcher.log").read_text()
            )
            result["failure_process"] = (
                "real process exited before readiness; full fallback not launched"
            )
            result["state_after_failure_probe"] = installation.load()
        for name, value in (("cache", "synthetic cache"), ("logs", "synthetic log")):
            assert (installation.home / name / "sentinel.txt").read_text() == value
        assert (
            (root / "profile/sentinel.txt").read_text().startswith("synthetic profile")
        )
        result["home"] = str(installation.home.relative_to(bundle))
        result["sentinels_preserved"] = True
        results["cases"][case] = result
    evidence = bundle / (
        "evidence-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + ".json"
    )
    write_json(evidence, results)
    return evidence


def guest_home(bundle, home):
    bundle, home = Path(bundle).resolve(), Path(home).resolve()
    base = verify(bundle)["source_version"]
    if not home.is_relative_to(bundle / "runs"):
        raise ValueError("Disposable guest home must be inside bundle/runs")
    marker = home / ".qa-home.json"
    if (
        marker.exists()
        and json.loads(marker.read_text())["runtime_kind"]
        != "disposable-guest-installed"
    ):
        raise ValueError("A minimal fixture is not an installed GUI environment")
    boot = load(bundle / "bootstrap-production.py", "qa_guest_bootstrap")
    installed = boot.Installation(home, profile_lock=home / "qa-profile-check.lock")
    state = installed.load()
    if state["current_version"] != base or not installed.prepared(base):
        raise ValueError("A real installed and activated source version is required")
    activated = json.loads((installed.slot(base) / ".pia-activated.json").read_text())
    if activated.get("qa_synthetic_activation") or activated.get("version") != base:
        raise ValueError("Synthetic activation cannot be used for a desktop test")
    register_home(bundle, home, "disposable-guest-installed")


def desktop(bundle, home, case):
    bundle, home = Path(bundle).resolve(), Path(home).resolve()
    guest_home(bundle, home)
    capability = new_session(bundle, home, case)
    with (
        fixture_environment(bundle, capability),
        capability.with_name("supervisor.log").open("ab") as output,
    ):
        process = subprocess.Popen(
            [sys.executable, str(home / "bootstrap.py"), "--home", str(home)],
            cwd=home,
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            start_new_session=os.name != "nt",
        )
    return {
        "supervisor_pid": process.pid,
        "session": str(capability),
        "warning": "Disposable guest only; this command starts the real desktop",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=["build", "verify", "selfcheck", "worker", "register", "desktop"],
    )
    parser.add_argument("--source-dist", type=Path)
    parser.add_argument("--source-feature")
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--home", type=Path)
    parser.add_argument("--case", choices=CASES, default="valid")
    parser.add_argument("--scheduler", action="store_true")
    parser.add_argument("--disposable-guest", action="store_true")
    args = parser.parse_args()
    if args.command == "build":
        build(args.source_dist, args.bundle, args.source_feature)
        print(args.bundle)
    elif args.command == "verify":
        print(json.dumps(verify(args.bundle), indent=2))
    elif args.command == "selfcheck":
        print(selfcheck(args.bundle))
    elif args.command in ("register", "desktop"):
        if not args.disposable_guest:
            parser.error(
                "Real desktop commands require --disposable-guest and an isolated installed QA home"
            )
        if args.command == "register":
            guest_home(args.bundle, args.home)
            print(args.home)
        else:
            print(json.dumps(desktop(args.bundle, args.home, args.case), indent=2))
    else:
        print(
            json.dumps(
                worker(args.bundle, args.home, args.case, args.scheduler), indent=2
            )
        )


if __name__ == "__main__":
    main()
