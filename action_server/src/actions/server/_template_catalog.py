"""Explicit, digest-pinned Actions template catalog refresh and selection."""

from __future__ import annotations

import hashlib
import importlib.metadata
import io
import json
import logging
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import stat
import tempfile
import time
from typing import Any
from urllib.parse import urljoin, urlsplit
import uuid
import zipfile
import zlib

from packaging.version import InvalidVersion, Version

from ._settings import get_default_settings_dir

log = logging.getLogger(__name__)

REPOSITORY = "joshyorko/actions-templates"
MAX_CATALOG_BYTES = 256 * 1024
MAX_ARCHIVE_BYTES = 32 * 1024 * 1024
MAX_CATALOG_ARCHIVE_BYTES = 128 * 1024 * 1024
MAX_TEMPLATES = 32
MAX_MEMBER_BYTES = 16 * 1024 * 1024
MAX_EXPANDED_BYTES = 64 * 1024 * 1024
MAX_ARCHIVE_MEMBERS = 2048
MAX_COMPRESSION_RATIO = 1000
_HEX_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_COMMIT = re.compile(r"[0-9a-f]{40}\Z")


class CatalogError(ValueError):
    """The catalog or one of its archives failed validation."""


def catalog_root() -> Path:
    return Path(get_default_settings_dir() / "action-templates")


def _catalog_url(url: str) -> tuple[str, str]:
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.hostname != "github.com"
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port not in (None, 443)
        or parsed.query
        or parsed.fragment
    ):
        raise CatalogError(
            "Catalog URL must be an immutable Actions Templates GitHub Release asset"
        )
    parts = parsed.path.split("/")
    if (
        len(parts) != 7
        or parts[:5] != ["", "joshyorko", "actions-templates", "releases", "download"]
        or not parts[5]
        or parts[6:] != ["catalog.json"]
        or parts[5].lower() == "latest"
    ):
        raise CatalogError(
            "Catalog URL must name a versioned Actions Templates release"
        )
    return url, parts[5]


def _read_url(url: str, limit: int) -> bytes:
    import requests

    allowed_hosts = {
        "github.com",
        "release-assets.githubusercontent.com",
        "objects.githubusercontent.com",
    }
    current = url
    for redirect in range(4):
        response = None
        for attempt in range(2):
            try:
                response = requests.get(
                    current,
                    headers={"Accept": "application/octet-stream"},
                    stream=True,
                    timeout=(5, 15),
                    allow_redirects=False,
                )
                break
            except requests.RequestException:
                if attempt:
                    raise
                time.sleep(0.2)
        assert response is not None
        try:
            if response.is_redirect:
                target = urlsplit(
                    urljoin(current, response.headers.get("Location", ""))
                )
                if (
                    redirect == 3
                    or target.scheme != "https"
                    or target.hostname not in allowed_hosts
                    or target.username is not None
                    or target.password is not None
                    or target.port not in (None, 443)
                    or target.fragment
                ):
                    raise CatalogError("Release redirect destination is not trusted")
                current = target.geturl()
                continue
            response.raise_for_status()
            result = bytearray()
            for chunk in response.iter_content(chunk_size=64 * 1024):
                if not chunk:
                    continue
                if len(result) + len(chunk) > limit:
                    raise CatalogError(
                        "Release asset exceeds the configured size limit"
                    )
                result.extend(chunk)
            return bytes(result)
        finally:
            response.close()
    raise CatalogError("Too many release redirects")


def _versions(catalog: dict[str, Any], release_tag: str) -> list[dict[str, Any]]:
    if (
        catalog.get("schema_version") != 1
        or catalog.get("repository") != REPOSITORY
        or catalog.get("release_tag") != release_tag
        or not isinstance(catalog.get("revision"), int)
        or isinstance(catalog.get("revision"), bool)
        or catalog["revision"] < 1
        or not isinstance(catalog.get("source_commit"), str)
        or not _COMMIT.fullmatch(catalog["source_commit"])
        or not isinstance(catalog.get("templates"), dict)
        or not catalog["templates"]
        or len(catalog["templates"]) > MAX_TEMPLATES
    ):
        raise CatalogError("Unsupported or incomplete template catalog")

    entries: list[dict[str, Any]] = []
    total_archive_bytes = 0
    for template_id, item in catalog["templates"].items():
        if not isinstance(template_id, str) or not re.fullmatch(
            r"[a-z0-9][a-z0-9-]{0,63}", template_id
        ):
            raise CatalogError("Invalid template ID")
        if not isinstance(item, dict):
            raise CatalogError(f"Invalid catalog entry for {template_id}")
        required = {
            "version",
            "runtime",
            "rcc",
            "core",
            "archive_url",
            "size",
            "sha256",
            "files",
        }
        if set(item) != required:
            raise CatalogError(
                f"Catalog entry for {template_id} has an unsupported shape"
            )
        try:
            version = str(Version(item["version"]))
            Version(item["runtime"])
            Version(item["rcc"])
            Version(item["core"])
        except (InvalidVersion, TypeError) as error:
            raise CatalogError(f"Invalid version tuple for {template_id}") from error
        archive_url = item["archive_url"]
        archive = urlsplit(archive_url) if isinstance(archive_url, str) else None
        prefix = f"/joshyorko/actions-templates/releases/download/{release_tag}/"
        if (
            archive is None
            or archive.scheme != "https"
            or archive.hostname != "github.com"
            or archive.username is not None
            or archive.password is not None
            or archive.query
            or archive.fragment
            or not archive.path.startswith(prefix)
            or archive.path.count("/") != prefix.count("/")
        ):
            raise CatalogError(
                f"Archive for {template_id} is not an immutable asset in {release_tag}"
            )
        filename = archive.path.rsplit("/", 1)[-1]
        if filename != f"{template_id}-{version}.zip":
            raise CatalogError(
                f"Archive filename does not match {template_id} {version}"
            )
        if (
            not isinstance(item["size"], int)
            or isinstance(item["size"], bool)
            or not 1 <= item["size"] <= MAX_ARCHIVE_BYTES
            or not isinstance(item["sha256"], str)
            or not _HEX_DIGEST.fullmatch(item["sha256"])
            or not isinstance(item["files"], list)
            or not item["files"]
        ):
            raise CatalogError(f"Invalid archive metadata for {template_id}")
        total_archive_bytes += item["size"]
        if total_archive_bytes > MAX_CATALOG_ARCHIVE_BYTES:
            raise CatalogError(
                "Template catalog exceeds the aggregate archive size limit"
            )
        files = item["files"]
        if any(
            not isinstance(name, str) or not _safe_member_name(name) for name in files
        ):
            raise CatalogError(f"Invalid file inventory for {template_id}")
        if len(files) != len(set(files)) or len(
            {name.casefold() for name in files}
        ) != len(files):
            raise CatalogError(
                f"Duplicate or case-colliding file inventory for {template_id}"
            )
        entries.append({"id": template_id, **item, "version": version})
    return entries


def _safe_member_name(name: str) -> bool:
    path = PurePosixPath(name)
    windows_path = PureWindowsPath(name)
    return bool(
        name
        and "\\" not in name
        and "\x00" not in name
        and not path.is_absolute()
        and not windows_path.is_absolute()
        and not windows_path.drive
        and all(part not in {"", ".", ".."} for part in path.parts)
        and path.as_posix() == name
    )


def _validate_archive(data: bytes, expected_files: list[str]) -> None:
    if len(data) > MAX_ARCHIVE_BYTES:
        raise CatalogError("Template archive exceeds the configured size limit")
    try:
        _validate_zip(data, expected_files, depth=0, budget=[MAX_EXPANDED_BYTES])
    except (
        OSError,
        EOFError,
        zipfile.BadZipFile,
        RuntimeError,
        KeyError,
        zlib.error,
    ) as error:
        raise CatalogError("Template archive is corrupt or unsafe") from error


def _validate_zip(
    data: bytes, expected_files: list[str] | None, depth: int, budget: list[int]
) -> None:
    if depth > 2:
        raise CatalogError("Nested template archives exceed the depth limit")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        members = archive.infolist()
        names = [member.filename for member in members]
        if len(names) > MAX_ARCHIVE_MEMBERS:
            raise CatalogError("Template archive contains too many members")
        if len(names) != len(set(names)) or len(names) != len(
            {name.casefold() for name in names}
        ):
            raise CatalogError(
                "Template archive contains duplicate or case-colliding paths"
            )
        if expected_files is not None and set(names) != set(expected_files):
            raise CatalogError(
                "Template archive members do not match the catalog inventory"
            )
        for member in members:
            if not _safe_member_name(member.filename):
                raise CatalogError("Template archive contains an unsafe path")
            mode = member.external_attr >> 16
            kind = stat.S_IFMT(mode)
            if kind not in (0, stat.S_IFREG) or member.is_dir() or member.flag_bits & 1:
                raise CatalogError(
                    "Template archive contains a link, special file, or directory entry"
                )
            if (
                member.file_size > MAX_MEMBER_BYTES
                or member.file_size
                > max(1, member.compress_size) * MAX_COMPRESSION_RATIO
            ):
                raise CatalogError("Template archive member exceeds expansion limits")
            budget[0] -= member.file_size
            if budget[0] < 0:
                raise CatalogError("Template archives exceed the expanded-size limit")
            content = archive.read(member)
            if len(content) != member.file_size:
                raise CatalogError("Template archive member is truncated")
            if member.filename.lower().endswith(".zip"):
                _validate_zip(content, None, depth + 1, budget)


def _runtime_tuple() -> tuple[str, str, str]:
    from ._download_rcc import RCC_VERSION
    from . import __version__

    return (
        __version__,
        RCC_VERSION,
        importlib.metadata.version("actions-core"),
    )


def _require_compatible(entry: dict[str, Any]) -> None:
    if (entry["runtime"], entry["rcc"], entry["core"]) != _runtime_tuple():
        raise CatalogError(
            f"Template {entry['id']} {entry['version']} requires Runtime/RCC/Core "
            f"{entry['runtime']}/{entry['rcc']}/{entry['core']}; installed "
            f"{_runtime_tuple()[0]}/{_runtime_tuple()[1]}/{_runtime_tuple()[2]}"
        )


def _lock(root: Path):
    import contextlib

    @contextlib.contextmanager
    def locked():
        root.mkdir(parents=True, exist_ok=True)
        lock_path = root / ".catalog.lock"
        with lock_path.open("a+b") as lock_file:
            deadline = time.monotonic() + 30
            while True:
                try:
                    if os.name == "nt":
                        import msvcrt

                        lock_file.seek(0)
                        msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except (OSError, BlockingIOError):
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            "Timed out waiting for the template catalog lock"
                        )
                    time.sleep(0.05)
            try:
                yield
            finally:
                if os.name == "nt":
                    lock_file.seek(0)
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    return locked()


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
        file.write(data)
        temp = Path(file.name)
    os.replace(temp, path)


def refresh_catalog(url: str, expected_sha256: str) -> dict[str, Any]:
    if not isinstance(expected_sha256, str) or not _HEX_DIGEST.fullmatch(
        expected_sha256
    ):
        raise CatalogError("A trusted 64-character catalog SHA-256 is required")
    url, release_tag = _catalog_url(url)
    catalog_bytes = _read_url(url, MAX_CATALOG_BYTES)
    digest = hashlib.sha256(catalog_bytes).hexdigest()
    if digest != expected_sha256:
        raise CatalogError("Template catalog digest mismatch")
    try:
        catalog = json.loads(catalog_bytes)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise CatalogError("Template catalog is not valid UTF-8 JSON") from error
    if not isinstance(catalog, dict):
        raise CatalogError("Template catalog must be a JSON object")
    entries = _versions(catalog, release_tag)
    for entry in entries:
        _require_compatible(entry)

    root = catalog_root()
    if root.is_symlink():
        raise CatalogError("Template cache root is a symlink")
    generations = root / "generations"
    if generations.is_symlink():
        raise CatalogError("Template generation store is a symlink")
    generations.mkdir(parents=True, exist_ok=True)
    generation = generations / digest
    staging = generations / f".staging-{uuid.uuid4().hex}"
    staging.mkdir(mode=0o700)
    try:
        (staging / "catalog.json").write_bytes(catalog_bytes)
        archive_root = staging / "archives"
        for entry in entries:
            data = _read_url(entry["archive_url"], MAX_ARCHIVE_BYTES)
            if (
                len(data) != entry["size"]
                or hashlib.sha256(data).hexdigest() != entry["sha256"]
            ):
                raise CatalogError(
                    f"Template archive digest or size mismatch for {entry['id']}"
                )
            _validate_archive(data, entry["files"])
            path = archive_root / entry["id"] / f"{entry['version']}.zip"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        if not generation.exists():
            try:
                os.replace(staging, generation)
            except OSError:
                if not generation.exists():
                    raise
                _verify_generation(generation, digest)
        else:
            _verify_generation(generation, digest)
        with _lock(root):
            active = _read_active_catalog(root)
            if active and catalog["revision"] < active[0]["revision"]:
                raise CatalogError("Refusing to activate an older catalog revision")
            if (
                active
                and catalog["revision"] == active[0]["revision"]
                and digest != active[1]
            ):
                raise CatalogError(
                    "Catalog revision already identifies different bytes"
                )
            _write_atomic(root / "active-generation", (digest + "\n").encode("ascii"))
        return {
            "origin": REPOSITORY,
            "release": release_tag,
            "revision": catalog["revision"],
            "sha256": digest,
        }
    finally:
        if staging.exists():
            import shutil

            shutil.rmtree(staging)


def _verify_generation(
    generation: Path, expected_digest: str
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if generation.is_symlink() or not generation.is_dir():
        raise CatalogError("Active template generation is not a regular directory")
    catalog_path = generation / "catalog.json"
    if catalog_path.is_symlink():
        raise CatalogError("Template catalog cache contains a symlink")
    catalog_bytes = catalog_path.read_bytes()
    if hashlib.sha256(catalog_bytes).hexdigest() != expected_digest:
        raise CatalogError("Cached template catalog was modified")
    catalog = json.loads(catalog_bytes)
    _, release_tag = _catalog_url(
        f"https://github.com/joshyorko/actions-templates/releases/download/{catalog.get('release_tag', '')}/catalog.json"
    )
    entries = _versions(catalog, release_tag)
    archives_root = generation / "archives"
    if archives_root.is_symlink() or not archives_root.is_dir():
        raise CatalogError("Template archive cache is not a regular directory")
    for entry in entries:
        template_root = archives_root / entry["id"]
        if template_root.is_symlink() or not template_root.is_dir():
            raise CatalogError(
                f"Cached template directory is missing for {entry['id']}"
            )
        path = template_root / f"{entry['version']}.zip"
        if path.is_symlink() or not path.is_file():
            raise CatalogError(f"Cached template archive is missing for {entry['id']}")
        data = path.read_bytes()
        if (
            len(data) != entry["size"]
            or hashlib.sha256(data).hexdigest() != entry["sha256"]
        ):
            raise CatalogError(
                f"Cached template archive was modified for {entry['id']}"
            )
        _validate_archive(data, entry["files"])
    return catalog, entries


def _read_active_catalog(root: Path | None = None):
    root = root or catalog_root()
    if root.is_symlink():
        return None
    pointer = root / "active-generation"
    if not pointer.is_symlink() and pointer.is_file():
        digest = pointer.read_text(encoding="ascii").strip()
        if _HEX_DIGEST.fullmatch(digest):
            generation = root / "generations" / digest
            try:
                catalog, entries = _verify_generation(generation, digest)
                return catalog, digest, entries, generation
            except (
                OSError,
                ValueError,
                CatalogError,
                json.JSONDecodeError,
                AttributeError,
                EOFError,
                zlib.error,
            ):
                log.warning(
                    "The active template generation failed verification; trying retained generations"
                )

    generations = root / "generations"
    if generations.is_symlink() or not generations.is_dir():
        return None
    valid = _retained_generations(root)
    if not valid:
        return None
    return max(valid, key=lambda item: item[0]["revision"])


def _retained_generations(
    root: Path,
) -> list[tuple[dict[str, Any], str, list[dict[str, Any]], Path]]:
    generations = root / "generations"
    if generations.is_symlink() or not generations.is_dir():
        return []
    valid = []
    for generation in generations.iterdir():
        if not _HEX_DIGEST.fullmatch(generation.name):
            continue
        try:
            catalog, entries = _verify_generation(generation, generation.name)
            valid.append((catalog, generation.name, entries, generation))
        except (
            OSError,
            ValueError,
            CatalogError,
            json.JSONDecodeError,
            AttributeError,
            EOFError,
            zlib.error,
        ):
            continue
    return valid


def list_catalog() -> dict[str, Any] | None:
    active = _read_active_catalog()
    if not active:
        return None
    catalog, digest, entries, _ = active
    return {
        "origin": REPOSITORY,
        "release": catalog["release_tag"],
        "revision": catalog["revision"],
        "sha256": digest,
        "templates": [
            {
                key: entry[key]
                for key in ("id", "version", "runtime", "rcc", "core", "sha256")
            }
            for entry in entries
        ],
    }


def available_template_versions(template_id: str) -> list[dict[str, Any]]:
    active = _read_active_catalog()
    if not active:
        return []
    _, _, entries, generation = active
    found = [entry for entry in entries if entry["id"] == template_id]
    for entry in found:
        entry["path"] = (
            generation / "archives" / template_id / f"{entry['version']}.zip"
        )
    return found


def resolve_template(template_id: str, version: str | None = None) -> Path | None:
    entries = available_template_versions(template_id)
    if version is not None:
        for entry in entries:
            if entry["version"] == version:
                _require_compatible(entry)
                return entry["path"]
        for _, _, retained_entries, generation in _retained_generations(catalog_root()):
            for entry in retained_entries:
                if entry["id"] == template_id and entry["version"] == version:
                    _require_compatible(entry)
                    return generation / "archives" / template_id / f"{version}.zip"
        if entries:
            raise CatalogError(
                f"Template {template_id} version {version} is not in the verified catalog"
            )
        return None
    if entries:
        selected = max(entries, key=lambda entry: Version(entry["version"]))
        _require_compatible(selected)
        return selected["path"]
    return None


def extract_verified_archive(archive_path: Path, destination: Path) -> None:
    data = archive_path.read_bytes()
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        members = archive.infolist()
        for member in members:
            if not _safe_member_name(member.filename):
                raise CatalogError("Template archive contains an unsafe path")
            mode = member.external_attr >> 16
            if (
                stat.S_IFMT(mode) not in (0, stat.S_IFREG)
                or member.is_dir()
                or member.flag_bits & 1
            ):
                raise CatalogError("Template archive contains a link or special file")
            target = destination.joinpath(*PurePosixPath(member.filename).parts)
            if not target.resolve().is_relative_to(destination.resolve()):
                raise CatalogError("Template member escapes the project directory")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(archive.read(member))
