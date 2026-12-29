import hashlib
import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
PUBLISHER = ROOT / "action_server" / "scripts" / "publish_verified_runtime.py"
FLOOR_VERIFIER = (
    ROOT / "action_server" / "scripts" / "verify_published_runtime_floor.py"
)
BASELINE_REF = os.environ.get("RUNTIME_RELEASE_TEST_BASELINE")


def repository_text(relative_path):
    if BASELINE_REF:
        try:
            return subprocess.run(
                ["git", "show", f"{BASELINE_REF}:{relative_path}"],
                check=True,
                capture_output=True,
                text=True,
                cwd=ROOT,
            ).stdout
        except subprocess.CalledProcessError:
            return ""
    return (ROOT / relative_path).read_text()


def load_publisher():
    spec = importlib.util.spec_from_file_location("publish_verified_runtime", PUBLISHER)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_floor_verifier():
    spec = importlib.util.spec_from_file_location(
        "verify_published_runtime_floor", FLOOR_VERIFIER
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_workflow_generator():
    path = WORKFLOWS / "_gen_workflows.py"
    spec = importlib.util.spec_from_file_location("workflow_generator", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def create_runtime_release_git_repo(tmp_path):
    repository = tmp_path / "repo"
    repository.mkdir()
    remote = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--quiet"], cwd=repository, check=True)
    subprocess.run(
        ["git", "checkout", "--quiet", "-b", "community"],
        cwd=repository,
        check=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Release pipeline test"],
        cwd=repository,
        check=True,
    )
    subprocess.run(
        ["git", "config", "user.email", "release-pipeline@example.invalid"],
        cwd=repository,
        check=True,
    )

    (repository / "base.txt").write_text("release source\n")
    subprocess.run(["git", "add", "base.txt"], cwd=repository, check=True)
    subprocess.run(
        ["git", "commit", "--quiet", "-m", "release source"],
        cwd=repository,
        check=True,
    )
    tag_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repository,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    tag = "actions-runtime-1.0.1"
    subprocess.run(
        ["git", "tag", "-a", tag, "-m", "Runtime 1.0.1", tag_sha],
        cwd=repository,
        check=True,
    )

    (repository / "advanced.txt").write_text("later community commit\n")
    subprocess.run(["git", "add", "advanced.txt"], cwd=repository, check=True)
    subprocess.run(
        ["git", "commit", "--quiet", "-m", "advance community"],
        cwd=repository,
        check=True,
    )
    community_tip = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repository,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    subprocess.run(
        ["git", "clone", "--quiet", "--bare", str(repository), str(remote)],
        cwd=tmp_path,
        check=True,
    )
    subprocess.run(
        ["git", "remote", "add", "origin", str(remote)],
        cwd=repository,
        check=True,
    )
    return repository, remote, tag, tag_sha, community_tip


def run_shell_step(script, cwd, env):
    return subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
    )


def create_foreign_runtime_tag(repository, tag="actions-runtime-1.0.2"):
    subprocess.run(
        ["git", "checkout", "--quiet", "--orphan", "foreign"],
        cwd=repository,
        check=True,
    )
    subprocess.run(
        ["git", "rm", "-rf", "."],
        cwd=repository,
        check=True,
        capture_output=True,
    )
    (repository / "foreign.txt").write_text("not on community\n")
    subprocess.run(["git", "add", "foreign.txt"], cwd=repository, check=True)
    subprocess.run(
        ["git", "commit", "--quiet", "-m", "foreign runtime"],
        cwd=repository,
        check=True,
    )
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repository,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    subprocess.run(
        ["git", "tag", "-a", tag, "-m", "foreign runtime", sha],
        cwd=repository,
        check=True,
    )
    return tag, sha


def test_runtime_release_workflows_have_one_verified_pypi_publisher():
    generator = (WORKFLOWS / "_gen_workflows.py").read_text()
    pypi = (WORKFLOWS / "actions_runtime_pypi_release.yml").read_text()

    assert not (WORKFLOWS / "actions_runtime_manylinux_release.yml").exists()
    assert generator.count('target = "actions_runtime_pypi_release.yml"') == 1
    assert "class ActionServerManylinuxRelease" not in generator
    assert "upload_wheels_to_pypi" not in generator
    assert "actions-runtime-*" in pypi
    assert generator.count("PYPI_TOKEN_ACTIONS_RUNTIME") == 6
    assert pypi.count("PYPI_TOKEN_ACTIONS_RUNTIME") == 2
    assert pypi.count("twine check --strict") == 1
    assert "git fetch origin community:refs/remotes/origin/community" in pypi
    workflow = yaml.safe_load(pypi)
    provenance = next(
        step["run"]
        for step in workflow["jobs"]["publish"]["steps"]
        if step.get("name") == "Verify merged tag provenance and version"
    )
    assert 'tag_commit=$(git rev-parse "$GITHUB_REF^{commit}")' in provenance
    assert 'event_commit=$(git rev-parse "$GITHUB_SHA^{commit}")' in provenance
    assert 'test "$tag_commit" = "$event_commit"' in provenance
    assert 'git merge-base --is-ancestor "$GITHUB_SHA" origin/community' in provenance
    assert (
        'test "$(git rev-parse "$GITHUB_SHA^{commit}")" = "$(git rev-parse origin/community)"'
        not in provenance
    )
    assert "poetry version --short" in provenance
    assert (
        "package_version=$(uv run --no-project --python 3.12 poetry version --short)"
        in provenance
    )
    assert "package_version=$(poetry version --short)" not in provenance
    assert '--installed-wheel "{wheel}"' in pypi
    assert '"actions.server", "version"' in FLOOR_VERIFIER.read_text()
    assert "actions/upload-artifact@" in pypi
    assert "actions/download-artifact@" in pypi
    assert "needs:" in pypi
    assert "Publish verified artifacts" in pypi
    assert "cibuildwheel==2.23.4" in pypi
    assert "twine==6.2.0" in pypi
    assert "id-token: write" not in pypi
    assert "cp312-*macos*arm64" in pypi
    assert "cp313-*macos*arm64" in pypi
    assert "cp312-*manylinux*x86_64" in pypi
    assert "cp313-*manylinux*x86_64" in pypi
    assert "cp312-*win*amd64" in pypi
    assert "cp313-*win*amd64" in pypi

    wheel_matrix = workflow["jobs"]["build-wheels"]["strategy"]["matrix"]
    assert [row["name"] for row in wheel_matrix["include"]] == [
        "ubuntu",
        "windows",
        "linux-arm64",
    ]
    assert all("-devmode" not in row["name"] for row in wheel_matrix["include"])

    wheel_steps = workflow["jobs"]["build-wheels"]["steps"]
    deployment_target_steps = [
        step
        for step in wheel_steps
        if step.get("name") == "Set macOS deployment target"
    ]
    assert deployment_target_steps == [
        {
            "name": "Set macOS deployment target",
            "if": "${{ matrix.name == 'macos' }}",
            "run": "echo 'MACOSX_DEPLOYMENT_TARGET=12.0' >> \"$GITHUB_ENV\"",
        }
    ]
    assert all(
        "MACOSX_DEPLOYMENT_TARGET" not in step.get("run", "")
        for step in wheel_steps
        if step.get("name") != "Set macOS deployment target"
    )

    publish_job = re.search(r"(?ms)^  publish:\n.*", pypi)
    assert publish_job
    assert "poetry build" not in publish_job.group()
    assert "name: action-server-dist" in publish_job.group()
    assert "pattern: '*-wheels'" in publish_job.group()
    assert "merge-multiple: true" not in publish_job.group()
    assert "merge-multiple: false" in publish_job.group()
    assert "publish_verified_runtime.py" in publish_job.group()
    assert "Download wheel artifacts separately" in publish_job.group()
    assert "pull_request:" in pypi
    assert "branches:\n    - community" in pypi
    assert "github.event_name == 'push'" in publish_job.group()
    assert "twine upload" in publish_job.group()
    assert pypi.count("twine upload") == 1
    assert "name: actions-runtime-dist" in publish_job.group()
    assert "actions/upload-artifact@" in publish_job.group()
    assert (
        "if: github.event_name == 'push' && steps.runtime-token.outputs.enabled == 'true'"
        in publish_job.group()
    )
    assert (
        "RUNTIME_TOKEN: ${{ secrets.PYPI_TOKEN_ACTIONS_RUNTIME }}"
        in publish_job.group()
    )
    assert "GITHUB_OUTPUT" in publish_job.group()
    assert "working-directory: action_server" in publish_job.group()
    canary_steps = [
        step
        for step in workflow["jobs"]["publish"]["steps"]
        if step.get("name") == "Canary local Runtime verifier"
    ]
    assert canary_steps == [
        {
            "name": "Canary local Runtime verifier",
            "run": "uv run --no-project --python ${{ matrix.python }} python action_server/scripts/publish_verified_runtime.py --dist-dir action_server/dist --dry-run",
        }
    ]
    assert publish_job.group().index(
        "Verify Runtime artifacts"
    ) < publish_job.group().index("name: actions-runtime-dist")
    assert publish_job.group().count("name: actions-runtime-dist") == 1
    assert "name: Build sdist" in pypi
    sdist_step = pypi[
        pypi.index("name: Build sdist") : pypi.index(
            "name: 'Upload artifact: action_server/dist/*'"
        )
    ]
    assert "NODE_AUTH_TOKEN" not in sdist_step
    assert "GH_TOKEN" not in sdist_step
    assert "ACTION_SERVER_SKIP_DOWNLOAD_IN_BUILD" in sdist_step
    wheel_steps = workflow["jobs"]["build-wheels"]["steps"]
    canary_index = next(
        index
        for index, step in enumerate(wheel_steps)
        if step.get("name") == "Verify Runtime wheel with published Core and Helper"
    )
    canary = wheel_steps[canary_index]
    assert canary["if"] == "github.event_name == 'pull_request'"
    assert "verify_published_runtime_floor.py wheelhouse" in canary["run"]
    assert canary_index > next(
        index
        for index, step in enumerate(wheel_steps)
        if step.get("name") == "Build and clean-test wheels"
    )
    assert canary_index < next(
        index
        for index, step in enumerate(wheel_steps)
        if "Upload artifact" in step.get("name", "")
    )
    canary_script = (
        ROOT / "action_server/scripts/verify_published_runtime_floor.py"
    ).read_text()
    assert 'EXPECTED_CORE = "1.0.2"' in canary_script
    assert 'EXPECTED_HELPER = "1.0.3"' in canary_script
    assert "https://pypi.org/simple" in canary_script
    assert '"-m", "pip", "check"' in canary_script
    wheel_build_step = next(
        step
        for step in workflow["jobs"]["build-wheels"]["steps"]
        if step.get("name") == "Build and clean-test wheels"
    )
    assert "env" not in wheel_build_step or not {
        "NODE_AUTH_TOKEN",
        "GH_TOKEN",
    } & set(wheel_build_step["env"])
    publish_step_names = [
        step.get("name") for step in workflow["jobs"]["publish"]["steps"]
    ]
    assert (
        publish_step_names.index("Verify Runtime artifacts")
        < publish_step_names.index("Canary local Runtime verifier")
        < publish_step_names.index("Upload artifact: action_server/dist/*")
    )
    for job_name in ("build-sdist", "build-wheels"):
        for step in workflow["jobs"][job_name]["steps"]:
            if "secrets." in str(step):
                assert step.get("if") == "github.event_name == 'push'"


def test_published_runtime_floor_install_pins_exact_public_core_and_helper():
    verifier = load_floor_verifier()
    python = ROOT / "isolated" / "bin" / "python"
    wheel = ROOT / "dist" / "actions_runtime-1.0.3-cp312-cp312-manylinux.whl"
    report = ROOT / "install-report.json"

    assert verifier.install_command(python, wheel, report) == [
        str(python),
        "-m",
        "pip",
        "install",
        "--isolated",
        "--no-cache-dir",
        "--index-url",
        "https://pypi.org/simple",
        "--only-binary=:all:",
        "--report",
        str(report),
        str(wheel.resolve()),
        "actions-core==1.0.2",
        "actions-http-helper==1.0.3",
        "actions-work-items==0.4.4",
    ]


def test_runtime_130_public_install_pins_all_published_companions():
    verifier = load_floor_verifier()
    python = ROOT / "isolated" / "bin" / "python"
    wheel = ROOT / "dist" / "actions_runtime-1.3.0-cp312-cp312-manylinux.whl"
    report = ROOT / "install-report.json"

    assert verifier.install_command(
        python, wheel, report, expected_runtime="1.3.0"
    ) == [
        str(python),
        "-m",
        "pip",
        "install",
        "--isolated",
        "--no-cache-dir",
        "--index-url",
        "https://pypi.org/simple",
        "--only-binary=:all:",
        "--report",
        str(report),
        str(wheel.resolve()),
        "actions-core==1.1.2",
        "actions-http-helper==1.0.3",
        "actions-work-items==0.6.0",
    ]


def test_public_package_report_binds_runtime_130_work_items_artifact(tmp_path):
    verifier = load_floor_verifier()
    sdk = verifier.EXPECTED_PUBLIC_PROFILES["1.3.0"]["actions-work-items"]
    report = tmp_path / "pip-report.json"
    report.write_text(
        json.dumps(
            {
                "install": [
                    {
                        "metadata": {"name": "actions-work-items", "version": "0.6.0"},
                        "download_info": {
                            "url": sdk["url"],
                            "archive_info": {"hashes": {"sha256": sdk["sha256"]}},
                        },
                    }
                ]
            }
        )
    )

    with pytest.raises(RuntimeError, match="omits required public packages"):
        verifier.verify_public_package_report(report, expected_runtime="1.3.0")

    payload = json.loads(report.read_text())
    payload["install"].extend(
        {
            "metadata": {"name": name, "version": expected["version"]},
            "download_info": {
                "url": expected["url"],
                "archive_info": {"hashes": {"sha256": expected["sha256"]}},
            },
        }
        for name, expected in verifier.EXPECTED_PUBLIC_PROFILES["1.3.0"].items()
        if name != "actions-work-items"
    )
    report.write_text(json.dumps(payload))
    observed = verifier.verify_public_package_report(report, expected_runtime="1.3.0")
    assert observed["actions-work-items"] == sdk

    payload["install"][0]["download_info"]["archive_info"]["hashes"][
        "sha256"
    ] = "0" * 64
    report.write_text(json.dumps(payload))
    with pytest.raises(RuntimeError, match="PyPI artifact SHA-256"):
        verifier.verify_public_package_report(report, expected_runtime="1.3.0")

    with pytest.raises(RuntimeError, match="No exact public companion profile"):
        verifier.install_command(
            Path("/consumer/python"),
            tmp_path / "runtime.whl",
            report,
            expected_runtime="1.4.0",
        )


def test_installed_companion_versions_must_match_selected_runtime_profile():
    verifier = load_floor_verifier()
    verifier.verify_installed_companion_versions(
        {
            "actions-core": "1.1.2",
            "actions-http-helper": "1.0.3",
            "actions-work-items": "0.6.0",
        },
        expected_runtime="1.3.0",
    )
    with pytest.raises(RuntimeError, match="Installed companion versions differ"):
        verifier.verify_installed_companion_versions(
            {
                "actions-core": "1.0.2",
                "actions-http-helper": "1.0.3",
                "actions-work-items": "0.5.0",
            },
            expected_runtime="1.3.0",
        )


@pytest.mark.parametrize(
    "missing",
    ["actions-core", "actions-http-helper", "actions-work-items"],
)
def test_runtime_130_installed_profile_rejects_each_missing_companion(missing):
    verifier = load_floor_verifier()
    versions = {
        "actions-core": "1.1.2",
        "actions-http-helper": "1.0.3",
        "actions-work-items": "0.6.0",
    }
    del versions[missing]

    with pytest.raises(RuntimeError, match="Installed companion versions differ"):
        verifier.verify_installed_companion_versions(
            versions, expected_runtime="1.3.0"
        )


@pytest.mark.parametrize(
    "missing",
    ["actions-core", "actions-http-helper", "actions-work-items"],
)
def test_runtime_130_public_report_rejects_each_missing_companion(tmp_path, missing):
    verifier = load_floor_verifier()
    packages = verifier.EXPECTED_PUBLIC_PROFILES["1.3.0"]
    report = tmp_path / "pip-report.json"
    report.write_text(
        json.dumps(
            {
                "install": [
                    {
                        "metadata": {"name": name, "version": expected["version"]},
                        "download_info": {
                            "url": expected["url"],
                            "archive_info": {"hashes": {"sha256": expected["sha256"]}},
                        },
                    }
                    for name, expected in packages.items()
                    if name != missing
                ]
            }
        )
    )

    with pytest.raises(RuntimeError, match="omits required public packages"):
        verifier.verify_public_package_report(report, expected_runtime="1.3.0")


@pytest.mark.parametrize(
    "substitution",
    [
        None,
        ("actions-core", "public"),
        ("actions-core", "digest"),
        ("actions-work-items", "public"),
        ("actions-work-items", "digest"),
    ],
)
def test_same_build_candidate_report_binds_core_and_work_items_wheels(
    tmp_path, substitution
):
    verifier = load_floor_verifier()
    candidates = {}
    for name, version, filename in (
        ("actions-core", "1.1.2", "actions_core-1.1.2-py3-none-any.whl"),
        (
            "actions-work-items",
            "0.6.0",
            "actions_work_items-0.6.0-py3-none-any.whl",
        ),
    ):
        wheel = tmp_path / filename
        with zipfile.ZipFile(wheel, "w") as archive:
            stem = name.replace("-", "_")
            archive.writestr(
                f"{stem}-{version}.dist-info/METADATA",
                f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n",
            )
        candidates[name] = wheel

    items = []
    for name, expected in verifier.EXPECTED_PUBLIC_PROFILES["1.3.0"].items():
        wheel = candidates.get(name)
        items.append(
            {
                "metadata": {
                    "name": name,
                    "version": verifier._distribution_version(wheel, name)
                    if wheel
                    else expected["version"],
                },
                "download_info": {
                    "url": wheel.resolve().as_uri() if wheel else expected["url"],
                    "archive_info": {
                        "hashes": {
                            "sha256": hashlib.sha256(wheel.read_bytes()).hexdigest()
                            if wheel
                            else expected["sha256"]
                        }
                    },
                },
            }
        )
    report = tmp_path / "pip-report.json"
    report.write_text(json.dumps({"install": items}))

    if substitution:
        distribution, kind = substitution
        entry = next(item for item in items if item["metadata"]["name"] == distribution)
        download = entry["download_info"]
        if kind == "public":
            public = verifier.EXPECTED_PUBLIC_PROFILES["1.3.0"][distribution]
            download["url"] = public["url"]
            download["archive_info"]["hashes"]["sha256"] = public["sha256"]
            message = "public PyPI wheel URL"
        else:
            download["archive_info"]["hashes"]["sha256"] = "0" * 64
            message = "PyPI artifact SHA-256"
        report.write_text(json.dumps({"install": items}))
        with pytest.raises(RuntimeError, match=message):
            verifier.verify_public_package_report(
                report,
                expected_runtime="1.3.0",
                candidate_core=candidates["actions-core"],
                candidate_sdk=candidates["actions-work-items"],
            )
        return

    observed = verifier.verify_public_package_report(
        report,
        expected_runtime="1.3.0",
        candidate_core=candidates["actions-core"],
        candidate_sdk=candidates["actions-work-items"],
    )
    assert observed["actions-core"]["url"] == candidates["actions-core"].as_uri()
    assert observed["actions-work-items"]["url"] == candidates[
        "actions-work-items"
    ].as_uri()

    command = verifier.install_command(
        Path("/consumer/python"),
        tmp_path / "runtime.whl",
        report,
        expected_runtime="1.3.0",
        candidate_core=candidates["actions-core"],
        candidate_sdk=candidates["actions-work-items"],
    )
    assert str(candidates["actions-core"].resolve()) in command
    assert str(candidates["actions-work-items"].resolve()) in command
    assert "actions-work-items==0.6.0" not in command


def test_runtime_140_candidate_profile_fails_closed_without_sdk_and_accepts_candidate_061(
    tmp_path,
):
    verifier = load_floor_verifier()
    sdk_wheel = tmp_path / "actions_work_items-0.6.1-py3-none-any.whl"
    with zipfile.ZipFile(sdk_wheel, "w") as archive:
        archive.writestr(
            "actions_work_items-0.6.1.dist-info/METADATA",
            "Metadata-Version: 2.1\nName: actions-work-items\nVersion: 0.6.1\n",
        )

    # Without candidate_sdk, Runtime 1.4.0 fails closed until 0.6.1 is published and pinned.
    with pytest.raises(RuntimeError, match="No exact public companion profile for Runtime 1.4.0"):
        verifier.public_profile("1.4.0")

    # With candidate_sdk, published Core 1.1.2 + Helper 1.0.3 + candidate SDK 0.6.1 are bound.
    report = tmp_path / "pip-report.json"
    base = verifier.CANDIDATE_PUBLISHED_BASE_PROFILES["1.4.0"]
    items = [
        {
            "metadata": {"name": name, "version": expected["version"]},
            "download_info": {
                "url": expected["url"],
                "archive_info": {"hashes": {"sha256": expected["sha256"]}},
            },
        }
        for name, expected in base.items()
    ]
    items.append(
        {
            "metadata": {"name": "actions-work-items", "version": "0.6.1"},
            "download_info": {
                "url": sdk_wheel.resolve().as_uri(),
                "archive_info": {
                    "hashes": {
                        "sha256": hashlib.sha256(sdk_wheel.read_bytes()).hexdigest()
                    }
                },
            },
        }
    )
    report.write_text(json.dumps({"install": items}))
    observed = verifier.verify_public_package_report(
        report, expected_runtime="1.4.0", candidate_sdk=sdk_wheel
    )
    assert observed["actions-core"]["version"] == "1.1.2"
    assert observed["actions-http-helper"]["version"] == "1.0.3"
    assert observed["actions-work-items"]["version"] == "0.6.1"
    assert observed["actions-work-items"]["url"] == sdk_wheel.resolve().as_uri()

    verifier.verify_installed_companion_versions(
        {
            "actions-core": "1.1.2",
            "actions-http-helper": "1.0.3",
            "actions-work-items": "0.6.1",
        },
        expected_runtime="1.4.0",
        candidate_sdk=sdk_wheel,
    )
    with pytest.raises(RuntimeError, match="differ from the selected profile"):
        verifier.verify_installed_companion_versions(
            {
                "actions-core": "1.1.2",
                "actions-http-helper": "1.0.3",
                "actions-work-items": "0.6.0",
            },
            expected_runtime="1.4.0",
            candidate_sdk=sdk_wheel,
        )

    command = verifier.install_command(
        Path("/consumer/python"),
        tmp_path / "actions_runtime-1.4.0-cp312-cp312-manylinux.whl",
        report,
        expected_runtime="1.4.0",
        candidate_sdk=sdk_wheel,
    )
    assert "actions-core==1.1.2" in command
    assert "actions-http-helper==1.0.3" in command
    assert str(sdk_wheel.resolve()) in command
    assert "actions-work-items==0.6.0" not in command


def _native_release_provenance_step():
    workflow = yaml.safe_load(
        (WORKFLOWS / "actions_runtime_binary_release.yml").read_text()
    )
    return next(
        step
        for step in workflow["jobs"]["build"]["steps"]
        if "origin/community" in step.get("run", "")
    )


def _run_native_release_provenance(repo, ref, sha):
    step = _native_release_provenance_step()
    env = os.environ.copy()
    env.update({"GITHUB_REF": ref, "GITHUB_SHA": sha})
    return run_shell_step(step["run"], repo, env)


def test_native_release_accepts_tag_ancestor_after_community_advances(tmp_path):
    repo, _, tag, tag_sha, community_tip = create_runtime_release_git_repo(tmp_path)
    subprocess.run(
        ["git", "checkout", "--quiet", "--detach", tag_sha],
        cwd=repo,
        check=True,
    )

    result = _run_native_release_provenance(repo, f"refs/tags/{tag}", tag_sha)

    assert tag_sha != community_tip
    assert result.returncode == 0, result.stderr


def test_native_release_rejects_tag_ref_sha_mismatch(tmp_path):
    repo, _, tag, _, community_tip = create_runtime_release_git_repo(tmp_path)

    result = _run_native_release_provenance(repo, f"refs/tags/{tag}", community_tip)

    assert result.returncode != 0


def test_native_release_rejects_foreign_tag_sha(tmp_path):
    repo, _, _, _, _ = create_runtime_release_git_repo(tmp_path)
    foreign_tag, foreign_sha = create_foreign_runtime_tag(repo)
    result = _run_native_release_provenance(
        repo, f"refs/tags/{foreign_tag}", foreign_sha
    )

    assert result.returncode != 0


def test_pypi_release_accepts_ancestor_tag_and_rejects_package_version_mismatch(
    tmp_path,
):
    repo, _, tag, tag_sha, community_tip = create_runtime_release_git_repo(tmp_path)
    (repo / "action_server").mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    uv = bin_dir / "uv"
    uv.write_text("#!/bin/sh\nprintf '%s\\n' \"$PACKAGE_VERSION\"\n")
    uv.chmod(0o755)
    step = next(
        step
        for step in yaml.safe_load(
            (WORKFLOWS / "actions_runtime_pypi_release.yml").read_text()
        )["jobs"]["publish"]["steps"]
        if step.get("name") == "Verify merged tag provenance and version"
    )
    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{bin_dir}{os.pathsep}{env['PATH']}",
            "GITHUB_REF": f"refs/tags/{tag}",
            "GITHUB_REF_NAME": tag,
            "GITHUB_SHA": tag_sha,
            "PACKAGE_VERSION": "1.0.1",
        }
    )

    accepted = run_shell_step(step["run"], repo, env)
    assert tag_sha != community_tip
    assert accepted.returncode == 0, accepted.stderr

    env["PACKAGE_VERSION"] = "1.0.2"
    rejected = run_shell_step(step["run"], repo, env)
    assert rejected.returncode != 0
    assert "does not match package version" in rejected.stderr

    foreign_tag, foreign_sha = create_foreign_runtime_tag(repo)
    env.update(
        {
            "GITHUB_REF": f"refs/tags/{foreign_tag}",
            "GITHUB_REF_NAME": foreign_tag,
            "GITHUB_SHA": foreign_sha,
        }
    )
    foreign = run_shell_step(step["run"], repo, env)
    assert foreign.returncode != 0


def test_runtime_publisher_verifies_manifest_and_rejects_bad_inventory(tmp_path):
    publisher = load_publisher()
    artifacts = [
        "actions_runtime-1.0.0.tar.gz",
        "actions_runtime-1.0.0-cp312-cp312-manylinux_2_17_x86_64.manylinux_2_5_x86_64.manylinux1_x86_64.manylinux2014_x86_64.whl",
        "actions_runtime-1.0.0-cp313-cp313-manylinux_2_17_x86_64.manylinux_2_5_x86_64.manylinux1_x86_64.manylinux2014_x86_64.whl",
        "actions_runtime-1.0.0-cp312-cp312-macosx_12_0_arm64.whl",
        "actions_runtime-1.0.0-cp313-cp313-macosx_12_0_arm64.whl",
        "actions_runtime-1.0.0-cp312-cp312-win_amd64.whl",
        "actions_runtime-1.0.0-cp313-cp313-win_amd64.whl",
    ]
    for name in artifacts:
        (tmp_path / name).write_bytes(name.encode())
    manifest = publisher.write_manifest(tmp_path)
    assert manifest.name == "actions-runtime-manifest.sha256"
    assert publisher.verify_artifacts(tmp_path) == sorted(artifacts)

    (tmp_path / artifacts[0]).write_bytes(b"corrupt")
    with pytest.raises(publisher.VerificationError, match="checksum"):
        publisher.verify_artifacts(tmp_path)
    (tmp_path / artifacts[0]).write_bytes(artifacts[0].encode())
    (tmp_path / "unexpected.txt").write_text("extra")
    with pytest.raises(publisher.VerificationError, match="seven artifacts"):
        publisher.verify_artifacts(tmp_path)


def test_runtime_publisher_accepts_real_cibuildwheel_names_and_rejects_bad_abi(
    tmp_path,
):
    publisher = load_publisher()
    artifacts = [
        "actions_runtime-1.0.0.tar.gz",
        "actions_runtime-1.0.0-cp312-cp312-manylinux_2_17_x86_64.manylinux_2_5_x86_64.manylinux1_x86_64.manylinux2014_x86_64.whl",
        "actions_runtime-1.0.0-cp313-cp313-manylinux_2_17_x86_64.manylinux_2_5_x86_64.manylinux1_x86_64.manylinux2014_x86_64.whl",
        "actions_runtime-1.0.0-cp312-cp312-macosx_12_0_arm64.whl",
        "actions_runtime-1.0.0-cp313-cp313-macosx_12_0_arm64.whl",
        "actions_runtime-1.0.0-cp312-cp312-win_amd64.whl",
        "actions_runtime-1.0.0-cp313-cp313-win_amd64.whl",
    ]
    for name in artifacts:
        (tmp_path / name).write_bytes(name.encode())
    publisher.write_manifest(tmp_path)
    assert publisher.verify_artifacts(tmp_path) == sorted(artifacts)

    bad_name = "actions_runtime-1.0.0-cp312-abi3-manylinux_2_28_x86_64.whl"
    (tmp_path / artifacts[1]).rename(tmp_path / bad_name)
    with pytest.raises(
        publisher.VerificationError, match="unexpected artifact filename"
    ):
        publisher.verify_artifacts(tmp_path)


def test_runtime_publisher_accepts_platform_tag_order_and_rejects_duplicate_slots(
    tmp_path,
):
    publisher = load_publisher()
    linux_tags = (
        "manylinux_2_17_x86_64.manylinux_2_5_x86_64."
        "manylinux1_x86_64.manylinux2014_x86_64"
    )
    reordered_linux_tags = (
        "manylinux_2_5_x86_64.manylinux1_x86_64."
        "manylinux2014_x86_64.manylinux_2_17_x86_64"
    )
    artifacts = [
        "actions_runtime-1.0.0.tar.gz",
        f"actions_runtime-1.0.0-cp312-cp312-{reordered_linux_tags}.whl",
        f"actions_runtime-1.0.0-cp313-cp313-{reordered_linux_tags}.whl",
        "actions_runtime-1.0.0-cp312-cp312-macosx_12_0_arm64.whl",
        "actions_runtime-1.0.0-cp313-cp313-macosx_12_0_arm64.whl",
        "actions_runtime-1.0.0-cp312-cp312-win_amd64.whl",
        "actions_runtime-1.0.0-cp313-cp313-win_amd64.whl",
    ]
    for name in artifacts:
        (tmp_path / name).write_bytes(name.encode())

    publisher.write_manifest(tmp_path)
    assert publisher.verify_artifacts(tmp_path) == sorted(artifacts)

    # Two different filenames that parse to the same wheel tag set are still
    # one slot, not two distinct approved artifacts.
    duplicate_slot = tmp_path / (
        "actions_runtime-1.0.0-cp312-cp312-" + linux_tags + ".whl"
    )
    duplicate_slot.write_bytes(duplicate_slot.name.encode())
    (tmp_path / artifacts[2]).unlink()
    with pytest.raises(publisher.VerificationError, match="duplicate wheel slot"):
        publisher.write_manifest(tmp_path)


@pytest.mark.parametrize(
    "filename",
    [
        "actions_runtime-1.0.0-cp312-cp312-manylinux_2_28_x86_64.whl",
        "actions_runtime-1.0.0-1-cp312-cp312-win_amd64.whl",
        "actions_runtime-1.0.0-cp313.cp313-cp313-win_amd64.whl",
        "actions_runtime-1.0.0-cp313-cp313.cp313-win_amd64.whl",
        "actions_runtime-1.0.0-cp313-cp313-manylinux_2_17_x86_64.manylinux_2_5_x86_64.manylinux1_x86_64.manylinux2014_x86_64.manylinux_2_17_x86_64.whl",
    ],
)
def test_runtime_publisher_rejects_foreign_platform_or_build_tag(tmp_path, filename):
    publisher = load_publisher()
    artifacts = [
        "actions_runtime-1.0.0.tar.gz",
        "actions_runtime-1.0.0-cp312-cp312-manylinux_2_17_x86_64.manylinux_2_5_x86_64.manylinux1_x86_64.manylinux2014_x86_64.whl",
        "actions_runtime-1.0.0-cp313-cp313-manylinux_2_17_x86_64.manylinux_2_5_x86_64.manylinux1_x86_64.manylinux2014_x86_64.whl",
        "actions_runtime-1.0.0-cp312-cp312-macosx_12_0_arm64.whl",
        "actions_runtime-1.0.0-cp313-cp313-macosx_12_0_arm64.whl",
        "actions_runtime-1.0.0-cp312-cp312-win_amd64.whl",
        "actions_runtime-1.0.0-cp313-cp313-win_amd64.whl",
    ]
    artifacts[-1] = filename
    for name in artifacts:
        (tmp_path / name).write_bytes(name.encode())
    with pytest.raises(
        publisher.VerificationError, match="unexpected artifact filename"
    ):
        publisher.write_manifest(tmp_path)


def test_generated_runtime_inventory_uses_exact_tag_set_verifier(tmp_path):
    workflow = yaml.safe_load(
        (WORKFLOWS / "actions_runtime_pypi_release.yml").read_text()
    )
    steps = workflow["jobs"]["publish"]["steps"]
    inventory_step = next(
        step
        for step in steps
        if step.get("name") == "Verify exact Runtime artifact inventory"
    )
    assert (
        "scripts/publish_verified_runtime.py --download-root dist/downloads --dry-run"
        in inventory_step["run"]
    )

    root = tmp_path / "repo"
    action_server = root / "action_server"
    scripts = action_server / "scripts"
    downloads = action_server / "dist" / "downloads"
    scripts.mkdir(parents=True)
    downloads.mkdir(parents=True)
    (scripts / PUBLISHER.name).write_bytes(PUBLISHER.read_bytes())
    artifacts = [
        "actions_runtime-1.0.0.tar.gz",
        "actions_runtime-1.0.0-cp312-cp312-manylinux_2_5_x86_64.manylinux1_x86_64.manylinux2014_x86_64.manylinux_2_17_x86_64.whl",
        "actions_runtime-1.0.0-cp313-cp313-manylinux_2_5_x86_64.manylinux1_x86_64.manylinux2014_x86_64.manylinux_2_17_x86_64.whl",
        "actions_runtime-1.0.0-cp312-cp312-macosx_12_0_arm64.whl",
        "actions_runtime-1.0.0-cp313-cp313-macosx_12_0_arm64.whl",
        "actions_runtime-1.0.0-cp312-cp312-win_amd64.whl",
        "actions_runtime-1.0.0-cp313-cp313-win_amd64.whl",
    ]
    for name in artifacts:
        (downloads / name).write_bytes(name.encode())

    run_command = "uv run --no-project --python ${{ matrix.python }} python"
    script = inventory_step["run"].replace(run_command, shlex.quote(sys.executable), 1)
    result = run_shell_step(script, root, os.environ.copy())
    assert result.returncode == 0, result.stderr

    output = action_server / "dist"
    assert sorted(path.name for path in output.iterdir()) == sorted(
        artifacts + ["actions-runtime-manifest.sha256"]
    )
    publisher = load_publisher()
    assert publisher.verify_artifacts(output) == sorted(artifacts)


def test_runtime_publisher_rejects_mixed_versions_and_duplicate_matrix_rows(tmp_path):
    publisher = load_publisher()
    artifacts = [
        "actions_runtime-1.0.0.tar.gz",
        "actions_runtime-1.0.1-cp312-cp312-manylinux_2_17_x86_64.manylinux_2_5_x86_64.manylinux1_x86_64.manylinux2014_x86_64.whl",
        "actions_runtime-1.0.0-cp313-cp313-manylinux_2_17_x86_64.manylinux_2_5_x86_64.manylinux1_x86_64.manylinux2014_x86_64.whl",
        "actions_runtime-1.0.0-cp312-cp312-macosx_12_0_arm64.whl",
        "actions_runtime-1.0.0-cp313-cp313-macosx_12_0_arm64.whl",
        "actions_runtime-1.0.0-cp312-cp312-win_amd64.whl",
        "actions_runtime-1.0.0-cp313-cp313-win_amd64.whl",
    ]
    for name in artifacts:
        (tmp_path / name).write_bytes(name.encode())
    with pytest.raises(publisher.VerificationError, match="version"):
        publisher.write_manifest(tmp_path)

    (tmp_path / artifacts[1]).rename(
        tmp_path / "actions_runtime-1.0.0-cp312-cp312-win_amd64.whl"
    )
    with pytest.raises(publisher.VerificationError, match="seven artifacts"):
        publisher.write_manifest(tmp_path)


def test_runtime_publisher_rejects_duplicate_basenames_before_merge(tmp_path):
    publisher = load_publisher()
    first = tmp_path / "Linux-wheels"
    second = tmp_path / "Windows-wheels"
    first.mkdir()
    second.mkdir()
    (first / "duplicate.whl").write_text("one")
    (second / "duplicate.whl").write_text("two")
    for index in range(5):
        (first / f"artifact-{index}.whl").write_text(str(index))
    with pytest.raises(
        publisher.VerificationError, match="duplicate artifact basename"
    ):
        publisher.merge_downloads(tmp_path, tmp_path / "dist")


def test_runtime_publisher_parses_only_pypi_and_dry_run_hides_token(
    tmp_path, monkeypatch
):
    publisher = load_publisher()
    env_file = tmp_path / ".env"
    env_file.write_text("OTHER=ignored\nPYPI=secret-token\nPYPI_EXTRA=nope\n")
    monkeypatch.delenv("PYPI", raising=False)
    assert publisher.read_pypi_token(env_file) == "secret-token"
    assert publisher.read_pypi_token_text("PYPI=first\nPYPI=second\n") == "first"
    command = publisher.twine_command(tmp_path, publish=False)
    assert all("manifest" not in part for part in command)
    assert "secret-token" not in " ".join(command)


def test_runtime_publisher_injects_token_only_into_twine_child(monkeypatch, tmp_path):
    publisher = load_publisher()
    calls = []

    class Result:
        stdout = "twine version 6.2.0"
        stderr = ""

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        return Result()

    monkeypatch.setattr(publisher.subprocess, "run", fake_run)
    publisher._run_twine(tmp_path, publish=True, token="secret-token")
    assert calls[0][0] == ["twine", "--version"]
    check_command, check_kwargs = calls[1]
    assert check_command[1:3] == ["check", "--strict"]
    assert "PYPI" not in check_kwargs["env"]
    assert "TWINE_PASSWORD" not in check_kwargs["env"]
    upload_command, upload_kwargs = calls[2]
    assert "secret-token" not in upload_command
    assert upload_kwargs["env"]["TWINE_USERNAME"] == "__token__"
    assert upload_kwargs["env"]["TWINE_PASSWORD"] == "secret-token"
    assert "PYPI" not in upload_kwargs["env"]


def test_runtime_publisher_requires_exact_twine_version(monkeypatch, tmp_path):
    publisher = load_publisher()

    class Result:
        stdout = "twine version 16.2.0"
        stderr = ""

    monkeypatch.setattr(publisher.subprocess, "run", lambda *args, **kwargs: Result())
    with pytest.raises(RuntimeError, match="exact Twine"):
        publisher._run_twine(tmp_path, publish=False, token=None)


def test_runtime_publisher_validates_immutable_release_run_metadata():
    publisher = load_publisher()
    metadata = {
        "headSha": "good-sha",
        "headBranch": "actions-runtime-1.0.0",
        "workflowName": "Actions Runtime PYPI Release",
        "workflowDatabaseId": 333870965,
        "event": "push",
        "conclusion": "success",
        "artifactExpired": False,
    }
    publisher.validate_release_run(
        metadata,
        sha="good-sha",
        ref="actions-runtime-1.0.0",
        workflow_id=333870965,
    )
    for field, value in (
        ("headSha", "wrong-sha"),
        ("workflowName", "Other workflow"),
        ("event", "pull_request"),
        ("conclusion", "failure"),
        ("headBranch", "other-ref"),
    ):
        invalid = metadata | {field: value}
        with pytest.raises(RuntimeError):
            publisher.validate_release_run(
                invalid,
                sha="good-sha",
                ref="actions-runtime-1.0.0",
                workflow_id=333870965,
            )
    with pytest.raises(RuntimeError, match="expired"):
        publisher.validate_release_run(
            metadata | {"artifactExpired": True},
            sha="good-sha",
            ref="actions-runtime-1.0.0",
            workflow_id=333870965,
        )


@pytest.mark.parametrize(
    "selected_workflow_id",
    [
        333870965.0,
        "333870965",
        True,
        0,
        -1,
        None,
        [],
        {},
        pytest.param("missing", id="missing"),
    ],
)
def test_runtime_publisher_rejects_non_exact_selected_workflow_id_directly(
    selected_workflow_id,
):
    publisher = load_publisher()
    metadata = {
        "headSha": "good-sha",
        "headBranch": "actions-runtime-1.0.0",
        "workflowName": "Actions Runtime PYPI Release",
        "workflowDatabaseId": 333870965,
        "event": "push",
        "conclusion": "success",
        "artifactExpired": False,
    }
    if selected_workflow_id == "missing":
        metadata.pop("workflowDatabaseId")
    else:
        metadata["workflowDatabaseId"] = selected_workflow_id

    with pytest.raises(RuntimeError, match="workflow"):
        publisher.validate_release_run(
            metadata,
            sha="good-sha",
            ref="actions-runtime-1.0.0",
            workflow_id=333870965,
        )


@pytest.mark.parametrize(
    "selected_workflow_id",
    [
        333870965.0,
        "333870965",
        True,
        0,
        -1,
        None,
        pytest.param("missing", id="missing"),
        [],
        {},
    ],
)
def test_runtime_publisher_rejects_malformed_selected_workflow_id_before_download(
    monkeypatch, selected_workflow_id
):
    publisher = load_publisher()
    calls = []

    class Result:
        stdout = ""

    def fake_run(command, **kwargs):
        calls.append(command)
        result = Result()
        if command == [
            "gh",
            "api",
            "repos/joshyorko/actions/actions/workflows/actions_runtime_pypi_release.yml",
            "--jq",
            "{id,path,state}",
        ]:
            result.stdout = '{"id":333870965,"path":".github/workflows/actions_runtime_pypi_release.yml","state":"active"}'
        elif command[1:3] == ["run", "view"]:
            metadata = {
                "headSha": "good-sha",
                "headBranch": "actions-runtime-1.0.0",
                "workflowName": "Actions Runtime PYPI Release",
                "workflowDatabaseId": 333870965,
                "event": "push",
                "conclusion": "success",
            }
            if selected_workflow_id == "missing":
                metadata.pop("workflowDatabaseId")
            else:
                metadata["workflowDatabaseId"] = selected_workflow_id
            result.stdout = json.dumps(metadata)
        elif command[1:3] == [
            "api",
            "repos/joshyorko/actions/actions/runs/123/artifacts",
        ]:
            result.stdout = '{"artifactExpired":false}'
        return result

    monkeypatch.setattr(publisher.subprocess, "run", fake_run)
    monkeypatch.setattr(publisher, "verify_artifacts", lambda directory: ["artifact"])
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "publish_verified_runtime.py",
            "--run-id",
            "123",
            "--repo",
            "joshyorko/actions",
            "--ref",
            "actions-runtime-1.0.0",
            "--sha",
            "good-sha",
            "--dry-run",
        ],
    )
    with pytest.raises(RuntimeError, match="workflow"):
        publisher.main()
    assert all(command[1:3] != ["run", "download"] for command in calls)


def test_runtime_publisher_rejects_fake_gh_metadata_before_download(monkeypatch):
    publisher = load_publisher()
    calls = []

    class Result:
        stdout = '{"headSha":"wrong-sha","headBranch":"actions-runtime-1.0.0","workflowName":"Actions Runtime PYPI Release","workflowDatabaseId":333870965,"event":"push","conclusion":"success"}'

    def fake_run(command, **kwargs):
        calls.append(command)
        if command == [
            "gh",
            "api",
            "repos/joshyorko/actions/actions/workflows/actions_runtime_pypi_release.yml",
            "--jq",
            "{id,path,state}",
        ]:
            result = Result()
            result.stdout = '{"id":333870965,"path":".github/workflows/actions_runtime_pypi_release.yml","state":"active"}'
            return result
        if command[1:3] == [
            "api",
            "repos/joshyorko/actions/actions/runs/123/artifacts",
        ]:
            result = Result()
            result.stdout = '{"artifactExpired":false}'
            return result
        return Result()

    monkeypatch.setattr(publisher.subprocess, "run", fake_run)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "publish_verified_runtime.py",
            "--run-id",
            "123",
            "--repo",
            "joshyorko/actions",
            "--ref",
            "actions-runtime-1.0.0",
            "--sha",
            "good-sha",
            "--dry-run",
        ],
    )
    with pytest.raises(RuntimeError, match="--sha"):
        publisher.main()
    assert all(command[1:3] != ["run", "download"] for command in calls)


def test_runtime_publisher_rejects_canonical_workflow_lookup_failure_before_download(
    monkeypatch,
):
    publisher = load_publisher()
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        if command[1:3] == ["run", "view"]:

            class Result:
                stdout = '{"headSha":"good-sha","headBranch":"actions-runtime-1.0.0","workflowName":"Actions Runtime PYPI Release","workflowDatabaseId":333870965,"event":"push","conclusion":"success"}'

            return Result()
        raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(publisher.subprocess, "run", fake_run)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "publish_verified_runtime.py",
            "--run-id",
            "123",
            "--repo",
            "joshyorko/actions",
            "--ref",
            "actions-runtime-1.0.0",
            "--sha",
            "good-sha",
            "--dry-run",
        ],
    )
    with pytest.raises(RuntimeError, match="resolve"):
        publisher.main()
    assert all(command[1:3] != ["run", "download"] for command in calls)


def test_runtime_publisher_rejects_same_name_from_wrong_workflow_before_download(
    monkeypatch,
):
    publisher = load_publisher()
    calls = []

    class Result:
        stdout = ""

    def fake_run(command, **kwargs):
        calls.append(command)
        result = Result()
        if command == [
            "gh",
            "api",
            "repos/joshyorko/actions/actions/workflows/actions_runtime_pypi_release.yml",
            "--jq",
            "{id,path,state}",
        ]:
            result.stdout = '{"id":333870965,"path":".github/workflows/actions_runtime_pypi_release.yml","state":"active"}'
        elif command[1:3] == ["run", "view"]:
            result.stdout = '{"headSha":"good-sha","headBranch":"actions-runtime-1.0.0","workflowName":"Actions Runtime PYPI Release","workflowDatabaseId":999,"event":"push","conclusion":"success"}'
        elif command[1:3] == [
            "api",
            "repos/joshyorko/actions/actions/runs/123/artifacts",
        ]:
            result.stdout = '{"artifactExpired":false}'
        return result

    monkeypatch.setattr(publisher.subprocess, "run", fake_run)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "publish_verified_runtime.py",
            "--run-id",
            "123",
            "--repo",
            "joshyorko/actions",
            "--ref",
            "actions-runtime-1.0.0",
            "--sha",
            "good-sha",
            "--dry-run",
        ],
    )
    with pytest.raises(RuntimeError, match="workflow"):
        publisher.main()
    assert all(command[1:3] != ["run", "download"] for command in calls)


@pytest.mark.parametrize(
    "workflow_response",
    [
        "",
        '{"id":"333870965","path":".github/workflows/actions_runtime_pypi_release.yml","state":"active"}',
        '{"id":333870965,"state":"active"}',
        '{"id":333870965,"path":".github/workflows/wrong.yml","state":"active"}',
        '{"id":333870965,"path":".github/workflows/actions_runtime_pypi_release.yml"}',
        '{"id":333870965,"path":".github/workflows/actions_runtime_pypi_release.yml","state":null}',
        '{"id":333870965,"path":".github/workflows/actions_runtime_pypi_release.yml","state":"disabled"}',
        '{"id":0,"path":".github/workflows/actions_runtime_pypi_release.yml","state":"active"}',
    ],
)
def test_runtime_publisher_rejects_malformed_canonical_workflow_before_download(
    monkeypatch, workflow_response
):
    publisher = load_publisher()
    calls = []

    class Result:
        stdout = ""

    def fake_run(command, **kwargs):
        calls.append(command)
        result = Result()
        if command == [
            "gh",
            "api",
            "repos/joshyorko/actions/actions/workflows/actions_runtime_pypi_release.yml",
            "--jq",
            "{id,path,state}",
        ]:
            result.stdout = workflow_response
        elif command[1:3] == ["run", "view"]:
            result.stdout = '{"headSha":"good-sha","headBranch":"actions-runtime-1.0.0","workflowName":"Actions Runtime PYPI Release","workflowDatabaseId":333870965,"event":"push","conclusion":"success"}'
        elif command[1:3] == [
            "api",
            "repos/joshyorko/actions/actions/runs/123/artifacts",
        ]:
            result.stdout = '{"artifactExpired":false}'
        return result

    monkeypatch.setattr(publisher.subprocess, "run", fake_run)
    monkeypatch.setattr(publisher, "verify_artifacts", lambda directory: ["artifact"])
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "publish_verified_runtime.py",
            "--run-id",
            "123",
            "--repo",
            "joshyorko/actions",
            "--ref",
            "actions-runtime-1.0.0",
            "--sha",
            "good-sha",
            "--dry-run",
        ],
    )
    with pytest.raises((RuntimeError, json.JSONDecodeError)):
        publisher.main()
    assert all(command[1:3] != ["run", "download"] for command in calls)


def test_runtime_publisher_proceeds_with_canonical_workflow_id(monkeypatch, tmp_path):
    publisher = load_publisher()
    calls = []

    class Result:
        stdout = ""

    def fake_run(command, **kwargs):
        calls.append(command)
        result = Result()
        if command == [
            "gh",
            "api",
            "repos/joshyorko/actions/actions/workflows/actions_runtime_pypi_release.yml",
            "--jq",
            "{id,path,state}",
        ]:
            result.stdout = '{"id":333870965,"path":".github/workflows/actions_runtime_pypi_release.yml","state":"active"}'
        elif command[1:3] == ["run", "view"]:
            result.stdout = '{"headSha":"good-sha","headBranch":"actions-runtime-1.0.0","workflowName":"Actions Runtime PYPI Release","workflowDatabaseId":333870965,"event":"push","conclusion":"success"}'
        elif command[1:3] == [
            "api",
            "repos/joshyorko/actions/actions/runs/123/artifacts",
        ]:
            result.stdout = '{"artifactExpired":false}'
        elif command[1:3] == ["run", "download"]:
            tmp_path.mkdir(exist_ok=True)
        return result

    monkeypatch.setattr(publisher.subprocess, "run", fake_run)
    monkeypatch.setattr(publisher, "verify_artifacts", lambda directory: ["artifact"])
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "publish_verified_runtime.py",
            "--run-id",
            "123",
            "--repo",
            "joshyorko/actions",
            "--ref",
            "actions-runtime-1.0.0",
            "--sha",
            "good-sha",
            "--dry-run",
        ],
    )
    assert publisher.main() == 0
    assert any(command[1:3] == ["run", "download"] for command in calls)


def test_binary_release_matrix_has_no_retired_aws_delivery_permissions():
    generator = (WORKFLOWS / "_gen_workflows.py").read_text()
    binary = (WORKFLOWS / "actions_runtime_binary_release.yml").read_text()
    assert '"name": "linux"' in generator
    assert "aws-actions/configure-aws-credentials" not in generator
    assert "aws-actions/configure-aws-credentials" not in binary
    assert "id-token: write" not in binary
    assert "cdn.sema4.ai" not in binary
    assert "s3://robocorp-action-server-build-drop-box" not in binary
    assert "::set-output" not in binary
    assert "matrix.name" not in binary or "name:" in binary


@pytest.mark.parametrize("platform", ["macos-26", "windows-2022"])
@pytest.mark.parametrize("configured", ["absent", "complete", "partial"])
def test_optional_native_signing_executes_policy(tmp_path, platform, configured):
    generator = load_workflow_generator()
    step = generator.ActionServerRuntimeRecovery().build_action_server_binary_cross_platform()[
        0
    ]
    keys = (
        [
            "MACOS_SIGNING_CERT",
            "MACOS_SIGNING_CERT_PASSWORD",
            "MACOS_SIGNING_CERT_NAME",
            "APPLEID",
            "APPLETEAMID",
            "APPLEIDPASS",
        ]
        if platform == "macos-26"
        else [
            "VAULT_URL",
            "CLIENT_ID",
            "TENANT_ID",
            "CLIENT_SECRET",
            "CERTIFICATE_NAME",
        ]
    )
    output = tmp_path / "output"
    env = {
        "PATH": os.environ["PATH"],
        "SIGNING_OS": platform,
        "SIGNING_EVENT": "push",
        "GITHUB_OUTPUT": str(output),
    }
    for key in (
        keys
        if configured == "complete"
        else keys[:1]
        if configured == "partial"
        else []
    ):
        env[key] = "test-value"
    result = subprocess.run(
        ["bash", "-c", step["run"]], env=env, capture_output=True, text=True
    )
    if configured == "partial":
        assert result.returncode != 0
        assert "partial signing credentials" in result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert (
            output.read_text().strip()
            == f"signed={str(configured == 'complete').lower()}"
        )


def test_binary_release_uses_explicit_tag_asset_names():
    binary = (WORKFLOWS / "actions_runtime_binary_release.yml").read_text()

    assert "$tag-" not in binary
    assert "asset_name: ${{ github.ref_name }}-linux64" in binary
    assert "asset_name: ${{ github.ref_name }}-macos-arm64" in binary
    assert "asset_name: ${{ github.ref_name }}-windows64.exe" in binary


def test_binary_release_publishes_downloadable_checksum_manifest(tmp_path):
    binary = yaml.safe_load(
        (WORKFLOWS / "actions_runtime_binary_release.yml").read_text()
    )
    release_steps = binary["jobs"]["release"]["steps"]
    inventory = next(
        step["run"]
        for step in release_steps
        if step.get("name") == "Verify Runtime binary inventory"
    )
    checksum_upload = next(
        step
        for step in release_steps
        if step.get("name") == "Upload Runtime SHA-256 manifest"
    )

    assert '"${tag}-sha256.txt"' in inventory
    assert "${tag}-linux64" in inventory
    assert "${tag}-macos-arm64" in inventory
    assert "${tag}-windows64.exe" in inventory
    assert checksum_upload["with"]["asset_name"] == "${{ github.ref_name }}-sha256.txt"
    assert checksum_upload["with"]["overwrite"] is False

    for relative_path in (
        "linux64/action-server",
        "linuxarm64/action-server",
        "macos-arm64/action-server",
        "windows64/action-server.exe",
    ):
        path = tmp_path / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(relative_path.encode())
    env = os.environ.copy()
    env["GITHUB_REF_NAME"] = "actions-runtime-1.0.3"
    result = run_shell_step(inventory, tmp_path, env)
    assert result.returncode == 0, result.stderr

    expected = sorted(
        (
            hashlib.sha256(relative_path.encode()).hexdigest(),
            f"actions-runtime-1.0.3-{asset_suffix}",
        )
        for relative_path, asset_suffix in (
            ("linux64/action-server", "linux64"),
            ("linuxarm64/action-server", "linuxarm64"),
            ("macos-arm64/action-server", "macos-arm64"),
            ("windows64/action-server.exe", "windows64.exe"),
        )
    )
    assert (tmp_path / "actions-runtime-1.0.3-sha256.txt").read_text().splitlines() == [
        f"{digest}  {filename}" for digest, filename in expected
    ]


def test_runtime_recovery_workflow_is_immutable_and_dispatch_only():
    generator = repository_text(".github/workflows/_gen_workflows.py")
    recovery_text = repository_text(".github/workflows/actions_runtime_recovery.yml")
    assert "class ActionServerRuntimeRecovery" in generator
    workflow = yaml.safe_load(recovery_text)
    assert workflow

    dispatch = workflow["on"]["workflow_dispatch"]
    inputs = dispatch["inputs"]
    assert inputs["release_ref"] == {
        "description": "Immutable actions-runtime release tag",
        "required": True,
        "type": "string",
    }
    assert inputs["release_sha"] == {
        "description": "Full 40-hex commit resolved by the release tag",
        "required": True,
        "type": "string",
    }
    assert inputs["pypi_source_run_id"]["default"] == "31755673247"
    assert inputs["pypi_source_workflow_id"]["default"] == "333870965"

    jobs = workflow["jobs"]
    assert set(jobs) == {"validate", "pypi-recovery", "binary-build", "binary-release"}
    for job_name in jobs:
        steps = jobs[job_name]["steps"]
        step_names = [step.get("name") for step in steps]
        assert {
            step.get("with", {}).get("ref")
            for step in steps
            if step.get("name") == "Checkout merged recovery code"
        } == {"${{ github.workflow_sha }}"}
        assert {
            step.get("with", {}).get("ref")
            for step in steps
            if step.get("name") == "Checkout immutable release source"
        } == {"${{ inputs.release_sha }}"}
        assert step_names.index(
            "Verify immutable tag, ancestry, and package version"
        ) < step_names.index("Install devutils requirements")

    source_guard = next(
        step["run"]
        for step in jobs["validate"]["steps"]
        if step.get("name") == "Verify immutable tag, ancestry, and package version"
    )
    assert "refs/tags/$RELEASE_REF:refs/tags/$RELEASE_REF" in source_guard
    assert "refs/heads/community:refs/remotes/origin/community" in source_guard
    assert 'rev-parse "refs/tags/$RELEASE_REF^{commit}"' in source_guard
    assert (
        'merge-base --is-ancestor "$RELEASE_SHA" refs/remotes/origin/community'
        in source_guard
    )
    version_guard = next(
        step["run"]
        for step in jobs["validate"]["steps"]
        if step.get("name") == "Verify immutable Runtime source version"
    )
    assert (
        "package_version=$(uv run --no-project --python 3.12 poetry version --short)"
        in version_guard
    )

    retained_names = [
        step["name"].removeprefix("Download retained ")
        for step in jobs["pypi-recovery"]["steps"]
        if step.get("name", "").startswith("Download retained")
    ]
    assert retained_names == [
        "action-server-dist",
        "Linux-wheels",
        "macOS-wheels",
        "Windows-wheels",
    ]
    assert any(
        step.get("with", {}).get("name") == "actions-runtime-dist"
        for step in jobs["pypi-recovery"]["steps"]
    )
    assert "PYPI_TOKEN" not in "\n".join(
        str(step) for step in jobs["pypi-recovery"]["steps"]
    )
    assert "twine upload" not in recovery_text
    assert (
        'test "$(git -C recovery-code rev-parse refs/remotes/origin/community)" = "$WORKFLOW_SHA"'
        in recovery_text
    )

    binary_artifact_names = [
        step["with"]["name"]
        for step in jobs["binary-build"]["steps"]
        if step.get("name")
        == "Upload artifact: release-source/action_server/dist/final/*"
    ]
    assert binary_artifact_names == ["actions-runtime-binary-${{ matrix.name }}"]
    assert {
        step["with"]["name"]
        for step in jobs["binary-release"]["steps"]
        if step.get("name", "").startswith("Download immutable")
    } == {
        "actions-runtime-binary-linux",
        "actions-runtime-binary-macos",
        "actions-runtime-binary-windows",
    }
    assert "${RELEASE_REF}-linux64" in recovery_text
    assert "${RELEASE_REF}-macos-arm64" in recovery_text
    assert "${RELEASE_REF}-windows64.exe" in recovery_text
    assert "gh release" in recovery_text

    signing_check = next(
        step
        for step in jobs["binary-build"]["steps"]
        if step.get("name") == "Check signing availability"
    )
    signed = next(
        step
        for step in jobs["binary-build"]["steps"]
        if step.get("name") == "Build binary (signed)"
    )
    unsigned = next(
        step
        for step in jobs["binary-build"]["steps"]
        if step.get("name") == "Build binary (unsigned)"
    )
    assert signing_check["shell"] == "bash"
    assert set(signing_check["env"]) >= {
        "SIGNING_EVENT",
        "SIGNING_OS",
        "MACOS_SIGNING_CERT",
        "VAULT_URL",
    }
    assert "[ -n" not in signed["run"] + unsigned["run"]
    assert signed["if"] == "${{ steps.signing.outputs.signed == 'true' }}"
    assert unsigned["if"] == "${{ steps.signing.outputs.signed != 'true' }}"


def test_runtime_publisher_validates_recovery_identity_and_display_title():
    publisher = load_publisher()
    release_sha = "4" * 40
    recovery_sha = "f" * 40
    metadata = {
        "headSha": recovery_sha,
        "headBranch": "community",
        "workflowName": "Actions Runtime Recovery",
        "workflowDatabaseId": 444444444,
        "event": "workflow_dispatch",
        "conclusion": "success",
        "artifactExpired": False,
        "displayTitle": f"Runtime recovery: actions-runtime-1.0.0 @ {release_sha}",
    }
    publisher.validate_recovery_run(
        metadata,
        sha=release_sha,
        ref="actions-runtime-1.0.0",
        workflow_id=444444444,
    )
    for field, value in (
        ("headBranch", "factory/other"),
        ("event", "push"),
        ("conclusion", "failure"),
        ("displayTitle", "Runtime recovery: actions-runtime-1.0.0 @ wrong"),
    ):
        with pytest.raises(RuntimeError):
            publisher.validate_recovery_run(
                metadata | {field: value},
                sha=release_sha,
                ref="actions-runtime-1.0.0",
                workflow_id=444444444,
            )


@pytest.mark.parametrize(
    "display_title",
    [
        pytest.param("missing", id="missing"),
        pytest.param(None, id="null"),
        pytest.param(123, id="non-string"),
        pytest.param("Runtime recovery: actions-runtime-1.0.0 @ wrong", id="mismatch"),
    ],
)
def test_recovery_run_requires_exact_supported_display_title(display_title):
    publisher = load_publisher()
    metadata = {
        "headSha": "f" * 40,
        "headBranch": "community",
        "workflowName": "Actions Runtime Recovery",
        "workflowDatabaseId": 444444444,
        "event": "workflow_dispatch",
        "conclusion": "success",
        "artifactExpired": False,
    }
    if display_title != "missing":
        metadata["displayTitle"] = display_title
    with pytest.raises(RuntimeError, match="title"):
        publisher.validate_recovery_run(
            metadata,
            sha="4" * 40,
            ref="actions-runtime-1.0.0",
            workflow_id=444444444,
        )


def test_recovery_workflow_admits_only_merged_community_workflow_code():
    generator = (WORKFLOWS / "_gen_workflows.py").read_text()
    recovery = (WORKFLOWS / "actions_runtime_recovery.yml").read_text()
    for text in (generator, recovery):
        assert "github.workflow_ref" in text
        assert "refs/heads/community" in text
        assert "github.workflow_sha" in text
        assert "refs/remotes/origin/community" in text
    assert (
        "joshyorko/actions/.github/workflows/actions_runtime_recovery.yml@refs/heads/community"
        in generator
    )


def test_binary_recovery_admission_runs_from_workspace_root_before_release_checkout():
    workflow = yaml.safe_load((WORKFLOWS / "actions_runtime_recovery.yml").read_text())
    binary = workflow["jobs"]["binary-build"]
    assert (
        binary["defaults"]["run"]["working-directory"] == "release-source/action_server"
    )
    steps = binary["steps"]
    admission_index = next(
        index
        for index, step in enumerate(steps)
        if step.get("name") == "Admit only merged community recovery code"
    )
    release_checkout_index = next(
        index
        for index, step in enumerate(steps)
        if step.get("name") == "Checkout immutable release source"
    )
    admission = steps[admission_index]
    assert admission["working-directory"] == "."
    assert admission["shell"] == "bash"
    assert admission_index < release_checkout_index


def test_pypi_recovery_admission_is_auditable_and_fail_closed():
    recovery = (WORKFLOWS / "actions_runtime_recovery.yml").read_text()
    expected = [
        {
            "id": 9202638277,
            "name": "action-server-dist",
            "size_in_bytes": 848656,
            "digest": "sha256:e68002161c7c05c7558339816733e56fc953fd8fe1bbf02f99f1f70c4a575072",
        },
        {
            "id": 9202661215,
            "name": "Linux-wheels",
            "size_in_bytes": 26180637,
            "digest": "sha256:e63ebadb20107adba8a6c76489105339337c1406db96ff328161dda9baf0c34e",
        },
        {
            "id": 9202659672,
            "name": "macOS-wheels",
            "size_in_bytes": 24523055,
            "digest": "sha256:5bba95082475ec10810edc3cf51a7a905ac135fd3fc58246be0f0244b53e281e",
        },
        {
            "id": 9202679653,
            "name": "Windows-wheels",
            "size_in_bytes": 21134688,
            "digest": "sha256:24daf1623d5b770b877b6e6d0b590b90b7b6d75f258b39cc1a20e30ca584f359",
        },
    ]
    validation = next(
        step["run"]
        for step in yaml.safe_load(recovery)["jobs"]["pypi-recovery"]["steps"]
        if step.get("name") == "Validate retained failed-run PyPI components"
    )
    assert "Accept: application/vnd.github+json" in validation
    assert "X-GitHub-Api-Version: 2022-11-28" in validation
    assert "workflow_run_id" in validation
    assert "raw metadata withheld" in validation
    assert "jq -c '[.artifacts[]? | {id,name" not in validation
    assert "sort_by(.name)" not in validation

    def payload(items):
        return {"artifacts": items}

    base = [
        item | {"expired": False, "workflow_run": {"id": 31755673247}}
        for item in expected
    ]
    fixtures = [("reordered", list(reversed(base)), True)]
    for label, replacement in (
        ("extra", base + [base[0] | {"name": "unexpected"}]),
        (
            "extra-wrong-run",
            base + [base[0] | {"name": "unexpected", "workflow_run": {"id": 9}}],
        ),
        ("missing", base[:-1]),
        (
            "missing-run",
            base[:1]
            + [{key: value for key, value in base[1].items() if key != "workflow_run"}]
            + base[2:],
        ),
        ("duplicate", base[:-1] + [base[0]]),
        ("wrong", base[:1] + [base[1] | {"digest": "sha256:wrong"}] + base[2:]),
        (
            "omitted-id",
            base[:1]
            + [{key: value for key, value in base[1].items() if key != "id"}]
            + base[2:],
        ),
        ("null-name", base[:1] + [base[1] | {"name": None}] + base[2:]),
        ("wrong-size", base[:1] + [base[1] | {"size_in_bytes": 1}] + base[2:]),
        ("null-digest", base[:1] + [base[1] | {"digest": None}] + base[2:]),
        ("expired", base[:1] + [base[1] | {"expired": True}] + base[2:]),
        (
            "wrong-workflow",
            base[:1] + [base[1] | {"workflow_run": {"id": 9}}] + base[2:],
        ),
        (
            "string-workflow-id",
            base[:1] + [base[1] | {"workflow_run": {"id": "31755673247"}}] + base[2:],
        ),
        (
            "null-workflow-id",
            base[:1] + [base[1] | {"workflow_run": {"id": None}}] + base[2:],
        ),
        (
            "object-workflow-id",
            base[:1]
            + [base[1] | {"workflow_run": {"id": {"value": 31755673247}}}]
            + base[2:],
        ),
        (
            "fractional-artifact-id",
            base[:1] + [base[1] | {"id": 9202661215.5}] + base[2:],
        ),
        ("fractional-size", base[:1] + [base[1] | {"size_in_bytes": 1.5}] + base[2:]),
        ("malformed-artifact", base[:1] + [None] + base[2:]),
        (
            "malformed-workflow-run",
            base[:1] + [base[1] | {"workflow_run": None}] + base[2:],
        ),
        (
            "url-shaped-name",
            base[:1]
            + [base[1] | {"name": "https://token.example/unsafe?secret=redacted"}]
            + base[2:],
        ),
    ):
        fixtures.append((label, replacement, False))

    jq_filter = re.search(r"jq_filter='(.*?)'\nif ! jq", validation, re.DOTALL).group(1)
    for label, items, should_pass in fixtures:
        result = subprocess.run(
            [
                "jq",
                "-e",
                "--argjson",
                "expected",
                json.dumps(expected),
                "--argjson",
                "run",
                "31755673247",
                jq_filter,
            ],
            input=json.dumps(payload(items)),
            text=True,
            capture_output=True,
            check=False,
        )
        assert (result.returncode == 0) is should_pass, label

    unsafe_name = "https://token.example/unsafe?secret=redacted"
    assert unsafe_name not in validation


def test_recovery_reuses_pinned_artifact_ids_and_digests_without_clobber():
    generator = (WORKFLOWS / "_gen_workflows.py").read_text()
    recovery = (WORKFLOWS / "actions_runtime_recovery.yml").read_text()
    for text in (generator, recovery):
        assert "31755673247" in text
        assert "run_attempt" in text
        assert "artifact_id" in text or "ARTIFACT_ID" in text or "artifact-id" in text
        assert "sha256" in text
    assert "run-id: ${{ inputs.pypi_source_run_id }}" not in recovery
    assert "actions/artifacts/$ARTIFACT_ID/zip" in recovery
    assert "--clobber" not in generator
    assert "--clobber" not in recovery


def test_recovery_generator_and_generated_digest_are_identical():
    generator = (WORKFLOWS / "_gen_workflows.py").read_text()
    recovery = (WORKFLOWS / "actions_runtime_recovery.yml").read_text()
    digest = "sha256:5bba95082475ec10810edc3cf51a7a905ac135fd3fc58246be0f0244b53e281e"
    stale = "sha256:5bba95082475ec108a6c764891a7a905ac135fd3fc58246be0f0244b53e281e"
    assert digest in generator and digest in recovery
    assert stale not in generator and stale not in recovery


def test_recovery_download_hashes_and_safely_extracts_archives():
    generator = (WORKFLOWS / "_gen_workflows.py").read_text()
    assert "sha256sum /tmp/runtime-artifact.zip" in generator
    assert "zipfile.ZipFile" in generator
    assert "PurePosixPath" in generator
    assert "path.is_absolute()" in generator
    assert '".." in path.parts' in generator
    assert "stat.S_IFMT" in generator
    assert 'open(target, "xb")' in generator


def test_recovery_rejects_duplicate_directory_members_before_creation():
    generator = (WORKFLOWS / "_gen_workflows.py").read_text()
    assert "seen_members = set()" in generator
    assert "if canonical_name in seen_members:" in generator


def test_recovery_rejects_normalized_archive_member_aliases():
    generator = (WORKFLOWS / "_gen_workflows.py").read_text()
    assert "posixpath.normpath(member.filename)" in generator
    assert "seen_members.add(canonical_name)" in generator


def test_recovery_partial_draft_uploads_only_missing_assets_and_rejects_conflicts():
    generator = (WORKFLOWS / "_gen_workflows.py").read_text()
    assert "test \"$(jq -r '.draft'" in generator
    assert 'gh release upload "$RELEASE_REF" "release-assets/$name"' in generator
    assert 'test "$existing_digest" = "sha256:$digest"' in generator
    assert "actual_names=$(jq -r" in generator
    assert 'gh release upload "$RELEASE_REF" release-assets/*' in generator


def test_recovery_fresh_draft_uses_the_same_final_manifest_gate_before_publish():
    generator = (WORKFLOWS / "_gen_workflows.py").read_text()
    publish = generator[
        generator.index('name": "Create or update the complete GitHub release') :
    ]
    fresh_branch = publish[
        publish.rindex("\nelse\n") : publish.index("\nfi\n", publish.rindex("\nelse\n"))
    ]
    final_edit = publish.index('gh release edit "$RELEASE_REF" --draft=false')
    finalization = publish[:final_edit]
    assert finalization.rfind(
        'release_json=$(gh api "repos/$GITHUB_REPOSITORY/releases/$release_id")'
    ) > finalization.rfind("fi")
    assert (
        'test "$(jq -r \'.target_commitish\' <<<"$release_json")" = "$RELEASE_SHA"'
        in finalization
    )
    assert 'test "$(jq -r \'.draft\' <<<"$release_json")" = "true"' in finalization
    assert 'test "$actual_names" = "$expected_names"' in finalization
    assert (
        "([.assets[] | {name,digest}] | sort_by(.name)) == ($expected | sort_by(.name))"
        in finalization
    )
    assert 'gh release upload "$RELEASE_REF" release-assets/*' in fresh_branch
    assert 'gh release edit "$RELEASE_REF" --draft=false' not in fresh_branch
    assert publish.count('gh release edit "$RELEASE_REF" --draft=false') == 1


def test_recovery_normalizes_only_the_three_native_binaries(tmp_path):
    recovery = load_workflow_generator().ActionServerRuntimeRecovery()
    binaries = {
        "linux/action-server": b"linux",
        "macos/action-server": b"macos",
        "windows/action-server.exe": b"windows",
    }
    for relative_path, contents in binaries.items():
        path = tmp_path / "binaries" / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents)

    env = os.environ.copy()
    env["RELEASE_REF"] = "actions-runtime-1.0.3"
    result = run_shell_step(recovery.binary_release_normalize()["run"], tmp_path, env)

    assert result.returncode == 0, result.stderr
    assert sorted(path.name for path in (tmp_path / "release-assets").iterdir()) == [
        "actions-runtime-1.0.3-linux64",
        "actions-runtime-1.0.3-macos-arm64",
        "actions-runtime-1.0.3-windows64.exe",
    ]


@pytest.mark.parametrize(
    "state",
    ["fresh", "draft", "published", "list-error", "bad-hash", "extra-checksum"],
)
def test_recovery_publication_outside_checkout(tmp_path, state):
    """Exercise the actual shell with draft tag lookup unavailable."""
    import hashlib

    assets = tmp_path / "release-assets"
    assets.mkdir()
    expected = []
    for platform in ("linux", "macos", "windows"):
        name = f"runtime-{platform}"
        (assets / name).write_bytes(platform.encode())
        expected.append(
            {
                "name": name,
                "digest": "sha256:" + hashlib.sha256(platform.encode()).hexdigest(),
            }
        )
        receipt = tmp_path / "native-signing" / platform
        receipt.mkdir(parents=True)
        (receipt / "signing-status.txt").write_text("false\n")
    release = {
        "id": 42,
        "tag_name": "actions-runtime-1.0.1",
        "target_commitish": "a" * 40,
        "draft": state != "published",
        "assets": expected,
    }
    if state == "bad-hash":
        release["assets"][0]["digest"] = "sha256:" + "0" * 64
    if state == "extra-checksum":
        release["assets"].append(
            {
                "name": "actions-runtime-1.0.1-sha256.txt",
                "digest": "sha256:" + hashlib.sha256(b"checksum").hexdigest(),
            }
        )
    (tmp_path / "state.json").write_text(
        json.dumps(None if state == "fresh" else release)
    )
    fake = tmp_path / "gh"
    fake.write_text(
        f"#!{sys.executable}\n"
        + """import hashlib, json, pathlib, sys
a = sys.argv[1:]
p = pathlib.Path("state.json")
r = json.loads(p.read_text())
with open("calls", "a") as f: f.write(json.dumps(a) + "\\n")
if a[0] == "api":
    endpoint = a[-1]
    if "--paginate" in a:
        if pathlib.Path("list-error").exists(): sys.exit(1)
        print(json.dumps([[r] if r else []]))
    elif endpoint == "repos/joshyorko/actions/releases/42": print(json.dumps(r))
    else: sys.exit(1)
elif a[0] == "release":
    assert "--repo" in a and a[a.index("--repo") + 1] == "joshyorko/actions"
    if a[1] == "create":
        assert r is None
        r = {"id":42,"tag_name":a[2],"target_commitish":a[a.index("--target")+1],"draft":True,"assets":[]}
    elif a[1] == "upload":
        for file in a[3:a.index("--repo")]:
            q = pathlib.Path(file)
            r["assets"].append({"name":q.name,"digest":"sha256:"+hashlib.sha256(q.read_bytes()).hexdigest()})
    elif a[1] == "edit": r["draft"] = False
    else: sys.exit(1)
    p.write_text(json.dumps(r))
else: sys.exit(1)
"""
    )
    fake.chmod(0o755)
    if state == "list-error":
        (tmp_path / "list-error").touch()
    step = (
        load_workflow_generator().ActionServerRuntimeRecovery().binary_release_publish()
    )
    env = {
        "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
        "GITHUB_REPOSITORY": "joshyorko/actions",
        "RELEASE_REF": "actions-runtime-1.0.1",
        "RELEASE_SHA": "a" * 40,
    }
    result = subprocess.run(
        ["bash", "-c", step["run"]],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    calls = [json.loads(line) for line in (tmp_path / "calls").read_text().splitlines()]
    edits = [call for call in calls if call[:2] == ["release", "edit"]]
    if state in ("fresh", "draft"):
        assert result.returncode == 0, result.stderr
        assert len(edits) == 1
        assert json.loads((tmp_path / "state.json").read_text())["draft"] is False
    else:
        assert result.returncode != 0
        assert not edits
    if state == "extra-checksum":
        assert not any(call[0] == "release" for call in calls)
        assert not any("--clobber" in call for call in calls)
    assert not any("/releases/tags/" in arg for call in calls for arg in call)


@pytest.mark.parametrize("job_name", ["build-sdist", "build-wheels"])
def test_generated_pypi_oauth_builds_are_offline_for_both_events(job_name):
    workflow = yaml.safe_load(
        repository_text(".github/workflows/actions_runtime_pypi_release.yml")
    )
    assert workflow["permissions"] == {"contents": "read"}
    assert "pull_request_target" not in workflow["on"]
    steps = workflow["jobs"][job_name]["steps"]
    oauth_steps = [step for step in steps if "OAuth2 config" in step.get("name", "")]
    assert len(oauth_steps) == 2
    release, canary = oauth_steps
    assert release["name"] == "Build OAuth2 config"
    assert release["if"] == "github.event_name == 'push'"
    assert release["env"] == {}
    assert canary["name"] == "Build OAuth2 config (PR)"
    assert canary["if"] == "github.event_name == 'pull_request'"
    assert canary.get("env") == {}
    assert canary["run"] == release["run"]
    assert "inv build-oauth2-config" in canary["run"]
    # Public OAuth packaging requires no cross-repository credentials.
    credential_steps = [step for step in steps if "GH_TOKEN" in step.get("env", {})]
    assert credential_steps == []
    generated = load_workflow_generator().ActionServerPyPiRelease().full
    assert generated == workflow


def test_generated_recovery_is_rendered_and_byte_identical_to_generator(tmp_path):
    generator = load_workflow_generator()
    workflow = generator.ActionServerRuntimeRecovery()
    original_dir = generator.CURDIR
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(generator, "CURDIR", tmp_path)
            workflow.generate()
            rendered = (tmp_path / "actions_runtime_recovery.yml").read_bytes()
    finally:
        generator.CURDIR = original_dir
    assert rendered == (WORKFLOWS / "actions_runtime_recovery.yml").read_bytes()
    assert not rendered.endswith(b"\n\n")


def test_generated_recovery_has_no_trailing_blank_line():
    assert (
        not (WORKFLOWS / "actions_runtime_recovery.yml").read_bytes().endswith(b"\n\n")
    )


def test_generated_recovery_run_blocks_are_bash_syntax_valid():
    workflow = yaml.safe_load((WORKFLOWS / "actions_runtime_recovery.yml").read_text())
    blocks = []
    for job in workflow["jobs"].values():
        blocks.extend(step["run"] for step in job["steps"] if "run" in step)
    assert blocks
    for block in blocks:
        normalized = re.sub(r"\$\{\{.*?\}\}", "placeholder", block)
        result = subprocess.run(
            ["bash", "-n"], input=normalized, text=True, capture_output=True
        )
        assert result.returncode == 0, result.stderr


def test_runtime_publisher_accepts_successful_recovery_without_rebuilding(
    monkeypatch, tmp_path
):
    publisher = load_publisher()
    release_sha = "4" * 40
    recovery_sha = "f" * 40
    calls = []

    class Result:
        stdout = ""

    def fake_run(command, **kwargs):
        calls.append(command)
        result = Result()
        if command[:3] == ["gh", "run", "view"]:
            result.stdout = json.dumps(
                {
                    "headSha": recovery_sha,
                    "headBranch": "community",
                    "workflowName": "Actions Runtime Recovery",
                    "workflowDatabaseId": 444444444,
                    "event": "workflow_dispatch",
                    "conclusion": "success",
                    "displayTitle": f"Runtime recovery: actions-runtime-1.0.0 @ {release_sha}",
                }
            )
        elif command == [
            "gh",
            "api",
            "repos/joshyorko/actions/actions/workflows/actions_runtime_pypi_release.yml",
            "--jq",
            "{id,path,state}",
        ]:
            result.stdout = '{"id":333870965,"path":".github/workflows/actions_runtime_pypi_release.yml","state":"active"}'
        elif command == [
            "gh",
            "api",
            "repos/joshyorko/actions/actions/workflows/actions_runtime_recovery.yml",
            "--jq",
            "{id,path,state}",
        ]:
            result.stdout = '{"id":444444444,"path":".github/workflows/actions_runtime_recovery.yml","state":"active"}'
        elif command[1:3] == [
            "api",
            "repos/joshyorko/actions/actions/runs/123/artifacts",
        ]:
            result.stdout = '{"artifactExpired":false}'
        elif command[1:3] == ["run", "download"]:
            tmp_path.mkdir(exist_ok=True)
        return result

    monkeypatch.setattr(publisher.subprocess, "run", fake_run)
    monkeypatch.setattr(publisher, "verify_artifacts", lambda directory: ["artifact"])
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "publish_verified_runtime.py",
            "--run-id",
            "123",
            "--repo",
            "joshyorko/actions",
            "--ref",
            "actions-runtime-1.0.0",
            "--sha",
            release_sha,
            "--dry-run",
        ],
    )
    assert publisher.main() == 0
    assert any(command[1:3] == ["run", "download"] for command in calls)
    assert not any(
        "poetry" in part or "build" in part for command in calls for part in command
    )


def test_runtime_publisher_rejects_recovery_title_mismatch_before_download(monkeypatch):
    publisher = load_publisher()
    release_sha = "4" * 40
    recovery_sha = "f" * 40
    calls = []

    class Result:
        stdout = ""

    def fake_run(command, **kwargs):
        calls.append(command)
        result = Result()
        if command[:3] == ["gh", "run", "view"]:
            result.stdout = json.dumps(
                {
                    "headSha": recovery_sha,
                    "headBranch": "community",
                    "workflowName": "Actions Runtime Recovery",
                    "workflowDatabaseId": 444444444,
                    "event": "workflow_dispatch",
                    "conclusion": "success",
                    "displayTitle": "Runtime recovery: actions-runtime-1.0.0 @ wrong",
                }
            )
        elif command == [
            "gh",
            "api",
            "repos/joshyorko/actions/actions/workflows/actions_runtime_pypi_release.yml",
            "--jq",
            "{id,path,state}",
        ]:
            result.stdout = '{"id":333870965,"path":".github/workflows/actions_runtime_pypi_release.yml","state":"active"}'
        elif command == [
            "gh",
            "api",
            "repos/joshyorko/actions/actions/workflows/actions_runtime_recovery.yml",
            "--jq",
            "{id,path,state}",
        ]:
            result.stdout = '{"id":444444444,"path":".github/workflows/actions_runtime_recovery.yml","state":"active"}'
        return result

    monkeypatch.setattr(publisher.subprocess, "run", fake_run)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "publish_verified_runtime.py",
            "--run-id",
            "123",
            "--repo",
            "joshyorko/actions",
            "--ref",
            "actions-runtime-1.0.0",
            "--sha",
            release_sha,
            "--dry-run",
        ],
    )
    with pytest.raises(RuntimeError, match="title"):
        publisher.main()
    assert all(command[1:3] != ["run", "download"] for command in calls)


@pytest.mark.parametrize("version,count", [("1.1.1", 7), ("1.1.2", 9)])
def test_versioned_inventory_requires_arm64_without_changing_historical_bundles(
    tmp_path, version, count
):
    publisher = load_publisher()
    (tmp_path / f"actions_runtime-{version}.tar.gz").write_bytes(b"sdist")
    for python, platform in publisher.wheel_rows(version=version):
        tags = publisher.EXPECTED_WHEEL_TAGS[(python, platform)]
        platforms = ".".join(sorted(tag.platform for tag in tags))
        (
            tmp_path
            / f"actions_runtime-{version}-cp{python}-cp{python}-{platforms}.whl"
        ).write_bytes(b"wheel")
    publisher.write_manifest(tmp_path)
    assert len(publisher.verify_artifacts(tmp_path)) == count
    if version == "1.1.2":
        next(tmp_path.glob("*cp313*aarch64.whl")).unlink()
        with pytest.raises(publisher.VerificationError, match="nine artifacts"):
            publisher.verify_artifacts(tmp_path)


def test_formal_arm64_lane_has_unique_bytes_and_real_rcc_consumer_gate():
    workflow = yaml.safe_load(
        (WORKFLOWS / "actions_runtime_pypi_release.yml").read_text()
    )
    steps = workflow["jobs"]["build-wheels"]["steps"]
    gate = next(
        step
        for step in steps
        if step.get("name") == "Qualify selected ARM64 wheels in real RCC environments"
    )
    assert "--rcc-consumers wheelhouse ." in gate["run"]
    assert "--verify-evidence wheelhouse arm64-wheel-evidence" in gate["run"]
    assert gate["if"] == "matrix.os == 'ubuntu-24.04-arm'"
    assert any("Linux-ARM64" in str(step.get("with", {}).get("name")) for step in steps)
    assert any(
        step.get("with", {}).get("name") == "runtime-arm64-wheel-acceptance"
        for step in steps
    )


@pytest.mark.parametrize("version", ["1.5.0", "1.6.0"])
def test_runtime_public_companion_profile(version):
    verifier = load_floor_verifier()
    profile = verifier.public_profile(version)
    assert {name: pkg["version"] for name, pkg in profile.items()} == {
        "actions-core": "1.1.2",
        "actions-http-helper": "1.0.3",
        "actions-work-items": "0.6.1",
    }
    assert profile["actions-work-items"]["sha256"] == (
        "8cf1bfa0358ec370aad2041077aa7ef9b009925f9d5e99a5866329782ad313a9"
    )


def test_release_examples_and_managed_ui_use_prepared_runtime():
    verifier = load_floor_verifier()
    runtime = ROOT / "action_server"
    version = verifier.RELEASE_RUNTIME
    companions = verifier.public_profile(version)
    invoice = json.loads(
        (runtime / "examples/invoice_reconciliation/template.json").read_text()
    )
    assert invoice["pins"]["actions-runtime"] == version
    for name in ("actions-core", "actions-work-items"):
        assert invoice["pins"][name] == companions[name]["version"]
    managed = json.loads(
        (runtime / "frontend/__tests__/fixtures/managed-ui.json").read_text()
    )
    for name in ("capabilities", "queues", "items", "item"):
        assert managed[name]["runtime_version"] == version
    assert (
        managed["capabilities"]["sdk_version"]
        == companions["actions-work-items"]["version"]
    )
