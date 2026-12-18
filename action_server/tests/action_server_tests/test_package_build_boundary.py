import zipfile
from pathlib import Path

import pytest


def test_package_zip_excludes_runtime_state_and_keeps_authored_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from actions.server.package._package_build import build_package

    package = tmp_path / "package"
    package.mkdir()
    (package / "package.yaml").write_text(
        "name: Example\nspec-version: v2\npackaging:\n  exclude:\n    - '*.tmp'\n"
    )
    (package / "keep.json").write_bytes(b"authored")
    (package / "skip.tmp").write_bytes(b"excluded")
    datadir = package / "data"
    datadir.mkdir()
    (datadir / "state").write_bytes(b"SYNTHETIC_DATADIR_CANARY")
    home = package / "home"
    home.mkdir()
    (home / "state").write_bytes(b"SYNTHETIC_HOME_CANARY")
    robots = package / "robots-home"
    robots.mkdir()
    (robots / "token").write_bytes(b"private")
    monkeypatch.setenv("ROBOTS_HOME", str(robots))
    monkeypatch.setenv("ACTIONS_HOME", str(home))
    monkeypatch.setattr("actions.server._cli_impl._main_retcode", lambda *a, **k: 0)

    result = build_package(package, str(tmp_path), str(datadir), True)
    assert result.return_code == 0
    assert result.package_path is not None
    with zipfile.ZipFile(result.package_path) as contents:
        assert contents.read("keep.json") == b"authored"
        assert "skip.tmp" not in contents.namelist()
        assert "data/state" not in contents.namelist()
        assert "home/state" not in contents.namelist()
        assert "robots-home/token" not in contents.namelist()


def test_package_zip_rejects_escaping_link(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from actions.server._errors_action_server import ActionServerValidationError
    from actions.server.package._package_build import build_package

    package = tmp_path / "package"
    package.mkdir()
    (package / "package.yaml").write_text("name: Example\nspec-version: v2\n")
    (package / "legitimate.txt").write_bytes(b"legitimate")
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"SYNTHETIC_EXTERNAL_CANARY")
    (package / "link.txt").symlink_to(outside)
    monkeypatch.setattr("actions.server._cli_impl._main_retcode", lambda *a, **k: 0)
    with pytest.raises(ActionServerValidationError):
        build_package(package, str(tmp_path), "", True)
    archive = tmp_path / "example.zip"
    if archive.exists():
        with zipfile.ZipFile(archive) as contents:
            assert all(
                b"SYNTHETIC_EXTERNAL_CANARY" not in contents.read(n)
                for n in contents.namelist()
            )


def test_snapshot_keeps_authored_certificate_but_not_private_state(
    tmp_path, monkeypatch
):
    from actions.server._action_package_handler import ActionPackageHandler

    package = tmp_path / "package"
    home = package / "runtime"
    home.mkdir(parents=True)
    monkeypatch.setenv("ACTIONS_HOME", str(home))
    (home / "token").write_bytes(b"synthetic")
    (package / ".actions-private").mkdir()
    (package / ".actions-private" / "token").write_bytes(b"synthetic")
    (package / "public.pem").write_bytes(b"authored")
    snapshot, _ = ActionPackageHandler(
        str(package), tmp_path / "data"
    ).prepare_runtime_source_snapshot()
    assert (snapshot / "public.pem").read_bytes() == b"authored"
    assert not (snapshot / "runtime").exists()
    assert not (snapshot / ".actions-private").exists()


def test_changed_member_does_not_replace_last_good_zip(tmp_path, monkeypatch):
    import os

    from actions.server._errors_action_server import ActionServerValidationError
    from actions.server.package._package_build import build_package

    package = tmp_path / "package"
    package.mkdir()
    (package / "package.yaml").write_text("name: Example\nspec-version: v2\n")
    source = package / "public.pem"
    source.write_bytes(b"authored")
    archive = tmp_path / "example.zip"
    archive.write_bytes(b"last-good")
    replacement = tmp_path / "other"
    replacement.write_bytes(b"private-canary")
    original = os.open

    def swap(path, *args, **kwargs):
        if path == source:
            replacement.replace(source)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", swap)
    monkeypatch.setattr("actions.server._cli_impl._main_retcode", lambda *a, **k: 0)
    with pytest.raises(ActionServerValidationError, match="public.pem"):
        build_package(package, str(tmp_path), "", True)
    assert archive.read_bytes() == b"last-good"


@pytest.mark.parametrize("snapshot", [False, True])
def test_private_hard_link_rejected(tmp_path, monkeypatch, snapshot):
    from actions.server._action_package_handler import ActionPackageHandler
    from actions.server._errors_action_server import ActionServerValidationError
    from actions.server.package._package_build import build_package

    package = tmp_path / "package"
    package.mkdir()
    home = tmp_path / "private"
    home.mkdir()
    monkeypatch.setenv("ACTIONS_HOME", str(home))
    (home / "token").write_bytes(b"synthetic")
    (package / "public.pem").hardlink_to(home / "token")
    (package / "package.yaml").write_text("name: Example\nspec-version: v2\n")
    monkeypatch.setattr("actions.server._cli_impl._main_retcode", lambda *a, **k: 0)
    with pytest.raises(ActionServerValidationError, match="public.pem"):
        if snapshot:
            ActionPackageHandler(
                str(package), tmp_path / "data"
            ).prepare_runtime_source_snapshot()
        else:
            build_package(package, str(tmp_path), "", True)


def test_zip_in_current_directory_does_not_include_itself(tmp_path, monkeypatch):
    from actions.server.package._package_build import build_package

    monkeypatch.chdir(tmp_path)
    (tmp_path / "package.yaml").write_text("name: Example\nspec-version: v2\n")
    monkeypatch.setattr("actions.server._cli_impl._main_retcode", lambda *a, **k: 0)
    for _ in range(2):
        result = build_package(Path("."), ".", "", True)
        with zipfile.ZipFile(result.package_path) as contents:
            assert contents.namelist() == ["package.yaml"]


@pytest.mark.parametrize("home_variable", ["ACTIONS_HOME", "ROBOTS_HOME"])
@pytest.mark.parametrize("snapshot", [False, True])
def test_package_inside_configured_home_is_rejected(
    tmp_path, monkeypatch, home_variable, snapshot
):
    from actions.server._action_package_handler import ActionPackageHandler
    from actions.server._errors_action_server import ActionServerValidationError
    from actions.server.package._package_build import build_package

    home = tmp_path / "home"
    package = home / "package"
    package.mkdir(parents=True)
    (package / "package.yaml").write_text("name: Example\nspec-version: v2\n")
    (package / "token").write_bytes(b"SYNTHETIC_HOME_CANARY")
    monkeypatch.setenv("ACTIONS_HOME", str(tmp_path / "other-actions-home"))
    monkeypatch.setenv("ROBOTS_HOME", str(tmp_path / "other-robots-home"))
    monkeypatch.setenv(home_variable, str(home))
    monkeypatch.setattr("actions.server._cli_impl._main_retcode", lambda *a, **k: 0)
    archive = tmp_path / "example.zip"
    archive.write_bytes(b"last-good")
    with pytest.raises(ActionServerValidationError, match=home_variable):
        if snapshot:
            ActionPackageHandler(
                str(package), tmp_path / "data"
            ).prepare_runtime_source_snapshot()
        else:
            build_package(package, str(tmp_path), "", True)
    assert archive.read_bytes() == b"last-good"
    assert (package / "token").read_bytes() == b"SYNTHETIC_HOME_CANARY"


def test_directory_symlink_zip_and_snapshot_selection(tmp_path, monkeypatch):
    from actions.server._action_package_handler import ActionPackageHandler
    from actions.server._errors_action_server import ActionServerValidationError
    from actions.server.package._package_build import build_package

    package = tmp_path / "package"
    package.mkdir()
    (package / "package.yaml").write_text("name: Example\nspec-version: v2\n")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "token").write_bytes(b"SYNTHETIC_EXTERNAL_CANARY")
    try:
        (package / "linked").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks unavailable")
    monkeypatch.setattr("actions.server._cli_impl._main_retcode", lambda *a, **k: 0)
    result = build_package(package, str(tmp_path), "", True)
    with zipfile.ZipFile(result.package_path) as archive:
        assert "linked/token" not in archive.namelist()
        assert all(
            b"SYNTHETIC_EXTERNAL_CANARY" not in archive.read(name)
            for name in archive.namelist()
        )
    with pytest.raises(ActionServerValidationError, match="directory symlinks"):
        ActionPackageHandler(
            str(package), tmp_path / "data"
        ).prepare_runtime_source_snapshot()


def test_package_zip_excludes_private_credentials_and_keeps_legitimate_pem(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from actions.server.package._package_build import build_package

    package = tmp_path / "package"
    package.mkdir()
    (package / "package.yaml").write_text("name: Example\nspec-version: v2\n")
    (package / ".actions-private").mkdir()
    (package / ".actions-private" / "token").write_bytes(b"SYNTHETIC_PRIVATE_DIR")
    (package / ".api_key").write_bytes(b"SYNTHETIC_API_KEY")
    (package / "public.pem").write_bytes(b"authored-cert")
    monkeypatch.setattr("actions.server._cli_impl._main_retcode", lambda *a, **k: 0)

    result = build_package(package, str(tmp_path), "", True)
    assert result.return_code == 0
    assert result.package_path is not None
    with zipfile.ZipFile(result.package_path) as contents:
        names = set(contents.namelist())
        assert "public.pem" in names
        assert contents.read("public.pem") == b"authored-cert"
        assert ".api_key" not in names
        assert ".actions-private/token" not in names


def test_snapshot_excludes_api_key_robots_home_and_nested_datadir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from actions.server._action_package_handler import ActionPackageHandler

    package = tmp_path / "package"
    robots_home = package / "robots-home"
    nested_datadir = package / "nested-datadir"
    robots_home.mkdir(parents=True)
    nested_datadir.mkdir(parents=True)
    monkeypatch.setenv("ROBOTS_HOME", str(robots_home))
    (package / ".api_key").write_bytes(b"SYNTHETIC_API_KEY")
    (robots_home / "secret").write_bytes(b"SYNTHETIC_ROBOTS_SECRET")
    (nested_datadir / "server.db").write_bytes(b"SYNTHETIC_DB")
    (package / "actions.py").write_text("# ok\n")

    snapshot, _ = ActionPackageHandler(
        str(package), nested_datadir
    ).prepare_runtime_source_snapshot()
    assert (snapshot / "actions.py").exists()
    assert not (snapshot / ".api_key").exists()
    assert not (snapshot / "robots-home").exists()
    assert not (snapshot / "nested-datadir").exists()


@pytest.mark.parametrize("via_env", [False, True])
@pytest.mark.parametrize("snapshot", [False, True])
def test_configured_oauth2_settings_inside_package_root_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, via_env: bool, snapshot: bool
) -> None:
    from actions.server import _settings
    from actions.server._action_package_handler import ActionPackageHandler
    from actions.server._errors_action_server import ActionServerValidationError
    from actions.server._settings import Settings
    from actions.server.package._package_build import build_package

    package = tmp_path / "package"
    package.mkdir()
    (package / "package.yaml").write_text("name: Example\nspec-version: v2\n")
    oauth_file = package / "oauth2_config.yaml"
    oauth_file.write_text("clientSecret: SYNTHETIC_OAUTH_SECRET_DO_NOT_LEAK\n")
    if via_env:
        monkeypatch.setenv("ACTION_SERVER_OAUTH2_SETTINGS", str(oauth_file))
    else:
        settings = Settings(
            datadir=tmp_path / "data",
            artifacts_dir=tmp_path / "data" / "artifacts",
            oauth2_settings=str(oauth_file),
        )
        monkeypatch.setattr(_settings, "_global_settings", settings)
    monkeypatch.setattr("actions.server._cli_impl._main_retcode", lambda *a, **k: 0)
    archive = tmp_path / "example.zip"
    archive.write_bytes(b"last-good")

    with pytest.raises(ActionServerValidationError) as exc_info:
        if snapshot:
            ActionPackageHandler(
                str(package), tmp_path / "data"
            ).prepare_runtime_source_snapshot()
        else:
            build_package(package, str(tmp_path), "", True)

    message = str(exc_info.value)
    assert "oauth2_config.yaml" in message
    assert "Move credentials outside source" in message
    assert "SYNTHETIC_OAUTH_SECRET_DO_NOT_LEAK" not in message
    assert archive.read_bytes() == b"last-good"
