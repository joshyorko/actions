"""Verify a selected installed Runtime wheel and its public dependency floor."""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
import zipfile
from email.parser import BytesParser
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import url2pathname

EXPECTED_CORE = "1.0.2"
EXPECTED_HELPER = "1.0.3"
EXPECTED_RUNTIME = "1.0.4"
RELEASE_RUNTIME = "1.6.0"
EXPECTED_PUBLIC_PACKAGES = {
    "actions-core": {
        "version": EXPECTED_CORE,
        "url": "https://files.pythonhosted.org/packages/b6/ed/33c5999ac5e932434fcc5b392420efdf9b25922ca02a76622b856759ea16/actions_core-1.0.2-py3-none-any.whl",
        "sha256": "9d527edf540978172178894546add75f117f240786aec804cb75c308615a7e80",
    },
    "actions-http-helper": {
        "version": EXPECTED_HELPER,
        "url": "https://files.pythonhosted.org/packages/53/3b/cefc0608e6ec71697c60c68ede2efa306fd7d50b1736c4b6b094b3424dc6/actions_http_helper-1.0.3-py3-none-any.whl",
        "sha256": "46ed7ce0e0d3e2e05456d937b5b24bc9dfa0d7d4b98f8119b9fdf00d4fa7e9f9",
    },
}
EXPECTED_PUBLIC_PROFILES = {
    "1.0.4": {
        **EXPECTED_PUBLIC_PACKAGES,
        "actions-work-items": {
            "version": "0.4.4",
            "url": "https://files.pythonhosted.org/packages/87/0b/8f417d65e6e1fd85c158847f8858a1015c31042b24905cfb147d0a5d68b0/actions_work_items-0.4.4-py3-none-any.whl",
            "sha256": "488163817f3a2cb969744c1ad7332dc775318d0e755029639fd51d0bffe4ffc0",
        },
    },
    "1.3.0": {
        "actions-core": {
            "version": "1.1.2",
            "url": "https://files.pythonhosted.org/packages/dc/5e/0cec397afc8d28728bd152f8779a37edd4279f97099d6e37763e3f869547/actions_core-1.1.2-py3-none-any.whl",
            "sha256": "df358f853683006a78de33119d61225913cddea95ff5bfb426b7baed6e93bffa",
        },
        "actions-http-helper": EXPECTED_PUBLIC_PACKAGES["actions-http-helper"],
        "actions-work-items": {
            "version": "0.6.0",
            "url": "https://files.pythonhosted.org/packages/f2/ae/37f5718be4374e49b6a363e871a5866c024a0904d8010009b5ab7d2af6a7/actions_work_items-0.6.0-py3-none-any.whl",
            "sha256": "43bf0cbb11ae78f9e5acdc357a3702efd23b300d097e6977c1369b52adcd3a0f",
        },
    },
    "1.5.0": {
        "actions-core": {
            "version": "1.1.2",
            "url": "https://files.pythonhosted.org/packages/dc/5e/0cec397afc8d28728bd152f8779a37edd4279f97099d6e37763e3f869547/actions_core-1.1.2-py3-none-any.whl",
            "sha256": "df358f853683006a78de33119d61225913cddea95ff5bfb426b7baed6e93bffa",
        },
        "actions-http-helper": EXPECTED_PUBLIC_PACKAGES["actions-http-helper"],
        "actions-work-items": {
            "version": "0.6.1",
            "url": "https://files.pythonhosted.org/packages/a7/3e/46703eac3ffe855be37e45fd716c4147cb7a0bc5fc9fc9404663ca4a5fa2/actions_work_items-0.6.1-py3-none-any.whl",
            "sha256": "8cf1bfa0358ec370aad2041077aa7ef9b009925f9d5e99a5866329782ad313a9",
        },
    },
}
# The 1.6.0 release uses the same immutable public wheels as 1.5.0.
EXPECTED_PUBLIC_PROFILES["1.6.0"] = {
    name: dict(package) for name, package in EXPECTED_PUBLIC_PROFILES["1.5.0"].items()
}
# Published companion bases for candidate Runtime versions whose new companion
# SDK wheel is not yet on PyPI. Public-only verification (candidate_sdk=None)
# remains fail-closed until the companion SDK is published and pinned above.
CANDIDATE_PUBLISHED_BASE_PROFILES = {
    "1.4.0": {
        "actions-core": EXPECTED_PUBLIC_PROFILES["1.3.0"]["actions-core"],
        "actions-http-helper": EXPECTED_PUBLIC_PACKAGES["actions-http-helper"],
    },
}
REPO_ROOT = Path(__file__).resolve().parents[2]
OAUTH_INPUTS = {
    "actions_config": "actions-oauth-config.yaml",
    "default_user_config": "oauth-config.yaml",
}


def verify_oauth_input_binding(wheel: Path, project: Path) -> dict[str, str]:
    """Read generated literals without executing them and bind owned raw inputs."""
    try:
        with zipfile.ZipFile(wheel) as archive:
            source = archive.read("actions/server/_oauth2_config.py").decode("utf-8")
        values = {}
        for node in ast.parse(source).body:
            if (
                not isinstance(node, ast.Assign)
                or len(node.targets) != 1
                or not isinstance(node.targets[0], ast.Name)
                or node.targets[0].id not in {"FILE_CONTENTS", "INPUT_SHA256"}
                or node.targets[0].id in values
            ):
                raise ValueError("unexpected generated statement")
            values[node.targets[0].id] = ast.literal_eval(node.value)
    except (KeyError, UnicodeError, SyntaxError, ValueError) as error:
        raise RuntimeError(
            "OAuth2 generated module must contain two literal mappings"
        ) from error
    contents = {
        key: (project / "oauth2" / filename).read_bytes().decode("utf-8")
        for key, filename in OAUTH_INPUTS.items()
    }
    hashes = {
        filename: hashlib.sha256(contents[key].encode("utf-8")).hexdigest()
        for key, filename in OAUTH_INPUTS.items()
    }
    if values != {"FILE_CONTENTS": contents, "INPUT_SHA256": hashes}:
        raise RuntimeError("OAuth2 generated values differ from owned input bytes")
    return hashes


def verify_selected_runtime_origin(wheel: Path, direct_url: dict) -> None:
    """Require pip's installed origin to name the exact selected local archive."""
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    origin = urlsplit(direct_url.get("url", ""))
    if (
        origin.scheme != "file"
        or origin.netloc
        or Path(url2pathname(origin.path)).resolve() != wheel.resolve()
        or direct_url.get("archive_info", {}).get("hashes", {}).get("sha256") != digest
    ):
        raise RuntimeError("Installed origin differs from the selected Runtime wheel")


def validate_runtime_metadata(
    wheel: Path, *, expected_runtime: str = EXPECTED_RUNTIME
) -> None:
    with zipfile.ZipFile(wheel) as archive:
        paths = [
            name for name in archive.namelist() if name.endswith(".dist-info/METADATA")
        ]
        if len(paths) != 1:
            raise ValueError(f"Expected one Runtime wheel METADATA: {wheel.name}")
        metadata = BytesParser().parsebytes(archive.read(paths[0]))
    if metadata.get("Name") != "actions-runtime":
        raise ValueError(f"Unexpected distribution in {wheel.name}")
    if metadata.get("Version") != expected_runtime:
        raise ValueError(f"Unexpected Runtime version in {wheel.name}")


def _private_core_imports(source: str) -> list[int]:
    violations = []
    tree = ast.parse(source)
    importlib_names: set[str] = set()
    import_module_names: set[str] = set()
    builtin_module_names: set[str] = set()
    builtin_import_names = {"__import__"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            importlib_names.update(
                alias.asname or alias.name
                for alias in node.names
                if alias.name == "importlib"
            )
            importlib_names.update(
                "importlib"
                for alias in node.names
                if alias.name.startswith("importlib.") and alias.asname is None
            )
            builtin_module_names.update(
                alias.asname or alias.name
                for alias in node.names
                if alias.name == "builtins"
            )
        elif isinstance(node, ast.ImportFrom) and node.module == "importlib":
            import_module_names.update(
                alias.asname or alias.name
                for alias in node.names
                if alias.name == "import_module"
            )
        elif isinstance(node, ast.ImportFrom) and node.module == "builtins":
            builtin_import_names.update(
                alias.asname or alias.name
                for alias in node.names
                if alias.name == "__import__"
            )

    def static_string(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left, right = static_string(node.left), static_string(node.right)
            if left is not None and right is not None:
                return left + right
        return None

    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if (node.module or "").startswith("actions._") or (
                node.module == "actions"
                and any(alias.name.startswith("_") for alias in node.names)
            ):
                violations.append(node.lineno)
        elif isinstance(node, ast.Import):
            if any(alias.name.startswith("actions._") for alias in node.names):
                violations.append(node.lineno)
        elif isinstance(node, ast.Call):
            function = node.func
            builtin_import = (
                isinstance(function, ast.Name) and function.id in builtin_import_names
            ) or (
                isinstance(function, ast.Attribute)
                and function.attr == "__import__"
                and isinstance(function.value, ast.Name)
                and function.value.id in builtin_module_names
            )
            module_import = (
                isinstance(function, ast.Name) and function.id in import_module_names
            ) or (
                isinstance(function, ast.Attribute)
                and function.attr == "import_module"
                and isinstance(function.value, ast.Name)
                and function.value.id in importlib_names
            )
            if not builtin_import and not module_import:
                continue
            keywords = {keyword.arg: keyword.value for keyword in node.keywords}
            module = static_string(node.args[0] if node.args else keywords.get("name"))
            if module is None:
                continue
            if module_import and module.startswith("."):
                package = static_string(
                    keywords.get(
                        "package", node.args[1] if len(node.args) > 1 else None
                    )
                )
                if package and (
                    package.startswith("actions._")
                    or (package == "actions" and module.startswith("._"))
                ):
                    violations.append(node.lineno)
            elif module.startswith("actions._"):
                violations.append(node.lineno)
            elif builtin_import and module == "actions":
                fromlist = keywords.get(
                    "fromlist", node.args[3] if len(node.args) > 3 else None
                )
                if isinstance(fromlist, (ast.List, ast.Tuple)) and any(
                    (static_string(value) or "").startswith("_")
                    for value in fromlist.elts
                ):
                    violations.append(node.lineno)
    return violations


def _private_core_imports_in_file(path: Path) -> list[int]:
    return _private_core_imports(path.read_text(encoding="utf-8"))


def _private_core_imports_in_tree(root: Path) -> list[str]:
    violations: list[str] = []
    for path in sorted(root.rglob("*.py")):
        relative = path.relative_to(root).as_posix()
        violations.extend(
            f"{relative}:{line}" for line in _private_core_imports_in_file(path)
        )
    return violations


def _assert_runtime_wheel_python_members_match(
    wheel: Path, installed_members: dict[str, Path]
) -> list[tuple[str, Path, str]]:
    with zipfile.ZipFile(wheel) as archive:
        wheel_members = sorted(
            name for name in archive.namelist() if name.endswith(".py")
        )
        assert set(installed_members) == set(wheel_members), (
            "installed Runtime Python member inventory differs from selected wheel: "
            f"missing={sorted(set(wheel_members) - set(installed_members))}, "
            f"unexpected={sorted(set(installed_members) - set(wheel_members))}"
        )
        result = []
        for member in wheel_members:
            installed_path = installed_members[member].resolve()
            installed_bytes = installed_path.read_bytes()
            wheel_bytes = archive.read(member)
            installed_digest = hashlib.sha256(installed_bytes).hexdigest()
            wheel_digest = hashlib.sha256(wheel_bytes).hexdigest()
            assert installed_digest == wheel_digest, (
                f"installed Runtime member differs from selected wheel: {member} "
                f"installed={installed_digest} wheel={wheel_digest}"
            )
            result.append((member, installed_path, installed_digest))
    return result


def _assert_wheel_digest(wheel: Path, observed_digest: str, package_name: str) -> None:
    expected_digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    assert observed_digest == expected_digest, (
        f"{package_name} wheel SHA-256 differs for {wheel}: "
        f"observed={observed_digest} expected={expected_digest}"
    )


def _assert_installed_runtime_wheel_has_no_private_core_imports(
    wheel: Path,
    installed_members: dict[str, Path],
    *,
    prefix: Path,
    checkout: Path,
) -> list[tuple[str, Path, str]]:
    environment_root = prefix.resolve()
    checkout_root = checkout.resolve()
    resolved_members = {}
    for member, path in installed_members.items():
        resolved = path.resolve()
        assert resolved.is_relative_to(
            environment_root
        ), f"installed Runtime module is outside the clean environment: {resolved}"
        assert not resolved.is_relative_to(
            checkout_root
        ), f"installed Runtime module resolved into the checkout: {resolved}"
        resolved_members[member] = resolved
    bound_members = _assert_runtime_wheel_python_members_match(wheel, resolved_members)
    violations: list[str] = []
    for member, path, _ in bound_members:
        violations.extend(
            f"{member}:{line}" for line in _private_core_imports_in_file(path)
        )
    assert not violations, "Runtime imports Core-private modules:\n" + "\n".join(
        violations
    )
    return bound_members


def select_runtime_wheel(
    directory: Path, *, expected_runtime: str = EXPECTED_RUNTIME
) -> Path:
    candidates = []
    for wheel in sorted(directory.glob("actions_runtime-*.whl")):
        if "-cp312-" not in wheel.name:
            continue
        validate_runtime_metadata(wheel, expected_runtime=expected_runtime)
        candidates.append(wheel)
    if len(candidates) != 1:
        raise ValueError(
            f"Expected exactly one cp312 actions-runtime {expected_runtime} wheel in "
            f"{directory}, found {len(candidates)}"
        )
    return candidates[0]


def isolated_environment(source: dict[str, str] | None = None) -> dict[str, str]:
    environment = dict(os.environ if source is None else source)
    for name in ("PYTHONPATH", "PYTHONHOME", "PYTHONUSERBASE", "PYTHONSTARTUP"):
        environment.pop(name, None)
    environment["PYTHONNOUSERSITE"] = "1"
    return environment


def source_checkout_root(project: Path) -> Path:
    """Cover monorepo siblings without expanding an isolated /project to /."""
    project = project.resolve()
    parent = project.parent
    if (
        project.name == "action_server"
        and (parent / "AGENTS.md").is_file()
        and (parent / "actions/src").is_dir()
        and (parent / "actions-http-helper/src").is_dir()
    ):
        return parent
    return project


def assert_no_checkout_imports(
    repository: Path,
    search_paths: list[str],
    module_files: dict[str, str],
) -> None:
    root = repository.resolve()
    offenders: list[str] = []
    entries = [
        (f"sys.path[{index}]", value) for index, value in enumerate(search_paths)
    ]
    entries.extend((f"module {name}", value) for name, value in module_files.items())
    for source, value in entries:
        if not value:
            value = "."
        path = Path(value).resolve()
        try:
            path.relative_to(root)
        except ValueError:
            continue
        offenders.append(f"{source}: {path}")
    if offenders:
        raise RuntimeError(
            "Imports or module search paths point into the source checkout:\n"
            + "\n".join(offenders)
        )


def build_import_path_guard(repository: Path) -> str:
    """Return a child-interpreter preflight that rejects checkout search paths."""
    return f"""
import pathlib, sys
root = pathlib.Path({str(repository.resolve())!r})
offenders = []
for index, value in enumerate(sys.path):
    path = pathlib.Path(value or pathlib.Path.cwd()).resolve()
    try:
        path.relative_to(root)
    except ValueError:
        continue
    offenders.append(f"sys.path[{{index}}]: {{path}}")
if offenders:
    message = "Python search paths point into the source checkout:\\n"
    raise SystemExit(message + "\\n".join(offenders))
"""


def verify_public_package_report(
    report_path: Path,
    *,
    expected_runtime: str = EXPECTED_RUNTIME,
    candidate_core: Path | None = None,
    candidate_sdk: Path | None = None,
) -> dict[str, dict[str, str]]:
    report = json.loads(report_path.read_text(encoding="utf-8"))
    observed: dict[str, dict[str, str]] = {}
    expected_packages = dict(
        public_profile(expected_runtime, candidate_sdk=candidate_sdk)
    )
    if candidate_core is not None:
        expected_packages["actions-core"] = {
            "version": _distribution_version(candidate_core, "actions-core"),
            "url": candidate_core.resolve().as_uri(),
            "sha256": hashlib.sha256(candidate_core.read_bytes()).hexdigest(),
        }
    if candidate_sdk is not None:
        expected_packages["actions-work-items"] = {
            "version": _distribution_version(candidate_sdk, "actions-work-items"),
            "url": candidate_sdk.resolve().as_uri(),
            "sha256": hashlib.sha256(candidate_sdk.read_bytes()).hexdigest(),
        }
    for item in report.get("install", []):
        metadata = item.get("metadata", {})
        name = metadata.get("name", "").lower().replace("_", "-")
        if name not in expected_packages:
            continue
        expected = expected_packages[name]
        if metadata.get("version") != expected["version"]:
            raise RuntimeError(f"Unexpected {name} version in pip report")
        download = item.get("download_info", {})
        url = download.get("url", "")
        if url != expected["url"] or (
            not (
                (candidate_core is not None and name == "actions-core")
                or (candidate_sdk is not None and name == "actions-work-items")
            )
            and urlsplit(url).hostname != "files.pythonhosted.org"
        ):
            raise RuntimeError(f"Unexpected {name} public PyPI wheel URL")
        sha256 = download.get("archive_info", {}).get("hashes", {}).get("sha256")
        if sha256 != expected["sha256"]:
            raise RuntimeError(f"Unexpected {name} PyPI artifact SHA-256")
        observed[name] = {"version": expected["version"], "url": url, "sha256": sha256}
    if set(observed) != set(expected_packages):
        missing = sorted(set(expected_packages) - set(observed))
        raise RuntimeError(f"Pip report omits required public packages: {missing}")
    return observed


def install_command(
    python: Path,
    wheel: Path,
    report: Path,
    *,
    expected_runtime: str = EXPECTED_RUNTIME,
    candidate_sdk: Path | None = None,
    candidate_core: Path | None = None,
) -> list[str]:
    expected_packages = public_profile(expected_runtime, candidate_sdk=candidate_sdk)
    command = [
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
        str(candidate_core.resolve())
        if candidate_core is not None
        else f"actions-core=={expected_packages['actions-core']['version']}",
        f"actions-http-helper=={expected_packages['actions-http-helper']['version']}",
        *(
            [f"actions-work-items=={expected_packages['actions-work-items']['version']}"]
            if candidate_sdk is None and "actions-work-items" in expected_packages
            else []
        ),
        *([str(candidate_sdk.resolve())] if candidate_sdk else []),
    ]
    return command


def public_profile(
    expected_runtime: str,
    *,
    candidate_sdk: Path | None = None,
) -> dict[str, dict[str, str]]:
    profile = EXPECTED_PUBLIC_PROFILES.get(expected_runtime)
    if profile is not None:
        return dict(profile)
    if candidate_sdk is not None:
        candidate_base = CANDIDATE_PUBLISHED_BASE_PROFILES.get(expected_runtime)
        if candidate_base is not None:
            return dict(candidate_base)
    if re.fullmatch(
        r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)",
        expected_runtime,
    ):
        raise RuntimeError(
            f"No exact public companion profile for Runtime {expected_runtime}"
        )
    return dict(EXPECTED_PUBLIC_PACKAGES)


def verify_installed_companion_versions(
    versions: dict[str, str],
    *,
    expected_runtime: str = EXPECTED_RUNTIME,
    candidate_core: Path | None = None,
    candidate_sdk: Path | None = None,
) -> None:
    expected_packages = public_profile(expected_runtime, candidate_sdk=candidate_sdk)
    if candidate_core is not None:
        expected_packages["actions-core"] = {
            "version": _distribution_version(candidate_core, "actions-core")
        }
    if candidate_sdk is not None:
        expected_packages["actions-work-items"] = {
            "version": _distribution_version(candidate_sdk, "actions-work-items")
        }
    mismatches = {
        name: {"expected": package["version"], "observed": versions.get(name)}
        for name, package in expected_packages.items()
        if versions.get(name) != package["version"]
    }
    if mismatches:
        raise RuntimeError(
            "Installed companion versions differ from the selected profile: "
            + json.dumps(mismatches, sort_keys=True)
        )


def verify_installed_runtime_wheel(
    python: Path,
    runtime_wheel: Path,
    isolated_workdir: Path,
    checkout: Path,
    *,
    core_wheel: Path | None = None,
    expected_runtime: str = EXPECTED_RUNTIME,
) -> dict:
    """Bind every installed Runtime Python member to the selected wheel."""
    validate_runtime_metadata(runtime_wheel, expected_runtime=expected_runtime)
    environment = isolated_environment()
    checkout = checkout.resolve()
    probe = (
        build_import_path_guard(Path(checkout))
        + f"""
import base64
import hashlib
import importlib
import importlib.metadata
import inspect
import json
import pathlib
import sys
import tempfile
import tomllib

assert importlib.metadata.version("actions-runtime") == {expected_runtime!r}
environment_root = pathlib.Path(sys.prefix).resolve()
checkout_root = pathlib.Path({str(checkout)!r}).resolve()
for name in ("actions", "actions.mcp", "actions.work_items", "actions.server", "actions_http"):
    module = importlib.import_module(name)
    origin = pathlib.Path(module.__file__).resolve()
    assert origin.is_relative_to(environment_root), origin
    assert not origin.is_relative_to(checkout_root), origin

from actions import ActionContext, ActionsListActionTypedDict, Request
from actions.server._protocols import JSONValue
assert ActionsListActionTypedDict.__required_keys__ == {{
    "name", "line", "file", "docs", "input_schema", "output_schema",
    "managed_params_schema", "options",
}}
assert JSONValue is not None
encoded_context = base64.b64encode(
    json.dumps({{"secrets": {{"token": "kept"}}}}).encode("utf-8")
).decode("ascii")
assert ActionContext(encoded_context).value == {{"secrets": {{"token": "kept"}}}}

from actions.server_integration import (
    DEFAULT_EXCLUSION_PATTERNS,
    EPManagedParameters,
    ManagedParameters,
    PluginManager,
    format_lint_results,
)
request = Request.model_validate({{"headers": {{"X-Request-ID": "request-1"}}, "cookies": {{}}}})
managed = ManagedParameters({{"request": request}})
plugin_manager = PluginManager()
plugin_manager.set_instance(EPManagedParameters, managed)
request_parameter = inspect.signature(lambda request: None).parameters["request"]
assert plugin_manager.get_instance(EPManagedParameters) is managed
assert managed.is_managed_param("request", param=request_parameter)
assert managed.inject_managed_params(
    inspect.signature(lambda request: None), None, {{}}, {{}}
) == {{"request": request}}
assert managed.get_request_contexts({{}}, {{}}).request is request
from actions.server._preload_actions.preload_actions_server_main import MessagesHandler
handler = MessagesHandler.__new__(MessagesHandler)
worker_plugins = handler._plugin_manager_kwargs(
    {{"request": {{"headers": {{"X-Request-ID": "worker-request"}}, "cookies": {{}}}}}}
)["plugin_manager"]
worker_request = worker_plugins.get_instance(EPManagedParameters).get_request_contexts({{}}, {{}}).request
assert worker_request.headers["X-Request-ID"] == "worker-request"

formatted = format_lint_results({{
    "file": "actions.py",
    "errors": [{{
        "range": {{"start": {{"line": 7}}}},
        "severity": 1,
        "message": "missing description",
    }}],
}})
assert formatted is not None and formatted.found_critical
assert "Error (line 7): missing description" in formatted.message

from actions.server.package.package_exclude import PackageExcludeHandler
with tempfile.TemporaryDirectory() as directory:
    root = pathlib.Path(directory)
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("ignored")
    (root / "keep.txt").write_text("kept")
    excludes = PackageExcludeHandler()
    excludes.fill_exclude_patterns(DEFAULT_EXCLUSION_PATTERNS)
    found = sorted(relative for _, relative in excludes.collect_files_excluding_patterns(root))
    assert found == ["keep.txt"], found

for name in (
    "actions.server._actions_process_pool",
    "actions.server._actions_import",
    "actions.server._encryption",
    "actions.server._new_project",
    "actions.server._preload_actions.preload_actions_server_main",
    "actions.server.package._package_metadata",
):
    importlib.import_module(name)

runtime_distribution = importlib.metadata.distribution("actions-runtime")
runtime_modules = []
for distribution_file in runtime_distribution.files or ():
    member = distribution_file.as_posix()
    if member.endswith(".py"):
        path = pathlib.Path(
            runtime_distribution.locate_file(distribution_file)
        ).resolve()
        runtime_modules.append({{
            "member": member,
            "path": str(path),
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        }})
assert runtime_modules, "installed Runtime distribution has no Python modules"
wheel_path = pathlib.Path({str(runtime_wheel.resolve())!r})
wheel_sha256 = hashlib.sha256(wheel_path.read_bytes()).hexdigest()
core_wheel_path = {str(core_wheel.resolve()) if core_wheel else None!r}
core_wheel_sha256 = (
    hashlib.sha256(pathlib.Path(core_wheel_path).read_bytes()).hexdigest()
    if core_wheel_path else None
)
print("RUNTIME_WHEEL_MEMBER_INVENTORY=" + json.dumps({{
    "python_version": sys.version,
    "installed_versions": {{name: importlib.metadata.version(name) for name in (
        "actions-runtime", "actions-core", "actions-http-helper", "actions-work-items"
    )}},
    "environment_prefix": str(pathlib.Path(sys.prefix).resolve()),
    "wheel_path": str(wheel_path),
    "wheel_sha256": wheel_sha256,
    "core_wheel_path": core_wheel_path,
    "core_wheel_sha256": core_wheel_sha256,
    "runtime_direct_url": json.loads(runtime_distribution.read_text("direct_url.json") or "{{}}"),
    "modules": runtime_modules,
}}, sort_keys=True))
"""
    )
    probe += build_import_path_guard(Path(checkout))
    probe += (
        Path(__file__)
        .with_name("verify_request_boundaries.py")
        .read_text(encoding="utf-8")
    )
    try:
        subprocess.run(
            [str(python), "-c", build_import_path_guard(Path(checkout))],
            check=True,
            capture_output=True,
            text=True,
            cwd=isolated_workdir,
            env=environment,
        )
        subprocess.run(
            [str(python), "-m", "pip", "check"],
            check=True,
            cwd=isolated_workdir,
            env=environment,
        )
        probe_result = subprocess.run(
            [str(python), "-c", probe],
            check=True,
            capture_output=True,
            text=True,
            env=environment,
            cwd=isolated_workdir,
        )
    except subprocess.CalledProcessError as error:
        if error.stdout:
            print(error.stdout, end="", flush=True)
        if error.stderr:
            print(error.stderr, file=sys.stderr, end="", flush=True)
        raise
    for line in probe_result.stdout.splitlines():
        if line.startswith("RUNTIME_REQUEST_BOUNDARIES="):
            print(line, flush=True)
    inventory_prefix = "RUNTIME_WHEEL_MEMBER_INVENTORY="
    inventory_lines = [
        line
        for line in probe_result.stdout.splitlines()
        if line.startswith(inventory_prefix)
    ]
    assert len(inventory_lines) == 1, (
        "clean Runtime probe did not emit exactly one wheel inventory; "
        f"stdout={probe_result.stdout!r} stderr={probe_result.stderr!r}"
    )
    inventory = json.loads(inventory_lines[0][len(inventory_prefix) :])
    verify_selected_runtime_origin(runtime_wheel, inventory["runtime_direct_url"])
    assert inventory["wheel_path"] == str(
        runtime_wheel.resolve()
    ), f"Runtime probe selected a different wheel: {inventory['wheel_path']}"
    if core_wheel is not None:
        assert inventory["core_wheel_path"] == str(core_wheel.resolve())
    _assert_wheel_digest(runtime_wheel, inventory["wheel_sha256"], "Runtime")
    if core_wheel is not None:
        _assert_wheel_digest(core_wheel, inventory["core_wheel_sha256"], "Core")
    environment_prefix = Path(inventory["environment_prefix"]).resolve()
    installed_members = {
        item["member"]: Path(item["path"]) for item in inventory["modules"]
    }
    assert len(installed_members) == len(
        inventory["modules"]
    ), "installed Runtime distribution contains duplicate Python member paths"
    bound_members = _assert_installed_runtime_wheel_has_no_private_core_imports(
        runtime_wheel,
        installed_members,
        prefix=environment_prefix,
        checkout=Path(checkout),
    )
    assert len(bound_members) == len(inventory["modules"])
    for member, path, digest in bound_members:
        observed = next(
            item for item in inventory["modules"] if item["member"] == member
        )
        assert observed["path"] == str(path)
        assert observed["sha256"] == digest
    print(
        "RUNTIME_WHEEL_PRIVATE_IMPORT_SCAN="
        + json.dumps(
            {
                "python_version": inventory["python_version"],
                "installed_versions": inventory["installed_versions"],
                "environment_prefix": str(environment_prefix),
                "runtime_wheel_path": str(runtime_wheel.resolve()),
                "runtime_wheel_sha256": inventory["wheel_sha256"],
                "runtime_direct_url": inventory["runtime_direct_url"],
                "core_wheel_path": inventory["core_wheel_path"],
                "core_wheel_sha256": inventory["core_wheel_sha256"],
                "members": [
                    {"path": member, "installed_path": str(path), "sha256": digest}
                    for member, path, digest in bound_members
                ],
            },
            sort_keys=True,
        ),
        flush=True,
    )
    subprocess.run(
        [str(python), "-m", "actions.server", "--help"],
        check=True,
        env=environment,
        cwd=isolated_workdir,
    )
    subprocess.run(
        [
            str(
                python.parent
                / ("action-server.exe" if os.name == "nt" else "action-server")
            ),
            "--help",
        ],
        check=True,
        env=environment,
        cwd=isolated_workdir,
    )

    return inventory


def _select_candidate_dependency(
    directory: Path,
    project: Path,
    *,
    distribution: str,
    source_directory: str,
    field_prefix: str,
    label: str,
) -> tuple[Path, str]:
    """Bind an explicit dependency wheel to producer source and project-only mounts."""
    wheels = sorted(directory.glob("*.whl"))
    if len(wheels) != 1 or wheels[0].is_symlink():
        raise ValueError(f"Expected exactly one regular candidate {label} wheel")
    wheel = wheels[0]
    package_project = project.parent / source_directory / "pyproject.toml"
    producer_path = directory / "producer.json"
    package_raw = (
        package_project.read_bytes().decode("utf-8")
        if package_project.is_file()
        else None
    )
    if producer_path.is_file():
        producer = json.loads(producer_path.read_text())
        expected_source = os.environ.get("ACTIONS_CANDIDATE_SOURCE_SHA")
        if expected_source is None and package_raw is not None:
            expected_source = subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=project, text=True
            ).strip()
        if (
            not isinstance(expected_source, str)
            or re.fullmatch(r"[0-9a-f]{40}", expected_source) is None
            or producer.get("schema") != f"actions.candidate-{field_prefix}-producer/v1"
            or producer.get("source_sha") != expected_source
            or producer.get("runtime_pyproject_sha256")
            != hashlib.sha256((project / "pyproject.toml").read_bytes()).hexdigest()
            or not isinstance(producer.get(f"{field_prefix}_pyproject"), str)
            or hashlib.sha256(
                producer[f"{field_prefix}_pyproject"].encode()
            ).hexdigest()
            != producer.get(f"{field_prefix}_pyproject_sha256")
            or producer.get("wheel")
            != {
                "filename": wheel.name,
                "sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
            }
            or (
                package_raw is not None
                and package_raw != producer[f"{field_prefix}_pyproject"]
            )
        ):
            raise ValueError(f"Candidate {label} producer binding differs")
        package_raw = producer[f"{field_prefix}_pyproject"]
        print(
            f"CANDIDATE_{field_prefix.upper()}_PRODUCER="
            + json.dumps(
                {
                    key: value
                    for key, value in producer.items()
                    if key != f"{field_prefix}_pyproject"
                },
                sort_keys=True,
            )
        )
    if package_raw is None:
        raise ValueError(f"Candidate {label} producer metadata unavailable")
    package_contents = tomllib.loads(package_raw)
    package_version = (
        package_contents.get("project", {}).get("version")
        or package_contents["tool"]["poetry"]["version"]
    )
    with zipfile.ZipFile(wheel) as archive:
        metadata = BytesParser().parsebytes(
            archive.read(
                next(
                    name
                    for name in archive.namelist()
                    if name.endswith(".dist-info/METADATA")
                )
            )
        )
    if metadata["Name"] != distribution or metadata["Version"] != package_version:
        raise ValueError(f"Candidate {label} version differs from producer checkout")
    runtime_version = tomllib.loads((project / "pyproject.toml").read_text())["tool"][
        "poetry"
    ]["version"]
    return wheel, runtime_version


def select_candidate_sdk(directory: Path, project: Path) -> tuple[Path, str]:
    return _select_candidate_dependency(
        directory,
        project,
        distribution="actions-work-items",
        source_directory="work-items",
        field_prefix="sdk",
        label="SDK",
    )


def select_candidate_core(directory: Path, project: Path) -> tuple[Path, str]:
    return _select_candidate_dependency(
        directory,
        project,
        distribution="actions-core",
        source_directory="actions",
        field_prefix="core",
        label="Core",
    )


def _distribution_version(wheel: Path, distribution: str) -> str:
    with zipfile.ZipFile(wheel) as archive:
        paths = [
            name for name in archive.namelist() if name.endswith(".dist-info/METADATA")
        ]
        if len(paths) != 1:
            raise ValueError("Expected one candidate distribution METADATA")
        metadata = BytesParser().parsebytes(archive.read(paths[0]))
    if metadata["Name"] != distribution or not metadata["Version"]:
        raise ValueError("Candidate distribution identity differs")
    return metadata["Version"]


def _verify_candidate_distribution(
    python: Path,
    wheel: Path,
    workdir: Path,
    *,
    distribution: str,
    import_name: str,
    label: str,
) -> None:
    """Bind the noneditable installed SDK, RECORD members and origin to its wheel."""
    probe = (
        f"import {import_name}\n"
        + """
import hashlib, importlib.metadata, json, pathlib, sys
import importlib
module = importlib.import_module(sys.argv[1])
package = importlib.metadata.distribution(sys.argv[2])
prefix = pathlib.Path(sys.prefix).resolve()
assert pathlib.Path(module.__file__).resolve().is_relative_to(prefix)
assert sys.argv[2] in {'actions-core', 'actions-work-items'}
if sys.argv[2] == 'actions-core':
    assert callable(module.validate_canvas_spec)
else:
    assert callable(module.SQLiteAdapter.reserve_fenced)
modules = {}
for member in package.files or ():
    if str(member).endswith('.py'):
        path = pathlib.Path(package.locate_file(member)).resolve()
        assert path.is_relative_to(prefix), path
        assert member.hash and member.hash.mode == 'sha256', member
        import base64
        assert base64.urlsafe_b64encode(hashlib.sha256(path.read_bytes()).digest()).rstrip(b'=').decode() == member.hash.value
        modules[str(member)] = str(path)
print(json.dumps({'version': package.version, 'origin': json.loads(package.read_text('direct_url.json') or '{}'), 'modules': modules}))
"""
    )
    result = subprocess.run(
        [str(python), "-I", "-c", probe, import_name, distribution],
        check=True,
        capture_output=True,
        text=True,
        cwd=workdir,
        env=isolated_environment(),
    )
    inventory = json.loads(result.stdout)
    verify_selected_runtime_origin(wheel, inventory["origin"])
    with zipfile.ZipFile(wheel) as archive:
        metadata = BytesParser().parsebytes(
            archive.read(
                next(
                    name
                    for name in archive.namelist()
                    if name.endswith(".dist-info/METADATA")
                )
            )
        )
    assert inventory["version"] == metadata["Version"]
    members = _assert_runtime_wheel_python_members_match(
        wheel, {name: Path(path) for name, path in inventory["modules"].items()}
    )
    assert members, f"candidate {label} has no installed Python members"
    print(
        f"CANDIDATE_{label.upper()}_WHEEL="
        + json.dumps(
            {
                "wheel": str(wheel.resolve()),
                "sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
                **inventory,
            },
            sort_keys=True,
        )
    )


def verify_candidate_sdk(python: Path, wheel: Path, workdir: Path) -> None:
    _verify_candidate_distribution(
        python,
        wheel,
        workdir,
        distribution="actions-work-items",
        import_name="actions.work_items",
        label="SDK",
    )


def verify_candidate_core(python: Path, wheel: Path, workdir: Path) -> None:
    _verify_candidate_distribution(
        python,
        wheel,
        workdir,
        distribution="actions-core",
        import_name="actions.canvas_contract",
        label="CORE",
    )


def verify_installed(
    python: Path,
    isolated_workdir: Path,
    report_path: Path,
    wheel: Path,
    *,
    expected_runtime: str = EXPECTED_RUNTIME,
    candidate_sdk: Path | None = None,
    candidate_core: Path | None = None,
) -> None:
    public_packages = verify_public_package_report(
        report_path,
        expected_runtime=expected_runtime,
        candidate_core=candidate_core,
        candidate_sdk=candidate_sdk,
    )
    oauth_hashes = verify_oauth_input_binding(
        wheel, Path(__file__).resolve().parents[1]
    )
    inventory = verify_installed_runtime_wheel(
        python, wheel, isolated_workdir, REPO_ROOT, expected_runtime=expected_runtime
    )
    if candidate_sdk is not None:
        verify_candidate_sdk(python, candidate_sdk, isolated_workdir)
    if candidate_core is not None:
        verify_candidate_core(python, candidate_core, isolated_workdir)
    verify_installed_companion_versions(
        inventory["installed_versions"],
        expected_runtime=expected_runtime,
        candidate_core=candidate_core,
        candidate_sdk=candidate_sdk,
    )
    print(
        "Verified uncached PyPI Runtime dependency artifacts: "
        + json.dumps(public_packages, sort_keys=True)
    )
    print("RUNTIME_WHEEL_OAUTH_INPUTS=" + json.dumps(oauth_hashes, sort_keys=True))
    subprocess.run(
        [str(python), "-m", "actions.server", "version"],
        check=True,
        cwd=isolated_workdir,
        env=isolated_environment(),
    )


def main(arguments: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheel_directory", nargs="?", type=Path)
    parser.add_argument("--installed-wheel", type=Path)
    parser.add_argument("--checkout-root", type=Path)
    parser.add_argument("--candidate-sdk-wheelhouse", type=Path)
    parser.add_argument("--candidate-core-wheelhouse", type=Path)
    args = parser.parse_args(arguments)
    expected_runtime = os.environ.get(
        "ACTIONS_EXPECTED_RUNTIME_VERSION", EXPECTED_RUNTIME
    )
    if not re.fullmatch(
        r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)", expected_runtime
    ):
        parser.error("ACTIONS_EXPECTED_RUNTIME_VERSION must be a stable X.Y.Z version")
    candidate_sdk = None
    candidate_core = None
    if args.candidate_sdk_wheelhouse is not None:
        candidate_sdk, expected_runtime = select_candidate_sdk(
            args.candidate_sdk_wheelhouse,
            (args.checkout_root or Path(__file__).resolve().parents[1]).resolve(),
        )
    if args.candidate_core_wheelhouse is not None:
        candidate_core, core_runtime = select_candidate_core(
            args.candidate_core_wheelhouse,
            (args.checkout_root or Path(__file__).resolve().parents[1]).resolve(),
        )
        if candidate_sdk is not None and core_runtime != expected_runtime:
            raise ValueError("Candidate Core/SDK producer Runtime versions differ")
        expected_runtime = core_runtime
    if args.installed_wheel is not None:
        if args.wheel_directory is not None or args.checkout_root is None:
            parser.error("--installed-wheel requires --checkout-root and no directory")
        wheel = args.installed_wheel.resolve()
        validate_runtime_metadata(wheel, expected_runtime=expected_runtime)
        project = args.checkout_root.resolve()
        oauth_hashes = verify_oauth_input_binding(wheel, project)
        with tempfile.TemporaryDirectory(prefix="runtime-installed-wheel-") as temp:
            workdir = Path(temp)
            inventory = verify_installed_runtime_wheel(
                Path(sys.executable),
                wheel,
                workdir,
                source_checkout_root(project),
                expected_runtime=expected_runtime,
            )
            verify_installed_companion_versions(
                inventory["installed_versions"],
                expected_runtime=expected_runtime,
                candidate_core=candidate_core,
                candidate_sdk=candidate_sdk,
            )
            if candidate_sdk is not None:
                verify_candidate_sdk(Path(sys.executable), candidate_sdk, workdir)
            if candidate_core is not None:
                verify_candidate_core(Path(sys.executable), candidate_core, workdir)
            subprocess.run(
                [sys.executable, "-m", "actions.server", "version"],
                check=True,
                cwd=workdir,
                env=isolated_environment(),
            )
        print("RUNTIME_WHEEL_OAUTH_INPUTS=" + json.dumps(oauth_hashes, sort_keys=True))
        return
    if args.wheel_directory is None or args.checkout_root is not None:
        parser.error(
            "provide a wheel directory or --installed-wheel with --checkout-root"
        )
    wheel = select_runtime_wheel(
        args.wheel_directory, expected_runtime=expected_runtime
    )
    with tempfile.TemporaryDirectory(prefix="runtime-registry-floor-") as temp:
        workdir = Path(temp)
        env_dir = workdir / "venv"
        subprocess.run(
            [sys.executable, "-m", "venv", str(env_dir)],
            check=True,
            env=isolated_environment(),
        )
        python = env_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        report = workdir / "pip-install-report.json"
        subprocess.run(
            install_command(
                python,
                wheel,
                report,
                expected_runtime=expected_runtime,
                candidate_sdk=candidate_sdk,
                candidate_core=candidate_core,
            ),
            check=True,
            cwd=workdir,
            env=isolated_environment(),
        )
        verify_installed(
            python,
            workdir,
            report,
            wheel,
            expected_runtime=expected_runtime,
            candidate_sdk=candidate_sdk,
            candidate_core=candidate_core,
        )


if __name__ == "__main__":
    main()
