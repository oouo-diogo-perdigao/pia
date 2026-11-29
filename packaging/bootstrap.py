"""Stable, standard-library-only installer/update supervisor (outside releases).

Installers supply uv and Python 3.12 before calling --home HOME --seed PAYLOAD.
No application import is needed to prepare, launch or recover a broken slot.
"""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
import uuid

REPOSITORY = "oouo-diogo-perdigao/pia"
MANIFEST_URL = f"https://github.com/{REPOSITORY}/releases/latest/download/latest.json"
INTERVAL = 6 * 60 * 60
MAX_DOWNLOAD = 2 * 1024**3
MAX_EXPANDED = 4 * 1024**3
MAX_FILES = 100000
REQUIRED = (
    "release.json",
    "README.md",
    "pyproject.toml",
    "uv.lock",
    "src/launcher.py",
    "src/updater.py",
    "src/pia/assets/workspace.js",
    "src/pia/assets/workspace.css",
)
RESERVED = {
    "cache",
    "logs",
    "data",
    ".venv",
    ".git",
    ".pia-prepared.json",
    ".pia-activated.json",
}


class UpdateError(RuntimeError):
    """Only fixed, non-sensitive stage/error codes leave this boundary."""


class ProcessScope:
    """Stop a failed candidate's hotkey children before starting the fallback."""

    def __init__(self, process):
        self.process, self.job = process, None
        self.native = isinstance(process, subprocess.Popen)
        if self.native and os.name == "nt":
            import ctypes
            from ctypes import wintypes

            self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            self.kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
            self.kernel.CreateJobObjectW.restype = wintypes.HANDLE
            self.kernel.AssignProcessToJobObject.argtypes = [
                wintypes.HANDLE,
                wintypes.HANDLE,
            ]
            self.kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
            self.kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            self.job = self.kernel.CreateJobObjectW(None, None)
            if not self.job or not self.kernel.AssignProcessToJobObject(
                self.job, int(process._handle)
            ):
                process.terminate()
                process.wait(timeout=10)
                self.close()
                raise UpdateError("process-isolation-failed")

    def terminate(self):
        if self.job:
            self.kernel.TerminateJobObject(self.job, 1)
        elif self.native and os.name != "nt":
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        elif self.process.poll() is None:
            self.process.terminate()

    def close(self):
        if self.job:
            self.kernel.CloseHandle(self.job)
            self.job = None


def version(value):
    if not isinstance(value, str) or not re.fullmatch(
        r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", value
    ):
        raise UpdateError("invalid-version")
    return tuple(map(int, value.split(".")))


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    with temporary.open("x", encoding="utf-8") as output:
        json.dump(value, output, sort_keys=True)
        output.flush()
        os.fsync(output.fileno())
    os.replace(temporary, path)
    if os.name != "nt":
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


class Lock:
    """Kernel lock: process death releases it; no stale PID-file deletion."""

    def __init__(self, path):
        self.path, self.handle = Path(path), None

    def acquire(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.path.open("a+b")
        if self.path.stat().st_size == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False
        self.handle = handle
        return True

    def close(self):
        if self.handle:
            self.handle.close()
            self.handle = None


@contextmanager
def locked(path, timeout=30):
    lock = Lock(path)
    deadline = time.monotonic() + timeout
    while not lock.acquire():
        if time.monotonic() >= deadline:
            raise UpdateError("busy")
        time.sleep(0.05)
    try:
        yield
    finally:
        lock.close()


def file_hash(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def checked_relative(name):
    if (
        not isinstance(name, str)
        or "\\" in name
        or ":" in name
        or any(ord(c) < 32 for c in name)
    ):
        raise UpdateError("unsafe-path")
    path = PurePosixPath(name)
    if (
        path.is_absolute()
        or not path.parts
        or any(p in (".", "..") or p.endswith((".", " ")) for p in path.parts)
    ):
        raise UpdateError("unsafe-path")
    if path.parts[0].lower() in RESERVED:
        raise UpdateError("reserved-path")
    for part in path.parts:
        if re.fullmatch(r"(?i)(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?", part):
            raise UpdateError("unsafe-path")
    return Path(*path.parts)


def extract_payload(archive, destination):
    destination = Path(destination)
    total, names = 0, set()
    with tarfile.open(archive, "r:gz") as package:
        for index, member in enumerate(package):
            if index >= MAX_FILES or not (member.isdir() or member.isfile()):
                raise UpdateError("unsafe-archive")
            relative = checked_relative(member.name)
            normalized = relative.as_posix().casefold()
            if normalized in names:
                raise UpdateError("duplicate-path")
            names.add(normalized)
            total += member.size
            if total > MAX_EXPANDED or member.size < 0:
                raise UpdateError("expanded-limit")
            target = destination / relative
            if not target.resolve().is_relative_to(destination.resolve()):
                raise UpdateError("unsafe-path")
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with package.extractfile(member) as source, target.open("xb") as output:
                    shutil.copyfileobj(source, output, length=1024 * 1024)
                target.chmod(0o755 if member.mode & 0o111 else 0o644)


def payload_version(root):
    root = Path(root)
    for name in REQUIRED:
        path = root / name
        if not path.is_file() or path.is_symlink() or not path.stat().st_size:
            raise UpdateError("incomplete-payload")
    try:
        value = json.loads((root / "release.json").read_text(encoding="utf-8"))[
            "version"
        ]
    except (ValueError, KeyError, TypeError):
        raise UpdateError("invalid-release") from None
    version(value)
    return value


def descriptor(root):
    return hashlib.sha256(
        "".join(
            file_hash(Path(root) / name) for name in ("pyproject.toml", "uv.lock")
        ).encode()
    ).hexdigest()


def trusted_url(url):
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.hostname
        not in {
            "github.com",
            "api.github.com",
            "release-assets.githubusercontent.com",
            "objects.githubusercontent.com",
        }
        or parsed.username
        or parsed.password
        or parsed.port not in (None, 443)
    ):
        raise UpdateError("untrusted-origin")
    return url


class SafeRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return super().redirect_request(
            req, fp, code, msg, headers, trusted_url(newurl)
        )


class Network:
    def download(self, url, target, limit):
        request = Request(
            trusted_url(url),
            headers={"User-Agent": "PIA-Updater", "Accept": "application/octet-stream"},
        )
        total = 0
        with (
            build_opener(SafeRedirect()).open(request, timeout=30) as response,
            Path(target).open("xb") as output,
        ):
            trusted_url(response.url)
            while chunk := response.read(1024 * 1024):
                total += len(chunk)
                if total > limit:
                    raise UpdateError("download-limit")
                output.write(chunk)
            output.flush()
            os.fsync(output.fileno())


def checked_manifest(data):
    try:
        value = data["version"]
        version(value)
        asset = data["assets"]["update"]
        name = f"pia-update-{value}.tar.gz"
        expected = f"https://github.com/{REPOSITORY}/releases/download/v{value}/{name}"
        date = datetime.fromisoformat(data["published_at"].replace("Z", "+00:00"))
        if (
            data["tag"] != "v" + value
            or asset["name"] != name
            or asset["url"] != expected
            or not re.fullmatch(r"[a-fA-F0-9]{64}", asset["sha256"])
            or date.utcoffset() is None
            or date.utcoffset().total_seconds() != 0
        ):
            raise UpdateError("invalid-manifest")
        return value, {**asset, "sha256": asset["sha256"].lower()}
    except (ValueError, TypeError, KeyError, AttributeError):
        raise UpdateError("invalid-manifest") from None


def profile_lock_path():
    home = Path.home()
    documents = home / "Documents"
    if os.name == "nt":
        import winreg

        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
            ) as key:
                documents = Path(
                    os.path.expandvars(winreg.QueryValueEx(key, "Personal")[0])
                )
        except OSError:
            pass
    else:
        config = (
            Path(os.environ.get("XDG_CONFIG_HOME", home / ".config")) / "user-dirs.dirs"
        )
        if config.is_file():
            match = re.search(
                r'^XDG_DOCUMENTS_DIR="([^"]+)"',
                config.read_text(encoding="utf-8"),
                re.M,
            )
            if match:
                candidate = Path(match[1].replace("$HOME", str(home)))
                if candidate.is_absolute():
                    documents = candidate
    return documents / "pia/pia.lock"


class Installation:
    def __init__(
        self,
        home,
        *,
        network=None,
        run=None,
        spawn=None,
        clock=None,
        sleep=None,
        profile_lock=None,
    ):
        self.home = Path(home).resolve()
        self.network = network or Network()
        self.run, self.spawn = run or subprocess.run, spawn or subprocess.Popen
        self.clock, self.sleep = clock or time.time, sleep or time.sleep
        self.profile_lock = Path(profile_lock) if profile_lock else profile_lock_path()
        self.home.mkdir(parents=True, exist_ok=True, mode=0o700)
        for name in ("releases", "environments", "staging", "cache", "logs"):
            path = self.home / name
            if path.is_symlink() or (
                path.exists() and path.resolve().parent != self.home
            ):
                raise UpdateError("unsafe-home")
            path.mkdir(exist_ok=True)

    def slot(self, value):
        version(value)
        path = self.home / "releases" / value
        if path.is_symlink() or path.resolve().parent != self.home / "releases":
            raise UpdateError("unsafe-slot")
        return path

    def log(self, stage, reason):
        with (self.home / "logs/updater.log").open("a", encoding="utf-8") as output:
            output.write(
                json.dumps({"time": self.clock(), "stage": stage, "reason": reason})
                + "\n"
            )

    def load(self):
        path = self.home / "state.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            for key in ("current_version", "previous_version", "pending_version"):
                if data.get(key) is not None:
                    version(data[key])
            if not isinstance(data.get("releases", {}), dict) or not isinstance(
                data.get("failed_versions", []), list
            ):
                raise ValueError
            return data
        except FileNotFoundError:
            pass
        except (ValueError, TypeError, AttributeError, UpdateError):
            # Preserve the damaged file as evidence, recover only confirmed slots.
            os.replace(
                path,
                self.home / "logs" / ("state-invalid-" + uuid.uuid4().hex + ".json"),
            )
            self.log("state", "invalid-state-recovered")
        ready = []
        releases = {}
        for path in (self.home / "releases").iterdir():
            try:
                if (
                    self.prepared(path.name)
                    and (path / ".pia-activated.json").is_file()
                ):
                    ready.append(path.name)
                    releases[path.name] = json.loads(
                        (path / ".pia-prepared.json").read_text()
                    )
            except (OSError, ValueError, UpdateError):
                continue
        ready.sort(key=version, reverse=True)
        return {
            "current_version": ready[0] if ready else None,
            "previous_version": ready[1] if len(ready) > 1 else None,
            "pending_version": None,
            "last_check": None,
            "last_error": None,
            "releases": releases,
            "failed_versions": [],
        }

    @contextmanager
    def state(self):
        with locked(self.home / "state.lock"):
            data = self.load()
            yield data
            atomic_json(self.home / "state.json", data)

    def prepared(self, value, digest=None):
        path = self.slot(value)
        try:
            metadata = json.loads((path / ".pia-prepared.json").read_text())
            return (
                payload_version(path) == value
                and metadata["version"] == value
                and metadata["descriptor"] == descriptor(path)
                and metadata["path"] == "releases/" + value
                and (digest is None or metadata["sha256"] == digest)
                and self.python(path).is_file()
            )
        except (OSError, ValueError, KeyError, UpdateError):
            return False

    @staticmethod
    def python(path):
        return Path(path) / (
            ".venv/Scripts/python.exe" if os.name == "nt" else ".venv/bin/python"
        )

    def share_storage(self, path):
        for name in ("cache", "logs"):
            self.link_directory(path / name, self.home / name)

    @staticmethod
    def link_directory(link, target):
        if link.exists() or link.is_symlink():
            if link.resolve() != target.resolve():
                raise UpdateError("unshared-storage")
            return
        if os.name == "nt":
            # CPython's native junction API needs no symlink privilege/UAC.
            import _winapi

            _winapi.CreateJunction(str(target), str(link))
        else:
            link.symlink_to(target, target_is_directory=True)

    @staticmethod
    def environment_python(environment):
        return environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")

    def reusable_environment(self, environment):
        if not self.environment_python(environment).is_file():
            return False
        # Legacy C1 slots were also synced --no-editable. Refuse development
        # envs whose .pth/egg-link files import code from a removable release.
        for packages in [
            environment / "Lib/site-packages",
            *environment.glob("lib/python*/site-packages"),
        ]:
            if list(packages.glob("*.egg-link")):
                return False
            for path in packages.glob("*.pth"):
                if path.is_symlink() or path.stat().st_size > 65536:
                    return False
                text = (
                    path.read_text(encoding="utf-8", errors="replace")
                    .replace("\\", "/")
                    .casefold()
                )
                if (
                    "__editable__" in text
                    or str(self.home / "releases").replace("\\", "/").casefold() in text
                ):
                    return False
        return True

    def ready_environment(self, fingerprint):
        environment = self.home / "environments" / fingerprint
        marker = environment / ".pia-environment.json"
        try:
            info = json.loads(marker.read_text())
            if info == {
                "descriptor": fingerprint,
                "non_editable": True,
            } and self.reusable_environment(environment):
                return environment
        except (OSError, ValueError):
            pass
        for slot in (self.home / "releases").iterdir():
            try:
                if self.prepared(slot.name) and descriptor(slot) == fingerprint:
                    candidate = (slot / ".venv").resolve()
                    if candidate.is_relative_to(
                        self.home
                    ) and self.reusable_environment(candidate):
                        # Do not relocate a legacy venv: entrypoint shebangs may
                        # refer to this exact path. prune pins its owning slot.
                        return candidate
            except (OSError, ValueError, UpdateError):
                continue
        return None

    def ensure_environment(self, path):
        fingerprint = descriptor(path)
        environment = self.ready_environment(fingerprint)
        if environment is not None:
            self.link_directory(path / ".venv", environment)
            return
        environment = self.home / "environments" / fingerprint
        if environment.exists():
            os.replace(
                environment,
                self.home / "staging" / ("environment-orphan-" + uuid.uuid4().hex),
            )
        self.sync(path, environment)
        atomic_json(
            environment / ".pia-environment.json",
            {"descriptor": fingerprint, "non_editable": True},
        )
        self.link_directory(path / ".venv", environment)

    def sync(self, path, environment):
        uv = self.home / ("uv.exe" if os.name == "nt" else "uv")
        if not uv.is_file():
            uv = self.home / "tools" / uv.name
        if not uv.is_file():
            raise UpdateError("uv-not-provisioned")
        env = {
            **os.environ,
            "UV_PROJECT_ENVIRONMENT": str(environment),
            "UV_CACHE_DIR": os.environ.get("UV_CACHE_DIR", str(self.home / "cache/uv")),
            "UV_PYTHON_INSTALL_DIR": os.environ.get(
                "UV_PYTHON_INSTALL_DIR", str(self.home / "runtime/python")
            ),
        }
        # uv's output can include private index URLs; log only our fixed codes.
        result = self.run(
            [
                str(uv),
                "sync",
                "--frozen",
                "--no-dev",
                "--extra",
                "podcast",
                "--no-editable",
                "--python",
                "3.12",
                "--managed-python",
            ],
            cwd=path,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            timeout=1800,
            check=False,
        )
        if result.returncode != 0 or not self.reusable_environment(environment):
            raise UpdateError("dependency-sync-failed")

    def finish_payload(self, staging, value, digest):
        if payload_version(staging) != value:
            raise UpdateError("payload-version-mismatch")
        target = self.slot(value)
        with self.state() as data:
            protected = {
                data.get(k)
                for k in ("current_version", "previous_version", "pending_version")
            }
            if target.exists():
                if self.prepared(value, digest):
                    return target
                if value in protected:
                    raise UpdateError("protected-slot")
                os.replace(
                    target, self.home / "staging" / ("orphan-" + uuid.uuid4().hex)
                )
            os.replace(staging, target)
        self.share_storage(target)
        self.ensure_environment(target)
        metadata = {
            "version": value,
            "path": "releases/" + value,
            "sha256": digest,
            "descriptor": descriptor(target),
        }
        atomic_json(target / ".pia-prepared.json", metadata)
        return target

    def pending(self, value):
        with self.state() as data:
            if value in data.get("failed_versions", []):
                return False
            current = data.get("current_version")
            pending = data.get("pending_version")
            if (current and version(value) <= version(current)) or (
                pending and version(value) <= version(pending)
            ):
                return False
            data.setdefault("releases", {})[value] = json.loads(
                (self.slot(value) / ".pia-prepared.json").read_text()
            )
            data.update(pending_version=value, last_error=None)
        return True

    def seed(self, source):
        source = Path(source).resolve()
        value = payload_version(source)
        with locked(self.home / "worker.lock", timeout=0):
            with self.state() as data:
                known = [
                    v
                    for v in (data.get("current_version"), data.get("pending_version"))
                    if v
                ]
                if (
                    known and version(value) <= max(map(version, known))
                ) or value in data.get("failed_versions", []):
                    return False
            if not self.prepared(value):
                staging = Path(
                    tempfile.mkdtemp(prefix="seed-", dir=self.home / "staging")
                )
                total = 0
                for index, file in enumerate(source.rglob("*")):
                    relative = file.relative_to(source)
                    # Preloaded installer slots can have a venv/cache from an earlier first-open attempt.
                    if relative.parts[0].lower() in RESERVED:
                        continue
                    checked_relative(relative.as_posix())
                    if file.is_symlink() or (
                        hasattr(file, "is_junction") and file.is_junction()
                    ):
                        raise UpdateError("unsafe-seed")
                    if index > MAX_FILES:
                        raise UpdateError("expanded-limit")
                    target = staging / relative
                    if file.is_dir():
                        target.mkdir(parents=True, exist_ok=True)
                    elif file.is_file():
                        total += file.stat().st_size
                        if total > MAX_EXPANDED:
                            raise UpdateError("expanded-limit")
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(file, target)
                    else:
                        raise UpdateError("unsafe-seed")
                seed_digest = hashlib.sha256()
                for file in sorted(p for p in staging.rglob("*") if p.is_file()):
                    seed_digest.update(file.relative_to(staging).as_posix().encode())
                    seed_digest.update(file_hash(file).encode())
                self.finish_payload(staging, value, seed_digest.hexdigest())
            return self.pending(value)

    def check(self, *, force=False):
        if os.environ.get("PIA_NO_AUTO_UPDATE") == "1":
            return False
        staging = None
        try:
            with locked(self.home / "worker.lock", timeout=0):
                with self.state() as data:
                    if not data.get("current_version"):
                        return False
                    last = data.get("last_check")
                    if (
                        not force
                        and last is not None
                        and self.clock() - last < INTERVAL
                    ):
                        return False
                    data["last_check"] = self.clock()
                staging = Path(
                    tempfile.mkdtemp(prefix="update-", dir=self.home / "staging")
                )
                manifest_file = staging / "latest.json"
                self.network.download(MANIFEST_URL, manifest_file, 1024 * 1024)
                value, asset = checked_manifest(
                    json.loads(manifest_file.read_text(encoding="utf-8"))
                )
                with self.state() as data:
                    known = [
                        v
                        for v in (
                            data.get("current_version"),
                            data.get("pending_version"),
                        )
                        if v
                    ]
                    if version(value) <= max(map(version, known)) or value in data.get(
                        "failed_versions", []
                    ):
                        return False
                archive = staging / "payload.tar.gz"
                self.network.download(asset["url"], archive, MAX_DOWNLOAD)
                if file_hash(archive) != asset["sha256"]:
                    raise UpdateError("sha256-mismatch")
                payload = staging / "payload"
                payload.mkdir()
                extract_payload(archive, payload)
                self.finish_payload(payload, value, asset["sha256"])
                return self.pending(value)
        except Exception as error:
            reason = (
                str(error) if isinstance(error, UpdateError) else "preparation-failed"
            )
            if reason == "busy":
                return False
            self.log("prepare", reason)
            with self.state() as data:
                data["last_error"] = reason
            return False
        finally:
            if (
                staging is not None
                and staging.exists()
                and staging.resolve().parent == self.home / "staging"
            ):
                try:
                    shutil.rmtree(staging)
                except OSError:
                    self.log("cleanup", "staging-preserved")

    def _failed(self, data, candidate):
        failed = data.setdefault("failed_versions", [])
        if candidate not in failed:
            failed.append(candidate)
        if data.get("pending_version") == candidate:
            data["pending_version"] = None
        data.update(activation=None, last_error="startup-failed")

    def launch_process(self, value, timeout, previous=None):
        path = self.slot(value)
        if not self.prepared(value):
            raise UpdateError("unprepared-slot")
        nonce = uuid.uuid4().hex
        ready_file = self.home / "logs" / ("ready-" + nonce + ".json")
        with self.state() as data:
            data["activation"] = {
                "version": value,
                "previous_version": previous,
                "nonce": nonce,
                "promotion": data.get("current_version") != value,
            }
        env = {
            **os.environ,
            "PIA_INSTALL_HOME": str(self.home),
            "PIA_READY_FILE": str(ready_file),
            "PIA_READY_NONCE": nonce,
        }
        with (self.home / "logs/launcher.log").open("ab") as output:
            process = self.spawn(
                [str(self.python(path)), "-u", "-m", "src.launcher", "--foreground"],
                cwd=path,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                creationflags=(
                    subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
                )
                if os.name == "nt"
                else 0,
                start_new_session=os.name != "nt",
            )
        scope = ProcessScope(process)
        try:
            deadline = self.clock() + timeout
            while self.clock() < deadline:
                if process.poll() is not None:
                    break
                try:
                    ready_signal = json.loads(ready_file.read_text())
                    if ready_signal == {
                        "nonce": nonce,
                        "version": value,
                        "pid": process.pid,
                    }:
                        return process
                except (OSError, ValueError):
                    pass
                self.sleep(0.1)
            scope.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
            raise UpdateError("startup-failed")
        finally:
            scope.close()

    def launch(self, seed=None, timeout=180):
        # This covers preparation and handshake: a second click cannot promote.
        with locked(self.home / "launch.lock", timeout=0):
            profile = Lock(self.profile_lock)
            if not profile.acquire():
                return "already-running"
            profile.close()
            with self.state() as data:
                interrupted = data.get("activation")
                if interrupted:
                    if interrupted.get("promotion", True):
                        data["current_version"] = interrupted.get("previous_version")
                        self._failed(data, interrupted["version"])
                    else:
                        # An interrupted ordinary reopening never invalidates the
                        # only confirmed current release.
                        data["activation"] = None
            if seed is not None:
                self.seed(seed)
            with self.state() as data:
                candidate = data.get("pending_version") or data.get("current_version")
                previous = (
                    data.get("current_version")
                    if data.get("pending_version")
                    else data.get("previous_version")
                )
            if not candidate:
                raise UpdateError("no-ready-release")
            try:
                process = self.launch_process(candidate, timeout, previous)
            except Exception:
                with self.state() as data:
                    self._failed(data, candidate)
                    data["current_version"] = previous
                self.log("launch", "rolled-back")
                if not previous or previous == candidate:
                    raise UpdateError("no-fallback-release") from None
                # A broken fallback is never retried recursively.
                try:
                    process = self.launch_process(previous, timeout)
                except Exception:
                    with self.state() as data:
                        data["activation"] = None
                        data["last_error"] = "fallback-failed"
                    raise UpdateError("fallback-failed") from None
                candidate, previous = previous, None
            atomic_json(
                self.slot(candidate) / ".pia-activated.json", {"version": candidate}
            )
            with self.state() as data:
                data.update(
                    current_version=candidate,
                    previous_version=previous,
                    activation=None,
                )
                if data.get("pending_version") == candidate:
                    data["pending_version"] = None
            self.prune()
            return process

    def prune(self):
        """Only obsolete, marked slots; shared directories are never traversed."""
        try:
            with locked(self.home / "worker.lock", timeout=0):
                self._prune_slots()
        except UpdateError:
            # A worker may have prepared a slot just before registering pending.
            # It owns that slot until it releases worker.lock.
            return

    def _prune_slots(self):
        with self.state() as data:
            keep = {
                data.get(key)
                for key in ("current_version", "previous_version", "pending_version")
            }
            if data.get("activation"):
                return
            # Compatibility with ready slots from the first C1 format: retain
            # the environment owner while current/previous/pending uses it.
            for value in list(keep - {None}):
                environment = (self.slot(value) / ".venv").resolve()
                if environment.is_relative_to(self.home / "releases"):
                    keep.add(environment.relative_to(self.home / "releases").parts[0])
            for path in (self.home / "releases").iterdir():
                try:
                    if path.name in keep or self.slot(path.name) != path:
                        continue
                    metadata = json.loads((path / ".pia-prepared.json").read_text())
                    if metadata.get("version") != path.name or metadata.get(
                        "descriptor"
                    ) != descriptor(path):
                        continue
                    for name in ("cache", "logs", ".venv"):
                        link = path / name
                        if link.is_symlink():
                            link.unlink()
                        elif hasattr(link, "is_junction") and link.is_junction():
                            link.rmdir()
                        elif name != ".venv":
                            raise UpdateError("unshared-storage")
                    shutil.rmtree(path)
                except (OSError, ValueError, UpdateError):
                    # Never turn a cleanup problem into a failed activation.
                    self.log("cleanup", "slot-preserved")


def main(argv=None):
    parser = argparse.ArgumentParser(description="PIA managed installation")
    parser.add_argument("--home", type=Path, required=True)
    parser.add_argument("--seed", type=Path)
    parser.add_argument("--check", action="store_true")
    options = parser.parse_args(argv)
    installation = Installation(options.home)
    try:
        if options.check:
            installation.check()
        else:
            installation.launch(options.seed)
    except UpdateError as error:
        if str(error) != "busy":
            installation.log("bootstrap", str(error))
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
