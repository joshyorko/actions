"""Private Runtime state and identity-checked reads of authored package files."""

import os
import stat
from pathlib import Path

from actions.server._errors_action_server import ActionServerValidationError
from actions.server._portable_paths import is_private_source_path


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


def private_roots(root: Path, datadir: Path | None = None) -> set[Path]:
    from actions.server._settings import get_actions_home, get_robots_home

    root = root.resolve()
    excluded = set()
    for variable, default in (
        ("ACTIONS_HOME", get_actions_home),
        ("ROBOTS_HOME", get_robots_home),
    ):
        configured = os.environ.get(variable)
        home = (Path(configured).expanduser() if configured else default()).resolve()
        if root.is_relative_to(home):
            raise ActionServerValidationError(
                f"Move the package root outside {variable}."
            )
        excluded.add(home)
        if variable == "ACTIONS_HOME":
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
    for env_name, secret_path in _configured_exposure_secret_paths():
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
