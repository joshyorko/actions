"""Installed Chromium must be discoverable after the Runtime changes HOME."""
from pathlib import Path

import yaml


def test_native_history_and_installer_share_the_same_browser_cache():
    workflow = (
        Path(__file__).resolve().parents[3]
        / ".github/workflows/frontend-build-unauthenticated.yml"
    )
    steps = yaml.safe_load(workflow.read_text(encoding="utf-8"))["jobs"][
        "build-external"
    ]["steps"]
    install = next(
        i
        for i, step in enumerate(steps)
        if "npx playwright install chromium" in step.get("run", "")
    )
    history = next(
        i
        for i, step in enumerate(steps)
        if "scripts/verify_native_history.py" in step.get("run", "")
    )
    assert install < history
    assert any(
        "PLAYWRIGHT_BROWSERS_PATH=" in step.get("run", "")
        and "RUNNER_TEMP" in step["run"]
        and "GITHUB_ENV" in step["run"]
        for step in steps[:install]
    )
