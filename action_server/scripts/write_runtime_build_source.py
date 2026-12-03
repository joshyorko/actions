"""Bind each distribution producer's bytes to its actual Git checkout and run."""

import hashlib
import json
import os
import platform
import re
import subprocess
import sys
import tomllib
from importlib import metadata
from pathlib import Path

package = Path(__file__).resolve().parents[1]
source = Path(sys.argv[1])
files = sorted(path for path in source.iterdir() if path.suffix in {".whl", ".gz"})
if not files or any(not path.is_file() or path.is_symlink() for path in files):
    raise ValueError("expected regular built distributions")
event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))


def version(command):
    try:
        result = subprocess.run(command, check=False, capture_output=True, text=True)
    except OSError:
        return None
    if result.returncode:
        return None
    match = re.search(r"([0-9]+\.[0-9]+\.[0-9]+)", result.stdout + result.stderr)
    return match.group(1) if match else None


try:
    wheel_builder_version = metadata.version("cibuildwheel")
except metadata.PackageNotFoundError:
    if any(path.suffix == ".whl" for path in files):
        raise
    wheel_builder_version = None

result = {
    "source_sha": subprocess.check_output(
        ["git", "rev-parse", "HEAD"], text=True
    ).strip(),
    "tree": subprocess.check_output(
        ["git", "rev-parse", "HEAD^{tree}"], text=True
    ).strip(),
    "qualification_sha": event.get("pull_request", {})
    .get("head", {})
    .get("sha", os.environ["GITHUB_SHA"]),
    "run_id": os.environ["GITHUB_RUN_ID"],
    "run_attempt": os.environ["GITHUB_RUN_ATTEMPT"],
    "toolchain": {
        "python": platform.python_version(),
        "poetry": version(["poetry", "--version"]),
        "cibuildwheel": wheel_builder_version,
        "node": version(["node", "--version"]),
        "rcc": None,
    },
    "version": tomllib.loads((package / "pyproject.toml").read_text(encoding="utf-8"))[
        "tool"
    ]["poetry"]["version"],
    "files": {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in files
    },
}
(package / "runtime-build-source.json").write_text(
    json.dumps(result, indent=2) + "\n", encoding="utf-8"
)
