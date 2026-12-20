"""Contract tests for the private, schema-versioned exposure state store."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest
from pydantic import ValidationError

from actions.server import _exposure_store as store
from actions.server.mcp._exposure import StaticBearer


@pytest.fixture
def actions_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "actions-home"
    monkeypatch.setenv("ACTIONS_HOME", str(home))
    return home


def _sample_binding(profile: str = "receipts") -> str:
    return store.compute_profile_binding(
        profile=profile,
        hostname="receipts.example.test",
        package_name="my-package",
        connection="cf-main",
    )


def test_validate_name_and_profile_binding():
    assert store.validate_name("a") == "a"
    assert store.validate_name("prod-mcp-1") == "prod-mcp-1"
    for invalid in ("", "1abc", "Upper", "under_score", "../escape", "a" * 49, "-dash"):
        with pytest.raises(ValueError):
            store.validate_name(invalid)

    b1 = _sample_binding()
    b2 = _sample_binding()
    assert b1 == b2
    assert len(b1) == 64
    assert b1 != store.compute_profile_binding(
        profile="other",
        hostname="receipts.example.test",
        package_name="my-package",
        connection="cf-main",
    )


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("30m", 1800.0),
        ("2h", 7200.0),
        ("3600s", 3600.0),
        ("1h30m", 5400.0),
        ("1d2h30m15s", 95415.0),
        ("3600", 3600.0),
        (" 90.5 ", 90.5),
        ("0.5s", 0.5),
        ("30d", 30.0 * 86400.0),
    ],
)
def test_parse_ttl_duration_valid(raw: str, expected: float):
    assert store.parse_ttl_duration(raw) == pytest.approx(expected)


@pytest.mark.parametrize(
    "raw",
    ["", "   ", "0", "0s", "-5m", "31d", "30d1s", "inf", "nan", "1h1h", "5x", "abc"],
)
def test_parse_ttl_duration_invalid(raw: str):
    with pytest.raises(ValueError):
        store.parse_ttl_duration(raw)


def test_parse_ttl_duration_rejects_non_string():
    for bad in (None, True, 60):
        with pytest.raises(ValueError):
            store.parse_ttl_duration(bad)  # type: ignore[arg-type]


def test_models_strict_schema_and_roundtrip(actions_home: Path):
    conn = store.ConnectionRecord(
        name="cf-main",
        provider="cloudflare",
        account_id="acc-1",
        zone_id="zone-1",
        zone_name="example.test",
        hostname_base="mcp.example.test",
        team_domain="team.cloudflareaccess.com",
        approved_email="owner@example.test",
        credential_source=store.CredentialSource(
            kind="env", env_var="CLOUDFLARE_API_TOKEN"
        ),
        adopted_tunnel_id="tun-1",
        adopted_tunnel_name="existing-tunnel",
        capabilities={"cloudflared_version": "2026.1.0", "entitled": True},
    )
    conn_path = store.save_connection(conn)
    assert conn_path.parent == actions_home / "exposure" / "connections"
    if os.name != "nt":
        assert stat.S_IMODE(conn_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(conn_path.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE((actions_home / "exposure").stat().st_mode) == 0o700
    assert store.load_connection("cf-main") == conn
    assert store.list_connections() == [conn]

    pin = store.CapabilityPin(
        name="hello",
        kind="tool",
        contract_sha256="a" * 64,
        action_id="act-1",
    )
    profile = store.ProfileRecord(
        profile="receipts",
        connection="cf-main",
        provider="cloudflare",
        auth_mode="oauth-resource-server",
        hostname="receipts.example.test",
        endpoint="https://receipts.example.test/mcp",
        listen_host="127.0.0.1",
        listen_port=8123,
        package_name="my-package",
        package_id="pkg-1",
        capabilities=[pin],
        policy_revision="rev-1",
        binding=_sample_binding(),
        disposable=False,
        oauth_discovery=store.OAuthDiscoveryRecord(
            resource="https://receipts.example.test/mcp",
            authorization_server="https://auth.example.test",
            authorization_endpoint="https://auth.example.test/authorize",
            token_endpoint="https://auth.example.test/token",
            registration_mode="cimd",
            allowed_callbacks=["https://client.example.test/cb"],
        ),
        access=store.AccessConfigRecord(
            issuer="https://team.cloudflareaccess.com",
            audience="aud-1",
            certs_url="https://team.cloudflareaccess.com/cdn-cgi/access/certs",
            approved_email="owner@example.test",
            enrolled_subject="sub-1",
            leeway_seconds=5.0,
        ),
        oauth_resource=store.OAuthResourceServerConfig(
            issuer="https://auth.example.test",
            jwks_url="https://auth.example.test/jwks.json",
            audience="https://receipts.example.test/mcp",
            resource="https://receipts.example.test/mcp",
            authorization_servers=["https://auth.example.test"],
            required_scopes=["mcp:tools"],
            leeway_seconds=2.5,
        ),
        secret_ref=None,
        resources={
            "dns": store.ProviderResourceRecord(
                role="dns_record",
                intent_key="dns:receipts.example.test",
                remote_id="rec-1",
                owned=True,
                retired=False,
                extra={"type": "CNAME"},
            )
        },
    )
    store.save_profile(profile)
    assert store.load_profile("receipts") == profile
    assert store.list_profiles() == [profile]

    activation = store.ActivationRecord(
        activation_id="actv-1",
        profile="receipts",
        generation=1,
        phase="active",
        pid=12345,
        process_created=1700000000.5,
        listen_host="127.0.0.1",
        listen_port=8123,
        control_port=8124,
        control_secret_ref=str(actions_home / "exposure" / "secrets" / "ctrl.secret"),
        expires_at="2026-12-20T00:00:00+00:00",
        expires_epoch=1797724800.0,
        persistent=False,
        connector_pid=12346,
        connector_created=1700000001.0,
        readiness=store.ReadinessRecord(
            stage="ready",
            local_healthy_at="2026-12-19T18:00:00+00:00",
            ready_at="2026-12-19T18:00:05+00:00",
        ),
        cleanup_receipt=store.CleanupReceipt(
            local_denied_at="2026-12-19T19:00:00+00:00",
            pending_steps=[],
        ),
    )
    store.save_activation(activation)
    assert store.load_activation("receipts") == activation
    assert store.list_activations() == [activation]

    assert store.delete_activation("receipts") is True
    assert store.delete_activation("receipts") is False
    assert store.load_activation("receipts") is None

    assert store.delete_profile("receipts") is True
    assert store.delete_profile("receipts") is False
    assert store.load_profile("receipts") is None

    assert store.delete_connection("cf-main") is True
    assert store.delete_connection("cf-main") is False
    assert store.load_connection("cf-main") is None


def test_models_reject_extra_fields_and_invalid_values():
    with pytest.raises(ValidationError):
        store.CredentialSource(kind="file", env_var="FOO")
    with pytest.raises(ValidationError):
        store.CredentialSource(kind="env", path="/tmp/token")
    with pytest.raises(ValidationError):
        store.CredentialSource(kind="env", env_var="BAD-NAME")
    with pytest.raises(ValidationError):
        store.ConnectionRecord(
            name="cf-main",
            provider="cloudflare",
            extra_field="nope",  # type: ignore[call-arg]
        )
    with pytest.raises(ValidationError):
        store.ConnectionRecord(
            schema_version=2,  # type: ignore[arg-type]
            name="cf-main",
            provider="cloudflare",
        )
    with pytest.raises(ValidationError):
        store.CapabilityPin(name="hello", kind="tool", contract_sha256="not-hex")
    with pytest.raises(ValidationError):
        store.ProfileRecord(
            profile="receipts",
            connection="cf-main",
            provider="static",
            auth_mode="static-bearer",
            hostname="receipts.example.test",
            endpoint="https://receipts.example.test/mcp",
            listen_port="8123",  # type: ignore[arg-type]
            package_name="pkg",
            policy_revision="rev",
            binding=_sample_binding(),
        )
    with pytest.raises(ValidationError):
        store.AccessConfigRecord(
            issuer="https://team.example.test",
            audience="aud",
            certs_url="https://team.example.test/certs",
            approved_email="a@example.test",
            leeway_seconds=31.0,
        )


def test_list_and_load_do_not_create_dirs_when_absent(actions_home: Path):
    assert not actions_home.exists()
    assert store.list_connections() == []
    assert store.list_profiles() == []
    assert store.load_connection("missing") is None
    assert store.load_profile("missing") is None
    assert store.load_activation("missing") is None
    assert not actions_home.exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions and symlinks")
def test_store_rejects_symlinks_and_loose_permissions(
    actions_home: Path, tmp_path: Path
):
    conn = store.ConnectionRecord(name="cf-main", provider="static")
    saved = store.save_connection(conn)

    # Loose file permissions fail closed on load
    os.chmod(saved, 0o644)
    with pytest.raises(store.ExposureStoreError):
        store.load_connection("cf-main")
    os.chmod(saved, 0o600)
    assert store.load_connection("cf-main") == conn

    # Symlink replacing state file fails closed on load, save, and delete
    outside = tmp_path / "outside.json"
    outside.write_text(saved.read_text(encoding="utf-8"), encoding="utf-8")
    os.chmod(outside, 0o600)
    saved.unlink()
    saved.symlink_to(outside)
    with pytest.raises(store.ExposureStoreError):
        store.load_connection("cf-main")
    with pytest.raises(store.ExposureStoreError):
        store.save_connection(conn)
    with pytest.raises(store.ExposureStoreError):
        store.delete_connection("cf-main")


def test_private_secret_write_read_delete_and_containment(
    actions_home: Path, tmp_path: Path
):
    secret = store.generate_static_bearer_secret()
    assert StaticBearer(secret) is not None
    assert secret != store.generate_static_bearer_secret()

    path = store.write_private_secret("profile-receipts", secret)
    assert path == actions_home / "exposure" / "secrets" / "profile-receipts.secret"
    assert store.read_private_secret(path) == secret
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600

    # Invalid secret names rejected
    for bad_name in ("", "../escape", "sub/dir", "a..b", ".hidden"):
        with pytest.raises(ValueError):
            store.write_private_secret(bad_name, secret)

    # Oversized secret rejected
    with pytest.raises(ValueError):
        store.write_private_secret("too-big", "x" * 70_000)

    # Containment: deleting anything outside $ACTIONS_HOME/exposure/secrets/ is refused
    outside_file = tmp_path / "outside.secret"
    outside_file.write_text("keep-me", encoding="utf-8")
    with pytest.raises(ValueError):
        store.delete_private_secret(outside_file)
    with pytest.raises(ValueError):
        store.delete_private_secret(
            actions_home / "exposure" / "secrets" / ".." / "outside.secret"
        )
    with pytest.raises(ValueError):
        store.delete_private_secret(actions_home / "exposure" / "secrets")
    assert outside_file.exists()

    if os.name != "nt":
        # Loose permissions rejected on read
        os.chmod(path, 0o644)
        with pytest.raises(store.ExposureStoreError):
            store.read_private_secret(path)
        os.chmod(path, 0o600)

        # Symlink inside secrets dir rejected on read and delete
        link = actions_home / "exposure" / "secrets" / "link.secret"
        link.symlink_to(outside_file)
        with pytest.raises(store.ExposureStoreError):
            store.read_private_secret(link)
        with pytest.raises(store.ExposureStoreError):
            store.delete_private_secret(link)
        link.unlink()

    # Valid delete removes file and is idempotent
    assert store.delete_private_secret(path) is True
    assert not path.exists()
    assert store.delete_private_secret(path) is False


def test_redact_secret_values_recursive_and_non_mutating():
    original = {
        "token": "tok-123",
        "secret": "sec-456",
        "password": "pw-789",
        "api_key": "key-abc",
        "authorization": "Bearer super-secret",
        "cf-access-jwt-assertion": "eyJ.jwt.sig",
        "token_endpoint": "https://auth.example.test/token",
        "secret_ref": "/private/secrets/x.secret",
        "app_tokens_revoked_at": "2026-12-19T00:00:00Z",
        "credential_source": {"kind": "file", "path": "/private/cf.token"},
        "nested": [
            {"client_secret": "nested-secret", "safe": "visible"},
            {"assertions": ["jwt-1", "jwt-2"]},
        ],
    }
    redacted = store.redact_secret_values(original)
    # Original is never mutated
    assert original["token"] == "tok-123"
    assert original["nested"][0]["client_secret"] == "nested-secret"

    assert redacted["token"] == "[REDACTED]"
    assert redacted["secret"] == "[REDACTED]"
    assert redacted["password"] == "[REDACTED]"
    assert redacted["api_key"] == "[REDACTED]"
    assert redacted["authorization"] == "[REDACTED]"
    assert redacted["cf-access-jwt-assertion"] == "[REDACTED]"
    assert redacted["token_endpoint"] == "https://auth.example.test/token"
    assert redacted["secret_ref"] == "/private/secrets/x.secret"
    assert redacted["app_tokens_revoked_at"] == "2026-12-19T00:00:00Z"
    assert redacted["credential_source"] == {
        "kind": "file",
        "path": "/private/cf.token",
    }
    assert redacted["nested"][0] == {"client_secret": "[REDACTED]", "safe": "visible"}
    assert redacted["nested"][1] == {"assertions": ["[REDACTED]", "[REDACTED]"]}


def test_connection_and_profile_distinct_secret_refs_and_v1_compat(
    actions_home: Path,
):
    # ConnectionRecord supports external_connector and explicit DCR callback settings
    conn = store.ConnectionRecord(
        name="cf-shared",
        provider="cloudflare",
        account_id="acc-1",
        zone_id="zone-1",
        adopted_tunnel_id="550e8400-e29b-41d4-a716-446655440001",
        external_connector=True,
        allowed_redirect_uris=["http://127.0.0.1:45678/callback"],
        allow_any_on_loopback=True,
    )
    store.save_connection(conn)
    loaded_conn = store.load_connection("cf-shared")
    assert loaded_conn == conn
    assert loaded_conn is not None
    assert loaded_conn.external_connector is True
    assert loaded_conn.allowed_redirect_uris == ["http://127.0.0.1:45678/callback"]
    assert loaded_conn.allow_any_on_loopback is True

    # Schema-v1 JSON without new fields still validates with safe defaults
    v1_conn = store.ConnectionRecord.model_validate(
        {"schema_version": 1, "name": "legacy-cf", "provider": "cloudflare"}
    )
    assert v1_conn.external_connector is False
    assert v1_conn.allowed_redirect_uris == []
    assert v1_conn.allow_any_on_loopback is False

    def _make_profile(**overrides: object) -> store.ProfileRecord:
        payload: dict[str, object] = {
            "profile": "demo",
            "connection": "cf-shared",
            "hostname": "demo.example.test",
            "endpoint": "https://demo.example.test/mcp",
            "listen_port": 8123,
            "package_name": "pkg",
            "policy_revision": "rev-1",
            "binding": _sample_binding("demo"),
            **overrides,
        }
        return store.ProfileRecord.model_validate(payload)

    # Cloudflare + static-bearer with distinct refs keeps them strictly separate
    cf_both = _make_profile(
        provider="cloudflare",
        auth_mode="static-bearer",
        bearer_secret_ref="/secrets/bearer.secret",
        connector_secret_ref="/secrets/connector.secret",
        secret_ref="/secrets/legacy.secret",
        external_connector=False,
    )
    assert cf_both.effective_bearer_secret_ref == "/secrets/bearer.secret"
    assert cf_both.effective_connector_secret_ref == "/secrets/connector.secret"
    assert cf_both.all_secret_refs() == [
        "/secrets/bearer.secret",
        "/secrets/connector.secret",
        "/secrets/legacy.secret",
    ]

    # CRITICAL (C1): Cloudflare profile with ONLY legacy secret_ref MUST NEVER
    # return a Cloudflare connector token as a static bearer secret!
    cf_access_legacy = _make_profile(
        provider="cloudflare",
        auth_mode="cloudflare-access",
        secret_ref="/secrets/cf-connector.secret",
    )
    assert cf_access_legacy.effective_bearer_secret_ref is None
    assert (
        cf_access_legacy.effective_connector_secret_ref
        == "/secrets/cf-connector.secret"
    )
    assert cf_access_legacy.all_secret_refs() == ["/secrets/cf-connector.secret"]

    cf_static_legacy_ambiguous = _make_profile(
        provider="cloudflare",
        auth_mode="static-bearer",
        secret_ref="/secrets/ambiguous.secret",
    )
    assert cf_static_legacy_ambiguous.effective_bearer_secret_ref is None
    assert cf_static_legacy_ambiguous.effective_connector_secret_ref is None
    assert cf_static_legacy_ambiguous.all_secret_refs() == ["/secrets/ambiguous.secret"]

    # Static provider + static-bearer falls back to legacy secret_ref for bearer only
    static_legacy = _make_profile(
        provider="static",
        auth_mode="static-bearer",
        secret_ref="/secrets/static-bearer.secret",
    )
    assert static_legacy.effective_bearer_secret_ref == "/secrets/static-bearer.secret"
    assert static_legacy.effective_connector_secret_ref is None
    assert static_legacy.all_secret_refs() == ["/secrets/static-bearer.secret"]

    # Deduplication in all_secret_refs
    dup_refs = _make_profile(
        provider="cloudflare",
        auth_mode="cloudflare-access",
        connector_secret_ref="/secrets/same.secret",
        secret_ref="/secrets/same.secret",
        external_connector=True,
    )
    assert dup_refs.external_connector is True
    assert dup_refs.all_secret_refs() == ["/secrets/same.secret"]


def test_private_roots_rejects_saved_connection_token_file_inside_package_root(
    actions_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from actions.server._errors_action_server import ActionServerValidationError
    from actions.server.package.private_paths import private_roots

    monkeypatch.setenv("ROBOTS_HOME", str(tmp_path / "robots-home"))
    pkg_root = tmp_path / "my-package"
    pkg_root.mkdir()
    secret_inside_pkg = pkg_root / "cf-api.token"
    secret_inside_pkg.write_text("cf-secret-token", encoding="utf-8")
    outside_secret = tmp_path / "outside-cf.token"
    outside_secret.write_text("cf-secret-token", encoding="utf-8")

    # Connection pointing outside package root is allowed
    store.save_connection(
        store.ConnectionRecord(
            name="cf-safe",
            provider="cloudflare",
            credential_source=store.CredentialSource(
                kind="file", path=str(outside_secret)
            ),
        )
    )
    # Corrupt JSON file in connections dir is safely ignored
    corrupt = actions_home / "exposure" / "connections" / "corrupt.json"
    corrupt.write_text("{not valid json", encoding="utf-8")
    assert private_roots(pkg_root) == set()

    # Connection pointing INSIDE package root MUST be rejected before packaging
    store.save_connection(
        store.ConnectionRecord(
            name="cf-leaky",
            provider="cloudflare",
            credential_source=store.CredentialSource(
                kind="file", path=str(secret_inside_pkg)
            ),
        )
    )
    with pytest.raises(ActionServerValidationError, match="cf-leaky"):
        private_roots(pkg_root)

    # Removing the offending connection makes package root clean again
    store.delete_connection("cf-leaky")
    assert private_roots(pkg_root) == set()


def test_transport_credential_filter_redacts_cf_access_jwt_assertion():
    import logging

    from actions.server._robo_utils.log_formatter import TransportCredentialFilter

    filt = TransportCredentialFilter()
    for header_name in (
        "cf-access-jwt-assertion",
        "CF-Access-Jwt-Assertion",
        "Cf-Access-Jwt-Assertion",
    ):
        record = logging.LogRecord(
            name="uvicorn.error",
            level=logging.DEBUG,
            pathname=__file__,
            lineno=1,
            msg="< %s: %s\nHost: mcp.example.test",
            args=(header_name, "eyJhbGciOiJSUzI1NiJ9.secret-payload.signature"),
            exc_info=None,
        )
        assert filt.filter(record) is True
        rendered = record.getMessage()
        assert f"{header_name}: <redacted>" in rendered
        assert "secret-payload" not in rendered
        assert "Host: mcp.example.test" in rendered


def test_executor_cloud_callback_is_exact():
    from actions.server._exposure_store import DEFAULT_OAUTH_CALLBACKS

    assert "https://executor.sh/api/oauth/callback" in DEFAULT_OAUTH_CALLBACKS


@pytest.mark.parametrize(
    "winerror,transient", [(5, True), (32, True), (5, False), (None, False)]
)
def test_activation_replace_contention(actions_home, monkeypatch, winerror, transient):
    record = store.ActivationRecord(
        activation_id="lease",
        profile="shortlease",
        generation=1,
        phase="active",
        listen_port=8123,
    )
    target = store.save_activation(record)
    original = target.read_bytes()
    replace = os.replace
    attempts = []

    def busy(src, dst):
        if dst == target:
            attempts.append(src)
            assert target.read_bytes() == original
            if not transient or len(attempts) < 3:
                error = PermissionError("busy")
                if winerror is not None:
                    setattr(error, "winerror", winerror)
                raise error
        return replace(src, dst)

    monkeypatch.setattr(os, "replace", busy)
    record.phase = "inactive"
    if transient:
        store.save_activation(record)
        assert store.load_activation(record.profile) == record
        assert len(attempts) == 3
    else:
        with pytest.raises(PermissionError):
            store.save_activation(record)
        assert target.read_bytes() == original
        if winerror is None:
            assert len(attempts) == 1
        else:
            assert 1 < len(attempts) <= 6
    assert len(set(attempts)) == 1
    assert not Path(attempts[0]).exists()
