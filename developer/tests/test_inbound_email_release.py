"""The inbox SDK ships independently of the Runtime distribution."""

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


def test_inbound_email_release_provenance_and_permissions():
    workflow = yaml.safe_load((ROOT / ".github/workflows/inbound_email_release.yml").read_text())
    events = workflow.get("on", workflow.get(True))
    assert events["push"]["tags"] == ["actions-inbound-email-*"]
    assert "inbound-email/**" in events["pull_request"]["paths"]
    assert workflow["permissions"] == {"contents": "read"}
    verify = workflow["jobs"]["verify"]
    assert "environment" not in verify
    commands = "\n".join(step.get("run", "") for step in verify["steps"])
    assert "git merge-base --is-ancestor" in commands
    assert "actions-inbound-email-$version" in commands
    assert "twine check --strict" in commands
    assert "-I examples/offline.py" in commands
    assert "secrets." not in str(workflow)
    publish = workflow["jobs"]["publish"]
    assert publish["needs"] == "verify"
    assert "github.event_name == 'push'" in publish["if"]
    assert "github.repository == 'joshyorko/actions'" in publish["if"]
    assert publish["permissions"] == {"id-token": "write"}
    assert publish["environment"] == "pypi"
    steps = publish["steps"]
    assert steps[0]["uses"].startswith("actions/download-artifact@")
    assert steps[0]["with"]["name"] == verify["steps"][-1]["with"]["name"]
    assert "sha256sum --check --strict" in steps[1]["run"]
    assert steps[2]["uses"].startswith("pypa/gh-action-pypi-publish@")
    assert len(steps) == 3 and all("checkout" not in str(step) for step in steps)


def test_dependency_inventory_tracks_the_standalone_package():
    dependabot = yaml.safe_load((ROOT / ".github/dependabot.yml").read_text())
    python = next(v for v in dependabot["updates"] if v["package-ecosystem"] == "pip")
    assert "inbound-email" in python["directories"]
    generator = (ROOT / ".github/workflows/_gen_workflows.py").read_text()
    assert '"actions-inbound-email": "inbound-email"' in generator
