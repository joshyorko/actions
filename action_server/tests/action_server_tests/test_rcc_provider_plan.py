import pytest

from actions.server._rcc_provider_plan import validate_provider_plan


def test_provider_shorthand_normalizes_rattler_and_pip_layers():
    plan = {
        "spec-version": "v2",
        "dependencies": "rcc-provider-plan-v1",
        "rcc": {
            "schema-version": 1,
            "package-managers": {"conda": "rattler", "pypi": "pip"},
            "channels": ["approved-default"],
            "dependencies": {
                "conda-forge": ["python=3.12.15", "zlib=1.3.2"],
                "pypi": ["Actions_Core==1.1.0"],
            },
        },
    }

    requirements = validate_provider_plan(plan)

    assert {
        "kind": "python-version",
        "name": "python",
        "constraint": "==3.12.15",
        "provider": "rattler",
        "channels": ["approved-default"],
    } in requirements
    assert {
        "kind": "python-package",
        "name": "actions-core",
        "constraint": "==1.1.0",
        "provider": "pip",
    } in requirements
    plan["rcc"]["dependencies"]["pypi"].append("actions.core==1.1.0")
    with pytest.raises(ValueError, match="duplicate package pins"):
        validate_provider_plan(plan)


def test_pypi_pin_identity_is_shared_between_installers():
    plan = {
        "spec-version": "v2",
        "dependencies": "rcc-provider-plan-v1",
        "rcc": {
            "schema-version": 1,
            "layers": [
                {"provider": "uv-runtime", "packages": ["python=3.12.15"]},
                {"provider": "pip", "packages": ["example_package==1.0"]},
                {"provider": "uv", "packages": ["example.package==2.0"]},
            ],
        },
    }
    with pytest.raises(ValueError, match="duplicate package pins"):
        validate_provider_plan(plan)


@pytest.mark.parametrize("pypi_provider", ["pip", "uv"])
def test_provider_pypi_pins_do_not_own_python(pypi_provider):
    owner = {
        "provider": "rattler",
        "channels": ["conda-forge"],
        "packages": ["python=3.12.15", "zlib=1.3.2"],
    }
    pypi = {
        "provider": pypi_provider,
        "packages": ["python-dateutil==2.9.0.post0", "python==1.0.0"],
    }
    plan = {
        "spec-version": "v2",
        "dependencies": "rcc-provider-plan-v1",
        "rcc": {"schema-version": 1, "layers": [owner, pypi]},
    }
    requirements = validate_provider_plan(plan)
    assert [item for item in requirements if item["kind"] == "python-version"] == [
        {
            "kind": "python-version",
            "name": "python",
            "constraint": "==3.12.15",
            "provider": "rattler",
            "channels": ["conda-forge"],
        }
    ]
    assert any(item["constraint"] == "==2.9.0.post0" for item in requirements)
    owner["packages"] = ["zlib=1.3.2"]
    with pytest.raises(ValueError, match="first layer must pin a Python version"):
        validate_provider_plan(plan)


@pytest.mark.parametrize("pin", ["demo>=1.2", "demo==1.*", "demo==not-a-version"])
def test_provider_plan_rejects_non_exact_pypi_pins(pin):
    plan = {
        "spec-version": "v2",
        "dependencies": "rcc-provider-plan-v1",
        "rcc": {
            "schema-version": 1,
            "layers": [
                {"provider": "uv-runtime", "packages": ["python=3.12.15"]},
                {"provider": "pip", "packages": [pin]},
            ],
        },
    }
    with pytest.raises(ValueError, match="exact name==version"):
        validate_provider_plan(plan)


@pytest.mark.parametrize(
    "layer,error",
    [
        ({"provider": "conda", "packages": ["python=3.12.15"]}, "unsupported provider"),
        (
            {
                "provider": "rattler",
                "channels": ["https://channel.invalid"],
                "packages": ["python=3.12.15"],
            },
            "named operator-configured aliases",
        ),
        (
            {
                "provider": "rattler",
                "channels": ["approved-default"],
                "packages": ["python"],
            },
            "exact name=version pins",
        ),
    ],
)
def test_invalid_provider_layers_fail_before_rcc_execution(layer, error):
    package = {
        "spec-version": "v2",
        "dependencies": "rcc-provider-plan-v1",
        "rcc": {"schema-version": 1, "layers": [layer]},
    }

    with pytest.raises(ValueError, match=error):
        validate_provider_plan(package)


def test_rattler_native_tool_pin_requires_protocol_1():
    package = {
        "spec-version": "v2",
        "dependencies": "rcc-provider-plan-v1",
        "rcc": {
            "schema-version": 1,
            "layers": [
                {
                    "provider": "rattler",
                    "channels": ["local"],
                    "packages": ["python=3.12.15"],
                    "native-tool-pin": {
                        "version": "1.0.0",
                        "target": "linux_amd64",
                        "sha256": "a" * 64,
                    },
                }
            ],
        },
    }

    with pytest.raises(ValueError, match="protocol 1"):
        validate_provider_plan(package)


def test_shorthand_requires_the_owner_manager():
    package = {
        "spec-version": "v2",
        "dependencies": "rcc-provider-plan-v1",
        "rcc": {
            "schema-version": 1,
            "package-managers": {"pypi": "uv-runtime"},
            "dependencies": {"pypi": ["python=3.12.15"]},
        },
    }
    with pytest.raises(ValueError, match="requires a Conda manager"):
        validate_provider_plan(package)


def test_uv_layer_version_must_match_inherited_runtime_lock():
    downstream = {
        "provider": "uv",
        "version": "0.9.25",
        "packages": ["python-dateutil==1!2.9.0.post0"],
    }
    package = {
        "spec-version": "v2",
        "dependencies": "rcc-provider-plan-v1",
        "rcc": {
            "schema-version": 1,
            "layers": [
                {
                    "provider": "uv-runtime",
                    "packages": ["python=3.12.15"],
                    "tool-lock": {
                        "version": "0.9.26",
                        "target": "x86_64-unknown-linux-gnu",
                        "archiveSHA256": "a" * 64,
                        "binarySHA256": "b" * 64,
                    },
                },
                downstream,
            ],
        },
    }
    with pytest.raises(ValueError, match="pin conflict"):
        validate_provider_plan(package)
    downstream["version"] = "0.9.26"
    assert any(
        item["constraint"] == "==1!2.9.0.post0"
        for item in validate_provider_plan(package)
    )
    package["rcc"]["layers"][0]["tool-lock"]["target"] = "linux_amd64"
    with pytest.raises(ValueError, match="UV tool-lock has an invalid"):
        validate_provider_plan(package)


@pytest.mark.parametrize(
    ("version", "protocol", "target", "error"),
    [
        ("1", "", "linux_amd64", "valid version"),
        ("1.2.3", "1", "linux_amd64", "does not support a protocol pin"),
        ("1.2.3", "", "linux_x64", "valid version, target"),
    ],
)
def test_micromamba_native_pin_requires_rcc_version_and_empty_protocol(
    version, protocol, target, error
):
    pin = {
        "version": version,
        "protocol": protocol,
        "target": target,
        "sha256": "a" * 64,
    }
    plan = {
        "spec-version": "v2",
        "dependencies": "rcc-provider-plan-v1",
        "rcc": {
            "schema-version": 1,
            "layers": [
                {
                    "provider": "micromamba",
                    "channels": ["conda-forge"],
                    "packages": ["python=3.12.15"],
                    "native-tool-pin": pin,
                }
            ],
        },
    }
    with pytest.raises(ValueError, match=error):
        validate_provider_plan(plan)
    pin.update(version="1.2.3", protocol="", target="linux_amd64")
    assert validate_provider_plan(plan)


@pytest.mark.parametrize("template", ["uv-native", "rattler-uv"])
def test_embedded_provider_template_passes_package_metadata_preflight(template):
    from pathlib import Path

    from actions.server._common.package_deps.analyzer import (
        PackageYamlAnalyzer as CommonAnalyzer,
    )
    from actions.server.package._package_metadata import (
        create_dummy_conda_cloud,
        create_dummy_pypi_cloud,
    )
    from actions.server.vendored_deps.package_deps.analyzer import (
        PackageYamlAnalyzer as VendoredAnalyzer,
    )

    repo = Path(__file__).resolve().parents[3]
    path = repo / "templates" / template / "package.yaml"
    contents = path.read_text(encoding="utf-8").replace(
        "actions-core==1.1.0", "actions-core==1.1.0, python-dateutil==1!2.9.0.post0"
    )
    for analyzer in (CommonAnalyzer, VendoredAnalyzer):
        issues = analyzer(
            contents,
            str(path),
            create_dummy_conda_cloud(),
            create_dummy_pypi_cloud(),
        ).iter_package_yaml_issues()
        assert not [issue for issue in issues if issue["severity"] == 1]
