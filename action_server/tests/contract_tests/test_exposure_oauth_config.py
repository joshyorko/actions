import json
from pathlib import Path

import pytest

from actions.server._exposure_oauth_config import load_oauth_config

ENDPOINT = "https://mcp.example.com/mcp"


def config():
    return {
        "issuer": "https://auth.example.com/tenant",
        "jwks_url": "https://auth.example.com/jwks",
        "audience": ENDPOINT,
        "resource": ENDPOINT,
        "authorization_servers": ["https://auth.example.com/tenant"],
        "required_scopes": ["mcp:invoke"],
        "leeway_seconds": 2.0,
    }


def test_valid_config(tmp_path):
    path = tmp_path / "oauth.json"
    path.write_text(json.dumps(config()))
    assert load_oauth_config(path, ENDPOINT).model_dump() == config()


@pytest.mark.parametrize(
    "change",
    [
        {"audience": "https://other.example.com/mcp"},
        {"resource": "https://other.example.com/mcp"},
        {"issuer": "http://auth.example.com"},
        {"jwks_url": "https://user:password@auth.example.com/jwks"},
        {"issuer": "https://localhost/"},
        {"jwks_url": "https://127.0.0.1/jwks"},
        {"authorization_servers": []},
        {"authorization_servers": ["https://auth.example.com/?token=x"]},
        {"required_scopes": ["bad scope"]},
        {"leeway_seconds": 31},
        {"leeway_seconds": True},
        {"client_secret": "secret-value"},
    ],
)
def test_reject_invalid_config_without_echoing_content(tmp_path, change):
    path = tmp_path / "oauth.json"
    path.write_text(json.dumps(config() | change))
    with pytest.raises(ValueError) as exc:
        load_oauth_config(path, ENDPOINT)
    assert "secret-value" not in str(exc.value)
    assert "password" not in str(exc.value)


@pytest.mark.parametrize(
    "content", ['{"issuer":', '{"issuer":"a","issuer":"b"}', "NaN", "[]"]
)
def test_reject_invalid_json(tmp_path, content):
    path = tmp_path / "oauth.json"
    path.write_text(content)
    with pytest.raises(ValueError):
        load_oauth_config(path, ENDPOINT)


def test_missing_file_and_missing_path(tmp_path):
    for path in (None, tmp_path / "missing"):
        with pytest.raises(ValueError):
            load_oauth_config(path, ENDPOINT)


def test_cli_option_maps_to_settings(tmp_path):
    from actions.server._cli_impl import _create_parser
    from actions.server._settings import Settings

    path = tmp_path / "oauth.json"
    args = _create_parser().parse_args(["start", "--expose-oauth-config", str(path)])
    assert args.expose_oauth_config == path
    settings = Settings._create(args)
    assert settings.expose_oauth_config == path


def test_reject_non_utf8_json(tmp_path):
    path = tmp_path / "oauth.json"
    path.write_bytes(json.dumps(config()).encode("utf-16"))
    with pytest.raises(ValueError):
        load_oauth_config(path, ENDPOINT)


def test_start_help_matches_snapshot(capsys):
    from actions.server._cli_impl import _create_parser

    with pytest.raises(SystemExit) as exc:
        _create_parser().parse_args(["start", "-h"])
    assert exc.value.code == 0
    snapshot = (
        Path(__file__).parents[1] / "action_server_tests/test_cli/test_help_start.txt"
    )
    assert capsys.readouterr().out.strip() == snapshot.read_text().strip()
