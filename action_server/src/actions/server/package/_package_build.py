import os
from logging import getLogger
from pathlib import Path
from typing import Optional

from pydantic import BaseModel

log = getLogger(__name__)


class BuildResult(BaseModel):
    return_code: int
    package_path: Optional[str]


def build_package(
    input_dir: Path, output_dir: str, datadir: str, override: bool
) -> BuildResult:
    """
    Builds an action package.

    Note: The actions are imported in the datadir with :memory: database
        for validation (so it won't affect the real database but will still
        be able to use the environments from it).

    Args:
        input_dir: The working dir (where the package.yaml is located).
        output_dir: The output directory for the package.
        datadir: The datadir to be used.
        override: Whether an existing .zip can be overridden.

    Returns:
        The return code for the process (0 for success) and package path.
    """
    import yaml

    from actions.server._ask_user import ask_user_input_to_proceed
    from actions.server._cli_impl import _main_retcode
    from actions.server._slugify import slugify
    from actions.server.package.package_exclude import PackageExcludeHandler

    from .._errors_action_server import ActionServerValidationError
    from .private_paths import private_member, private_roots, read_member

    input_dir = input_dir.resolve(strict=True)
    excluded = private_roots(input_dir, Path(datadir) if datadir else None)
    # We expect a package.yaml to be there!
    package_yaml = input_dir / "package.yaml"
    if not package_yaml.exists():
        raise ActionServerValidationError("package.yaml required for build.")

    # Additional validations based on the package.yaml
    try:
        package_yaml_contents = yaml.safe_load(
            read_member(input_dir, package_yaml, excluded)[0]
        )
    except Exception:
        raise ActionServerValidationError(
            f"Error loading file as yaml ({package_yaml})."
        )

    name = package_yaml_contents.get("name")
    if not name:
        raise ActionServerValidationError(
            f"The 'name' of the action package must be specified in the package.yaml ({package_yaml})."
        )

    slugified_name = slugify(name)
    target_zip_name = f"{slugified_name}.zip"

    output_file = Path(output_dir, target_zip_name)
    if not override and output_file.exists():
        if not ask_user_input_to_proceed(
            f"It seems that {target_zip_name} already exists. Do you want to override it? (y/n)\n"
        ):
            return BuildResult(return_code=1, package_path=None)

    packaging: dict = {}

    # packaging:
    #   # By default all files and folders in this directory are packaged when uploaded.
    #   # Add exclusion rules below (expects glob format: https://docs.python.org/3/library/glob.html)
    #   exclude:
    #    - *.temp
    #    - .vscode/**

    if isinstance(package_yaml_contents, dict):
        found = package_yaml_contents.get("packaging", {})
        if found and not isinstance(found, dict):
            raise ActionServerValidationError(
                "Expected 'packaging' section in package.yaml to be a dict."
            )
        packaging = found

    exclude_list = packaging.get("exclude")
    exclude_handler = PackageExcludeHandler()
    exclude_handler.fill_exclude_patterns(exclude_list)

    # Check the spec version
    spec_version = package_yaml_contents.get("spec-version", "v1")

    if not isinstance(spec_version, str):
        raise ActionServerValidationError(
            "Expected 'spec-version' in package.yaml to be a str."
        )

    if spec_version not in ("v1", "v2"):
        raise ActionServerValidationError(
            f"This Action Server version can only work with `Action Packages` that have 'spec-version' set to either 'v1' or 'v2'. Found: {spec_version}."
        )

    if spec_version == "v1":
        if "pythonpath" in package_yaml_contents:
            raise ActionServerValidationError(
                "The 'pythonpath' field is not supported in v1 of the Action Package specification. Please update the spec-version to v2 (this Action Package will require Action Server v2.0.0 or later to run)."
            )

    # `package metadata`` will validate everything and as it's
    # in-memory it should not affect existing data. We still need the system
    # mutex lock on the datadir due to environment updates that can't happen in
    # parallel.
    metadata_file = input_dir / "__action_server_metadata__.json"
    args_metadata = [
        "package",
        "metadata",
        "--input-dir",
        str(input_dir),
        "--db-file",
        ":memory:",
        "--output-file",
        str(metadata_file),
    ]
    if datadir:
        args_metadata.extend(["--datadir", datadir])

    returncode = _main_retcode(args_metadata, is_subcommand=True)
    if returncode != 0:
        return BuildResult(return_code=returncode, package_path=None)

    # Ok, it seems we're good to go. Package everything based on the
    # package.yaml exclude rules.
    # https://github.com/joshyorko/actions/blob/community/action_server/docs/guides/01-package-yaml.md
    import tempfile
    import zipfile

    # Commit only a complete archive. Never truncate an earlier good build
    # when a selected input fails validation.
    with tempfile.TemporaryDirectory(dir=output_file.parent.resolve()) as scratch:
        archive = Path(scratch) / target_zip_name
        with zipfile.ZipFile(archive, "w") as zip_file:
            for path, relative_path in exclude_handler.collect_files_excluding_patterns(
                input_dir
            ):
                if (
                    path.is_relative_to(archive.parent)
                    or path == output_file.parent.resolve() / output_file.name
                    or private_member(Path(relative_path), excluded)
                ):
                    continue
                payload, _ = read_member(input_dir, path, excluded)
                zip_file.writestr(relative_path, payload)
        os.replace(archive, output_file)

    log.info(f"Created {output_file}")
    try:
        # Remove temporary file that was created.
        os.remove(metadata_file)
    except OSError:
        pass

    return BuildResult(return_code=0, package_path=str(output_file))
