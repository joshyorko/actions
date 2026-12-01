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
                "pypi": ["actions-core==1.1.0"],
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
    for analyzer in (CommonAnalyzer, VendoredAnalyzer):
        issues = analyzer(
            path.read_text(encoding="utf-8"),
            str(path),
            create_dummy_conda_cloud(),
            create_dummy_pypi_cloud(),
        ).iter_package_yaml_issues()
        assert not [issue for issue in issues if issue["severity"] == 1]
