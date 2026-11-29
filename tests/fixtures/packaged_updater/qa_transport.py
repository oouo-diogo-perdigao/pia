"""Process-local fixture reader, not a proxy, DNS override or TLS exception."""

import hashlib
import json
import os
from pathlib import Path
import sys
from datetime import datetime, timezone
import urllib.request

CAPABILITY = "PIA_QA_FIXTURE_SESSION"


def digest(path):
    with Path(path).open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def session(path, script):
    path = Path(path).resolve(strict=True)
    data = json.loads(path.read_text(encoding="utf-8"))
    root = path.parent
    bundle = Path(data["bundle"]).resolve(strict=True)
    home = Path(data["home"]).resolve(strict=True)
    if (
        data.get("kind") != "pia-local-updater-fixture"
        or path.name != "session.json"
        or not root.is_relative_to(bundle / "runs")
        or not home.is_relative_to(bundle / "runs")
        or Path(script).resolve() != home / "bootstrap.py"
        or digest(home / "bootstrap.py") != data["bootstrap_sha256"]
        or Path(data["audit"]).resolve() != root / "transport.jsonl"
    ):
        raise ValueError("Invalid QA worker capability")
    if json.loads((home / ".qa-home.json").read_text())["bundle"] != str(bundle):
        raise ValueError("Unregistered QA home")
    for entry in data["routes"].values():
        local = (bundle / entry["path"]).resolve(strict=True)
        if not local.is_relative_to(bundle) or digest(local) != entry["sha256"]:
            raise ValueError("Changed QA fixture")
    return data


class LocalResponse:
    def __init__(self, path, url):
        self.stream = Path(path).open("rb")
        self.url = url

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.stream.close()

    def read(self, amount=-1):
        return self.stream.read(amount)


class LocalOpener:
    def __init__(self, data):
        self.data = data

    def open(self, request, timeout=None):
        url = request.full_url
        entry = self.data["routes"].get(url)
        if entry is None:
            raise RuntimeError("QA denies unmapped URL; no network fallback")
        path = Path(self.data["bundle"]) / entry["path"]
        # Check bytes again at use, not just when the child starts.
        if digest(path) != entry["sha256"]:
            raise RuntimeError("QA fixture changed before use")
        with Path(self.data["audit"]).open("a", encoding="utf-8") as output:
            output.write(
                json.dumps(
                    {
                        "time": datetime.now(timezone.utc).isoformat(),
                        "pid": os.getpid(),
                        "url": url,
                        "fixture": entry["path"],
                        "transport": "local-file-only",
                        "sha256": entry["sha256"],
                    }
                )
                + "\n"
            )
        return LocalResponse(path, url)


def install_for_worker():
    raw = os.environ.get(CAPABILITY)
    # Application GUI/failure probes and unrelated Python invocations do not get
    # patched. Only this registered, unchanged bootstrap's --check subprocess.
    if not raw or "--check" not in sys.argv or Path(sys.argv[0]).name != "bootstrap.py":
        return False
    try:
        data = session(raw, sys.argv[0])
    except Exception:
        # A sitecustomize exception would normally be ignored by Python. Exit
        # instead: an invalid capability must NEVER reach the real network.
        raise SystemExit(74) from None
    urllib.request.build_opener = lambda *handlers: LocalOpener(data)
    return True
