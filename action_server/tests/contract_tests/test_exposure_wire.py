import json
from pathlib import Path

import pytest
from contract_tests import exposure_wire_fixture as wire
from jsonschema import Draft202012Validator

ROOT = Path(__file__).parent
subset = json.loads((ROOT / "fixtures/cloudflare_wire_subset_v1.json").read_text())


def test_pinned_schema_exposes_ingress_catchall_contradiction():
    rule = subset["schemas"]["tunnel_ingressRule"]
    schema = Draft202012Validator(rule)
    schema.validate(
        {
            "hostname": "runtime.example.test",
            "path": "^/mcp$",
            "service": "http://127.0.0.1:8912",
        }
    )
    schema.validate({"hostname": "runtime.example.test", "service": "http_status:404"})
    assert not schema.is_valid({"service": "http_status:404"})
    with pytest.raises(wire.WireUnproven, match="catch-all"):
        wire.check_ingress(
            [
                {
                    "hostname": "runtime.example.test",
                    "path": "^/mcp$",
                    "service": "http://127.0.0.1:8912",
                },
                {"service": "http_status:404"},
            ],
            "runtime.example.test",
            "^/mcp$",
            "http://127.0.0.1:8912",
        )


@pytest.mark.parametrize(
    "change", ["host", "path", "origin", "wrong_404", "extra_route", "early_404"]
)
def test_ingress_wrong_host_path_target_or_404_is_denied(change):
    route = {
        "hostname": "runtime.example.test",
        "path": "^/mcp$",
        "service": "http://127.0.0.1:8912",
    }
    terminal = {"service": "http_status:404"}
    routes = [route, terminal]
    if change == "host":
        route["hostname"] = "other.example.test"
    if change == "path":
        route["path"] = ".*"
    if change == "origin":
        route["service"] = "http://127.0.0.1:9999"
    if change == "wrong_404":
        terminal["service"] = "http_status:200"
    if change == "extra_route":
        routes.insert(1, {"service": "http://other"})
    if change == "early_404":
        routes.reverse()
    with pytest.raises(wire.WireDenied):
        wire.check_ingress(
            routes, "runtime.example.test", "^/mcp$", "http://127.0.0.1:8912"
        )


def expected():
    return {
        "endpoint": "https://runtime.example.test/mcp",
        "resource": "https://resource.example.test/api",
        "authorization_server": "https://oauth.example.test",
        "authorization_endpoint": "https://oauth.example.test/authorize",
        "token_endpoint": "https://oauth.example.test/token",
        "assertion_issuer": "https://team.example.test",
        "audience": "synthetic-aud",
    }


def actual():
    return {
        "endpoint": "https://runtime.example.test/mcp",
        "resource_metadata": {
            "resource": "https://resource.example.test/api",
            "authorization_servers": ["https://oauth.example.test"],
        },
        "authorization_metadata": {
            "issuer": "https://oauth.example.test",
            "authorization_endpoint": "https://oauth.example.test/authorize",
            "token_endpoint": "https://oauth.example.test/token",
        },
        "assertion_issuer": "https://team.example.test",
        "app": {"aud": "synthetic-aud"},
    }


def test_discovery_keeps_independent_identifiers():
    wire.check_discovery(actual(), expected())
    same = expected()
    same["resource"] = same["endpoint"]
    evidence = actual()
    evidence["resource_metadata"]["resource"] = same["resource"]
    wire.check_discovery(evidence, same)


@pytest.mark.parametrize(
    "change",
    [
        "endpoint",
        "resource",
        "as_issuer",
        "assertion_issuer",
        "aud",
        "authorization_servers",
        "unsafe_token_endpoint",
    ],
)
def test_discovery_rejects_wrong_binding(change):
    data = actual()
    if change == "endpoint":
        data["endpoint"] = "https://evil.example.test/mcp"
    if change == "resource":
        data["resource_metadata"]["resource"] = data["endpoint"]
    if change == "as_issuer":
        data["authorization_metadata"]["issuer"] = "https://evil.example.test"
    if change == "assertion_issuer":
        data["assertion_issuer"] = "https://oauth.example.test"
    if change == "aud":
        data["app"]["aud"] = "other"
    if change == "authorization_servers":
        data["resource_metadata"]["authorization_servers"] = [
            "https://oauth.example.test",
            "https://other.example.test",
        ]
    if change == "unsafe_token_endpoint":
        data["authorization_metadata"][
            "token_endpoint"
        ] = "http://169.254.169.254/token"
    with pytest.raises(wire.WireDenied):
        wire.check_discovery(data, expected())


def test_effective_grants_and_entitlement_are_independent_of_selectable_groups():
    groups = [
        {
            "id": "group-1",
            "name": "Example Write",
            "is_selectable": True,
            "scopes": ["com.cloudflare.api.account"],
        }
    ]
    wire.check_preflight(
        groups,
        [("Example Write", "com.cloudflare.api.account")],
        {"Example Write": "granted"},
        "supported",
    )
    for grants, entitlement in [
        ({}, "supported"),
        ({"Example Write": "denied"}, "supported"),
        ({"Example Write": "granted"}, "unknown"),
        ({"Example Write": "granted"}, "not-supported"),
    ]:
        with pytest.raises(wire.WireDenied):
            wire.check_preflight(
                groups,
                [("Example Write", "com.cloudflare.api.account")],
                grants,
                entitlement,
            )
    with pytest.raises(wire.WireDenied):
        wire.check_preflight(
            groups * 2,
            [("Example Write", "com.cloudflare.api.account")],
            {"Example Write": "granted"},
            "supported",
        )


@pytest.mark.parametrize(
    "candidate",
    [
        "http://localhost:1234/callback",
        "http://127.0.0.1:1234/callback",
        "https://client.example.test/callback",
        "com.example.app:/oauth/callback",
    ],
)
def test_callbacks_are_exact_and_do_not_enable_broad_loopback(candidate):
    config = {
        "enabled": True,
        "dynamic_client_registration": {
            "enabled": True,
            "allow_any_on_localhost": False,
            "allow_any_on_loopback": False,
            "allowed_uris": [candidate],
        },
    }
    Draft202012Validator(subset["schemas"]["access_oauth_configuration"]).validate(
        config
    )
    wire.check_callback(config, candidate, [candidate])
    with pytest.raises(wire.WireDenied):
        wire.check_callback(config, candidate + "-other", [candidate])
    for field in ("allow_any_on_localhost", "allow_any_on_loopback"):
        config["dynamic_client_registration"][field] = True
        with pytest.raises(wire.WireDenied):
            wire.check_callback(config, candidate, [candidate])
        config["dynamic_client_registration"][field] = False


def test_permission_schema_is_not_effective_grant_proof():
    schema = Draft202012Validator(subset["schemas"]["permission_group_item"])
    selectable = {
        "id": "group-1",
        "name": "Example Write",
        "is_selectable": True,
        "scopes": ["com.cloudflare.api.account"],
    }
    schema.validate(selectable)
    assert schema.is_valid({})  # Selected upstream fields have no required list.
    with pytest.raises(wire.WireDenied):
        wire.check_preflight(
            [selectable],
            [("Example Write", "com.cloudflare.api.account")],
            {},
            "supported",
        )
    assert subset["source"]["commit"] == "135328df767e370722a4e3d2d1440b3b77368797"
    assert subset["source"]["git_blob"] == "fc9c54489f10e93db83d2f8776fc794ca94d93fb"


def test_local_callback_policy_is_stricter_than_upstream_type_schema():
    callback = "http://127.0.0.1:1234/callback"
    omitted = {
        "enabled": True,
        "dynamic_client_registration": {"enabled": True, "allowed_uris": [callback]},
    }
    Draft202012Validator(subset["schemas"]["access_oauth_configuration"]).validate(
        omitted
    )
    with pytest.raises(wire.WireDenied):
        wire.check_callback(omitted, callback, [callback])
    broadened = {
        "enabled": True,
        "dynamic_client_registration": {
            "enabled": True,
            "allow_any_on_localhost": False,
            "allow_any_on_loopback": False,
            "allowed_uris": [callback, "http://127.0.0.1:9999/callback"],
        },
    }
    with pytest.raises(wire.WireDenied):
        wire.check_callback(broadened, callback, [callback])
    wildcard = "https://client.example.test/*"
    broadened["dynamic_client_registration"]["allowed_uris"] = [wildcard]
    with pytest.raises(wire.WireDenied):
        wire.check_callback(broadened, wildcard, [wildcard])


def test_pinned_wire_facts_do_not_claim_entitlement():
    assert subset["facts"]["ingress_service_http_status_example"] == "http_status:404"
    assert subset["facts"]["managed_oauth_beta"] is True
    assert subset["facts"]["self_hosted_required"] == ["type", "domain"]
    assert subset["facts"]["tunnel_config_src_enum"] == ["local", "cloudflare"]
    assert subset["facts"]["account_permission_group_security"] == [{"api_token": []}]
