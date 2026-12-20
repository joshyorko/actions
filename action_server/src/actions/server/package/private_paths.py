"""Private Runtime state and identity-checked reads of authored package files."""

import json
import os
import stat
from pathlib import Path

from actions.server._errors_action_server import ActionServerValidationError
from actions.server._portable_paths import is_private_source_path

_MAX_EXPOSURE_CONNECTION_BYTES = 256 * 1024


def _configured_oauth2_paths() -> list[Path]:
    from actions.server import _settings

    paths: list[Path] = []
    global_settings = _settings._global_settings
    if global_settings is not None and global_settings.oauth2_settings:
        paths.append(Path(global_settings.oauth2_settings).expanduser())
    env_oauth2 = os.environ.get("ACTION_SERVER_OAUTH2_SETTINGS")
    if env_oauth2:
        paths.append(Path(env_oauth2).expanduser())
    return paths


def _configured_exposure_secret_paths() -> list[tuple[str, Path]]:
    paths: list[tuple[str, Path]] = []
    for variable in ("ACTION_SERVER_EXPOSURE_TOKEN_FILE", "CLOUDFLARE_API_TOKEN_FILE"):
        configured = os.environ.get(variable)
        if configured:
            paths.append((variable, Path(configured).expanduser()))
    return paths


def _saved_exposure_connection_secret_paths(
    actions_home: Path,
) -> list[tuple[str, Path]]:
    paths: list[tuple[str, Path]] = []
    exposure_dir = actions_home / "exposure"
    connections_dir = exposure_dir / "connections"
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    try:
        for directory in (exposure_dir, connections_dir):
            meta = directory.lstat()
            if (
                stat.S_ISLNK(meta.st_mode)
                or not stat.S_ISDIR(meta.st_mode)
                or bool(getattr(meta, "st_file_attributes", 0) & reparse_flag)
            ):
                return paths
        entries = sorted(connections_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return paths

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    for entry in entries:
        if not entry.name.endswith(".json"):
            continue
        try:
            entry_meta = entry.lstat()
            if (
                stat.S_ISLNK(entry_meta.st_mode)
                or not stat.S_ISREG(entry_meta.st_mode)
                or bool(getattr(entry_meta, "st_file_attributes", 0) & reparse_flag)
                or entry_meta.st_size > _MAX_EXPOSURE_CONNECTION_BYTES
            ):
                continue
            fd = os.open(entry, flags)
            try:
                fmeta = os.fstat(fd)
                if (
                    not stat.S_ISREG(fmeta.st_mode)
                    or not os.path.samestat(entry_meta, fmeta)
                    or fmeta.st_size > _MAX_EXPOSURE_CONNECTION_BYTES
                ):
                    continue
                with os.fdopen(fd, "rb") as stream:
                    fd = -1
                    raw = stream.read(_MAX_EXPOSURE_CONNECTION_BYTES + 1)
            finally:
                if fd >= 0:
                    os.close(fd)
            if len(raw) > _MAX_EXPOSURE_CONNECTION_BYTES:
                continue
            parsed = json.loads(raw.decode("utf-8"))
        except (OSError, UnicodeError, ValueError):
            continue
        if not isinstance(parsed, dict):
            continue
        cred_src = parsed.get("credential_source")
        if (
            isinstance(cred_src, dict)
            and cred_src.get("kind") == "file"
            and isinstance(cred_src.get("path"), str)
            and cred_src["path"].strip()
        ):
            conn_name = parsed.get("name")
            label = (
                f"exposure connection '{conn_name}'"
                if isinstance(conn_name, str) and conn_name
                else f"exposure connection file '{entry.name}'"
            )
            paths.append((label, Path(cred_src["path"]).expanduser()))
    return paths


def private_roots(root: Path, datadir: Path | None = None) -> set[Path]:
    from actions.server._settings import get_actions_home, get_robots_home

    root = root.resolve()
    excluded = set()
    actions_home_raw: Path | None = None
    for variable, default in (
        ("ACTIONS_HOME", get_actions_home),
        ("ROBOTS_HOME", get_robots_home),
    ):
        configured = os.environ.get(variable)
        raw_home = Path(configured).expanduser() if configured else default()
        home = raw_home.resolve()
        if root.is_relative_to(home):
            raise ActionServerValidationError(
                f"Move the package root outside {variable}."
            )
        excluded.add(home)
        if variable == "ACTIONS_HOME":
            actions_home_raw = raw_home
            exposure_dir = (home / "exposure").resolve()
            if root.is_relative_to(exposure_dir):
                raise ActionServerValidationError(
                    "Move the package root outside ACTIONS_HOME/exposure."
                )
            excluded.add(exposure_dir)
    if datadir is not None:
        data = datadir.resolve()
        if data == root:
            excluded.update(
                data / name
                for name in (
                    "artifacts",
                    "work_item_files",
                    "secrets",
                    "env-info",
                    "rcc-receipts",
                    "tmpdir",
                    "server_log.txt",
                    "action_server.lock",
                    ".rcc-runtime-sources",
                )
            )
            excluded.update(
                data / (name + suffix)
                for name in ("server.db", "workitems.db")
                for suffix in ("", "-wal", "-shm", "-journal")
            )
        else:
            excluded.add(data)
    for oauth2_path in _configured_oauth2_paths():
        resolved_oauth2 = oauth2_path.resolve()
        if resolved_oauth2.is_relative_to(root) and not any(
            resolved_oauth2.is_relative_to(path) for path in excluded
        ):
            relative = resolved_oauth2.relative_to(root)
            raise ActionServerValidationError(
                f"Configured OAuth2 settings file {relative} is inside the package root. Move credentials outside source."
            )
    secret_paths = list(_configured_exposure_secret_paths())
    if actions_home_raw is not None:
        secret_paths.extend(_saved_exposure_connection_secret_paths(actions_home_raw))
    for env_name, secret_path in secret_paths:
        resolved_secret = secret_path.resolve()
        if resolved_secret.is_relative_to(root) and not any(
            resolved_secret.is_relative_to(path) for path in excluded
        ):
            relative = resolved_secret.relative_to(root)
            raise ActionServerValidationError(
                f"Configured exposure secret file ({env_name}) {relative} is inside the package root. Move credentials outside source."
            )
    return {path.relative_to(root) for path in excluded if path.is_relative_to(root)}


def private_member(relative: Path, excluded: set[Path]) -> bool:
    return is_private_source_path(relative.parts) or any(
        relative.is_relative_to(path) for path in excluded
    )


def read_member(root: Path, path: Path, excluded: set[Path]) -> tuple[bytes, int]:
    """Read from the checked open file and reject changes before returning bytes."""
    relative = path.relative_to(root)
    error = ActionServerValidationError(
        f"Unsafe or changed package file {relative}. Move credentials outside source and remove unsafe links."
    )
    try:
        target = path.resolve(strict=True)
        if not target.is_relative_to(root) or private_member(
            target.relative_to(root), excluded
        ):
            raise error
        before = target.lstat()
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise error
        flags = (
            os.O_RDONLY
            | getattr(os, "O_BINARY", 0)
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
        )
        with os.fdopen(os.open(target, flags), "rb") as stream:
            opened = os.fstat(stream.fileno())
            if (
                not os.path.samestat(before, opened)
                or path.resolve(strict=True) != target
            ):
                raise error
            payload = stream.read()
            after = os.fstat(stream.fileno())
            # On Windows stat may expose creation time as ctime while
            # fstat reports change time. Compare each to its own baseline.
            current = path.stat()
            if (
                not os.path.samestat(after, current)
                or path.resolve(strict=True) != target
                or before.st_mtime_ns != after.st_mtime_ns
                or before.st_ctime_ns != current.st_ctime_ns
                or opened.st_ctime_ns != after.st_ctime_ns
                or opened.st_mtime_ns != after.st_mtime_ns
                or current.st_mtime_ns != before.st_mtime_ns
                or current.st_size != before.st_size
                or current.st_nlink != 1
                or len(payload) != before.st_size
            ):
                raise error
            return payload, stat.S_IMODE(after.st_mode)
    except (OSError, RuntimeError) as exc:
        raise error from exc
