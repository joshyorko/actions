"""Release inventory rejects mixed, stale and namespace-shadowing artifacts."""

import runpy
import zipfile
from pathlib import Path

import pytest

verify = runpy.run_path(str(Path(__file__).parents[1] / "scripts/verify_release.py"))["verify"]


def test_release_refuses_extra_or_misnamed_distributions(tmp_path):
    (tmp_path / "other.whl").touch()
    with pytest.raises(ValueError, match="inventory"):
        verify(tmp_path, "0.1.0")
    with pytest.raises(ValueError, match="stable"):
        verify(tmp_path, "latest")


def test_release_refuses_namespace_shadowing(tmp_path):
    with zipfile.ZipFile(tmp_path / "actions_inbound_email-0.1.0-py3-none-any.whl", "w") as wheel:
        wheel.writestr("actions/__init__.py", b"")
    (tmp_path / "actions_inbound_email-0.1.0.tar.gz").touch()
    with pytest.raises(ValueError, match="wheel members"):
        verify(tmp_path, "0.1.0")
