"""Contract tests for the independent actions-robot-utils PyPI release workflow."""

from __future__ import annotations

import importlib.util
import zipfile
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/robot_utils_release.yml"
DEPENDABOT = ROOT / ".github/dependabot.yml"
CLEAN_WHEEL_SCRIPT = ROOT / "robot-utils/scripts/verify_clean_wheel.py"


def _load_clean_wheel():
    spec = importlib.util.spec_from_file_location("robot_utils_clean_wheel", CLEAN_WHEEL_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_robot_utils_release_workflow_verifies_artifacts_and_gates_publish():
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    triggers = workflow[True]

    assert "robot-utils/**" in triggers["pull_request"]["paths"]
    assert ".github/workflows/robot_utils_release.yml" in triggers["pull_request"]["paths"]
    assert triggers["push"]["tags"] == ["actions-robot-utils-*"]
    assert "paths" not in triggers["push"]
    assert workflow["permissions"] == {"contents": "read"}

    verify_steps = workflow["jobs"]["verify"]["steps"]
    verify_runs = "\n".join(step.get("run", "") for step in verify_steps)
    assert "poetry sync --no-interaction --extras work-items" in verify_runs
    assert "poetry run ruff check src tests scripts" in verify_runs
    assert "poetry run mypy" in verify_runs
    assert "poetry run pytest tests" in verify_runs
    assert "poetry build" in verify_runs
    assert "actions-robot-utils-manifest.sha256" in verify_runs
    assert "twine check --strict dist/*.whl dist/*.tar.gz" in verify_runs
    assert "python scripts/verify_clean_wheel.py" in verify_runs
    assert any(
        step.get("uses", "").startswith("actions/upload-artifact@")
        and step.get("with", {}).get("name") == "actions-robot-utils-dist"
        for step in verify_steps
    )

    publish = workflow["jobs"]["publish"]
    assert publish["needs"] == "verify"
    assert publish["if"] == "startsWith(github.ref, 'refs/tags/actions-robot-utils-')"
    assert publish["environment"] == "pypi"
    assert publish["permissions"] == {"contents": "read"}
    publish_steps = publish["steps"]
    publish_runs = "\n".join(step.get("run", "") for step in publish_steps)
    assert "git merge-base --is-ancestor \"$GITHUB_SHA\" origin/community" in publish_runs
    assert "sha256sum -c actions-robot-utils-manifest.sha256" in publish_runs
    assert "PYPI_TOKEN_ACTIONS_ROBOT_UTILS" in publish_runs
    publish_step = next(
        step for step in publish_steps if "poetry publish --no-interaction" in step.get("run", "")
    )
    expected_token_expr = (
        "${{ secrets.PYPI_TOKEN_ACTIONS_ROBOT_UTILS != '' "
        "&& secrets.PYPI_TOKEN_ACTIONS_ROBOT_UTILS "
        "|| (github.ref == 'refs/tags/actions-robot-utils-0.1.0' "
        "&& secrets.PYPI_TOKEN_ACTIONS_WORK_ITEMS || '') }}"
    )
    assert publish_step["env"]["POETRY_PYPI_TOKEN_PYPI"] == expected_token_expr


def test_robot_utils_publish_token_fallback_is_restricted_to_0_1_0():
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    publish_steps = workflow["jobs"]["publish"]["steps"]
    publish_step = next(
        step for step in publish_steps if "poetry publish --no-interaction" in step.get("run", "")
    )
    expr = publish_step["env"]["POETRY_PYPI_TOKEN_PYPI"]
    assert "github.ref == 'refs/tags/actions-robot-utils-0.1.0'" in expr

    def resolve_token(github_ref: str, robot_token: str, work_items_token: str) -> str:
        # Mirror GitHub Actions short-circuit semantics for the pinned expression.
        return (
            robot_token
            if robot_token != ""
            else (
                work_items_token
                if github_ref == "refs/tags/actions-robot-utils-0.1.0" and work_items_token
                else ""
            )
        )

    assert resolve_token("refs/tags/actions-robot-utils-0.1.0", "dedicated", "wi") == "dedicated"
    assert resolve_token("refs/tags/actions-robot-utils-0.1.0", "", "wi") == "wi"
    assert resolve_token("refs/tags/actions-robot-utils-0.2.0", "dedicated", "wi") == "dedicated"
    assert resolve_token("refs/tags/actions-robot-utils-0.2.0", "", "wi") == ""


def test_dependabot_covers_robot_utils_pip_ecosystem():
    config = yaml.safe_load(DEPENDABOT.read_text(encoding="utf-8"))
    pip_entry = next(u for u in config["updates"] if u["package-ecosystem"] == "pip")
    assert "robot-utils" in pip_entry["directories"]


def test_clean_wheel_inspector_rejects_root_actions_init_and_wrong_metadata(tmp_path: Path):
    checker = _load_clean_wheel()

    bad_namespace = tmp_path / "actions_robot_utils-0.1.0-py3-none-any.whl"
    with zipfile.ZipFile(bad_namespace, "w") as archive:
        archive.writestr("actions/__init__.py", "")
        archive.writestr("actions/robot_utils/__init__.py", "")
        archive.writestr(
            "actions_robot_utils-0.1.0.dist-info/METADATA",
            "Metadata-Version: 2.1\nName: actions-robot-utils\nVersion: 0.1.0\n",
        )
    with pytest.raises(ValueError, match="root actions/__init__.py"):
        checker.inspect_wheel(bad_namespace)

    wrong_name = tmp_path / "wrong-0.1.0-py3-none-any.whl"
    with zipfile.ZipFile(wrong_name, "w") as archive:
        archive.writestr("actions/robot_utils/__init__.py", "")
        archive.writestr(
            "wrong-0.1.0.dist-info/METADATA",
            "Metadata-Version: 2.1\nName: actions-core\nVersion: 0.1.0\n",
        )
    with pytest.raises(ValueError, match="actions-robot-utils wheel metadata"):
        checker.inspect_wheel(wrong_name)

    good = tmp_path / "good-0.1.0-py3-none-any.whl"
    with zipfile.ZipFile(good, "w") as archive:
        archive.writestr("actions/robot_utils/__init__.py", "")
        archive.writestr(
            "actions_robot_utils-0.1.0.dist-info/METADATA",
            "Metadata-Version: 2.1\nName: actions-robot-utils\nVersion: 0.1.0\n",
        )
    assert checker.inspect_wheel(good) == "0.1.0"
