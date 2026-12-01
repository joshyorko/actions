import json
from pathlib import Path
from types import SimpleNamespace

import pytest


def test_profile_parser_requires_target_for_each_operation():
    from actions.server._cli_impl import _create_parser

    parser = _create_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["env", "profile"])
    for command in ("status", "import", "switch"):
        with pytest.raises(SystemExit):
            parser.parse_args(["env", "profile", command])


def test_profile_status_is_allowlisted_and_uses_the_selected_rcc(
    monkeypatch, tmp_path, capsys
):
    from actions.server._cli_impl import _create_parser
    from actions.server._rcc import Rcc
    from actions.server.env import handle_env_command

    actions = Rcc(Path("/bundled/rcc"), tmp_path / "actions")
    robots = Rcc(Path("/bundled/rcc"), tmp_path / "robots")
    assert actions._compute_env()["ROBOCORP_HOME"] == str(tmp_path / "actions")
    assert robots._compute_env()["ROBOCORP_HOME"] == str(tmp_path / "robots")
    calls = []

    def run_rcc(self, args, **kwargs):
        calls.append((self, args, kwargs))
        if args == ["configuration", "switch", "--json"]:
            return SimpleNamespace(
                success=True,
                result=json.dumps(
                    {"current": "corporate", "profiles": {"corporate": "approved"}}
                ),
            )
        if args == ["config", "settings", "--json"]:
            return SimpleNamespace(
                success=True,
                result=json.dumps(
                    {
                        "certificates": {
                            "verify-ssl": True,
                            "ssl-no-revoke": False,
                        },
                        "proxy-password": "must-not-appear",
                        "certificate": "private-certificate-bytes",
                    }
                ),
            )
        if args == ["--version"]:
            return SimpleNamespace(success=True, result="v18.19.12\n")
        raise AssertionError(args)

    monkeypatch.setattr(Rcc, "_run_rcc", run_rcc)
    parsed = _create_parser().parse_args(
        ["env", "profile", "status", "--target", "robots", "--json"]
    )
    assert handle_env_command(parsed, actions, robots) == 0
    assert calls[0][0] is robots
    assert calls[0][1] == ["configuration", "switch", "--json"]
    assert calls[1][0] is robots
    assert calls[2][0] is robots
    output = capsys.readouterr().out
    status = json.loads(output)
    assert status["active_profile"] == "corporate"
    assert status["rcc_home"] == str(tmp_path / "robots")
    assert status["verify_ssl"] is True
    assert status["ssl_no_revoke"] is False
    assert "must-not-appear" not in output
    assert "private-certificate-bytes" not in output


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        (
            ["import", "--filename", "approved.yaml"],
            ["configuration", "import", "--filename", "approved.yaml"],
        ),
        (
            ["import", "--filename", "approved.yaml", "--switch"],
            ["configuration", "import", "--filename", "approved.yaml", "--switch"],
        ),
        (
            ["switch", "--name", "corporate"],
            ["configuration", "switch", "--profile", "corporate"],
        ),
    ],
)
def test_profile_mutations_use_only_explicit_robots_target(
    monkeypatch, tmp_path, command, expected
):
    from actions.server._cli_impl import _create_parser
    from actions.server._rcc import Rcc
    from actions.server.env import handle_env_command

    actions = Rcc(Path("/bundled/rcc"), tmp_path / "actions")
    robots = Rcc(Path("/bundled/rcc"), tmp_path / "robots")
    calls = []

    original_profile = tmp_path / "approved.yaml"
    original_bytes = b"name: corporate\n"
    original_profile.write_bytes(original_bytes)
    staged_paths = []

    def run_rcc(self, args, **kwargs):
        if args[1] == "import":
            staged_path = Path(args[3])
            assert staged_path != original_profile
            assert staged_path.read_bytes() == original_bytes
            staged_paths.append(staged_path)
            args = [*args[:3], "approved.yaml", *args[4:]]
        calls.append((self, args, kwargs))
        return SimpleNamespace(success=True, result="")

    monkeypatch.setattr(Rcc, "_run_rcc", run_rcc)
    cli_args = [
        str(original_profile) if arg == "approved.yaml" else arg for arg in command
    ]
    parsed = _create_parser().parse_args(
        ["env", "profile", *cli_args, "--target", "robots"]
    )
    assert handle_env_command(parsed, actions, robots) == 0
    assert calls == [(robots, expected, {"log_errors": False, "log_output": False})]
    assert all(not path.exists() for path in staged_paths)


def test_profile_mutation_failure_does_not_surface_rcc_output(monkeypatch, tmp_path):
    from actions.server._rcc import Rcc

    rcc = Rcc(Path("/bundled/rcc"), tmp_path / "robots")

    def fail(*args, **kwargs):
        return SimpleNamespace(
            success=False,
            message="proxy-password=secret certificate=private-bytes",
        )

    monkeypatch.setattr(rcc, "_run_rcc", fail)
    path = tmp_path / "approved.yaml"
    path.write_text("name: corporate\n", encoding="utf-8")
    result = rcc.import_profile(path, switch=False)
    assert not result.success
    assert "secret" not in result.message
    assert "private-bytes" not in result.message


def test_profile_wrapper_uses_bundled_command_shape(monkeypatch, tmp_path):
    from actions.server._rcc import Rcc
    from actions.server._robo_utils import process

    rcc = Rcc(Path("/bundled/rcc"), tmp_path / "robots")
    observed = {}

    def build_subprocess_kwargs(cwd, env, stderr):
        observed["env"] = env
        return {"cwd": cwd, "env": env, "stderr": stderr}

    monkeypatch.setattr(process, "build_subprocess_kwargs", build_subprocess_kwargs)
    args, _ = rcc._compute_launch_args_and_kwargs(
        None,
        rcc._compute_env(),
        ["configuration", "switch", "--profile", "corporate"],
    )
    assert args == [
        "/bundled/rcc",
        "configuration",
        "switch",
        "--profile",
        "corporate",
        "--controller",
        "action-server",
        "--bundled",
        "--robocorp",
    ]
    assert observed["env"]["ROBOCORP_HOME"] == str(tmp_path / "robots")


def test_certificate_failure_diagnostic_names_runtime_target(monkeypatch, tmp_path):
    from actions.server._rcc import Rcc

    rcc = Rcc(Path("/bundled/rcc"), tmp_path / "robots", profile_target="robots")
    monkeypatch.setattr(
        rcc,
        "_run_rcc",
        lambda *args, **kwargs: SimpleNamespace(
            success=False, message="CRYPT_E_NO_REVOCATION_CHECK"
        ),
    )
    result = rcc._create_env_and_get_vars(Path("/package.yaml"), "hash", False)
    assert not result.success
    assert "env profile status --target robots --json" in result.message
    assert str(tmp_path / "robots") in result.message
    assert "env profile import --target robots" in result.message
    assert "do not disable verification" in result.message


@pytest.mark.parametrize(
    "profile",
    (
        b"settings: {}\n",
        b"name: '  '\n",
        b"name: '$PROFILE_DIR'\n",
        b"name: first\nname: second\n",
        b"name: [malformed\n",
    ),
)
def test_profile_import_rejects_unsafe_names(monkeypatch, tmp_path, profile):
    from actions.server._rcc import Rcc

    def unexpected_call(*args, **kwargs):
        pytest.fail("Invalid profile must be rejected before invoking RCC")

    monkeypatch.setattr(Rcc, "_run_rcc", unexpected_call)
    path = tmp_path / "invalid-profile.yaml"
    path.write_bytes(profile)
    result = Rcc(Path("/bundled/rcc"), tmp_path / "robots").import_profile(
        path, switch=False
    )
    assert not result.success
    assert "profile" in result.message.lower()


@pytest.mark.parametrize("name", ("", "   ", "dir/name", "%PROFILE%", "--switch"))
def test_profile_switch_rejects_unsafe_names(monkeypatch, tmp_path, name):
    from actions.server._rcc import Rcc

    def unexpected_call(*args, **kwargs):
        pytest.fail("Invalid profile name must be rejected before invoking RCC")

    monkeypatch.setattr(Rcc, "_run_rcc", unexpected_call)
    result = Rcc(Path("/bundled/rcc"), tmp_path / "robots").switch_profile(name)
    assert not result.success
    assert "profile" in result.message.lower()
