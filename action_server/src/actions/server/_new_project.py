import json
import logging
import os
import typing

from ._protocols import (
    ArgumentsNamespace,
    ArgumentsNamespaceNew,
    ArgumentsNamespaceNewTemplates,
    ArgumentsNamespaceTemplatesRefresh,
)

log = logging.getLogger(__name__)


def handle_new_project(
    directory: str = ".",
    template_name: str = "",
    force: bool = False,
    template_version: str | None = None,
    offline: bool = False,
) -> int:
    """Creates a new project under the specified directory.

    Args:
        directory: The directory to create the project in.
        template_name: Template to use for the new project.
        force: If true, the project will be created even if the directory already exists or is not empty.
    """
    from actions.server.package.package_exclude import PackageExcludeHandler
    from actions.server.vendored_deps.termcolors import bold_red, bold_yellow

    from ._new_project_helpers import (
        _ensure_latest_templates,
        _print_templates_list,
        _unpack_template,
    )

    try:
        _ensure_latest_templates()
    except Exception as e:
        log.warning(
            bold_yellow(
                "Loading embedded templates failed, reason: \n"
                + f"{e}\n"
                + "A verified embedded template bundle is required."
            )
        )

    try:
        metadata = _available_templates()

        if not metadata:
            raise RuntimeError("No verified embedded templates available.")

        if not directory:
            directory = input("Name of the project: ")
            if not directory:
                raise RuntimeError("The name of the project was not given.")

        if not force:
            if os.path.exists(directory):
                from pathlib import Path

                # Consider empty only if the directory has files that don't match the exclusion patterns.
                from actions.server_integration import DEFAULT_EXCLUSION_PATTERNS

                package_exclude_handler = PackageExcludeHandler()
                package_exclude_handler.fill_exclude_patterns(
                    DEFAULT_EXCLUSION_PATTERNS
                )

                found = list(
                    package_exclude_handler.collect_files_excluding_patterns(
                        Path(directory)
                    )
                )
                if found:
                    raise RuntimeError(
                        f"The folder: {directory} already exists and is not empty. Use --force to override."
                    )

        if not template_name:
            _print_templates_list(metadata.templates)

            while True:
                try:
                    choice = int(input("Enter the number of your choice: "))
                    if 1 <= choice <= len(metadata.templates):
                        template_name = metadata.templates[choice - 1].name
                        break
                    else:
                        log.error(bold_red("Invalid number, please try again."))
                except ValueError:
                    log.error(bold_red("Invalid input, please enter a number."))

        _unpack_template(template_name, directory, template_version, offline, force)

        log.info("Project created successfully")
        return 0
    except KeyboardInterrupt:
        log.debug("Operation cancelled")
        return 0
    except Exception as e:
        log.critical(bold_red(f"\nError creating the project: {e}"))
        log.info("Reinstall Action Server to restore its embedded template bundle.")

        return 1


def handle_list_templates(output_json: bool = False) -> int:
    """Lists availabe templates.

    Args:
        output_json: If true, the output will be formatted as JSON.
    """
    import sys

    from actions.server.vendored_deps.termcolors import bold_red

    from ._new_project_helpers import (
        ActionTemplate,
        _ensure_latest_templates,
        _print_templates_list,
    )

    try:
        _ensure_latest_templates()
        metadata = _available_templates()

        templates: list[ActionTemplate] = metadata.templates if metadata else []

        if output_json:
            output = json.dumps(
                [template.model_dump(mode="json") for template in templates]
            )
            sys.stdout.buffer.write(output.encode("utf-8"))
        else:
            if len(templates) == 0:
                log.info("No templates available.")
            else:
                _print_templates_list(templates)

        return 0
    except Exception as e:
        log.critical(bold_red(f"\nError listing templates: {e}"))

        return 1


def _available_templates():
    from ._new_project_helpers import (
        ActionTemplate,
        ActionTemplatesMetadata,
        _get_local_templates_metadata,
    )

    metadata = _get_local_templates_metadata()
    if metadata is None:
        return None
    by_name = {template.name: template for template in metadata.templates}
    try:
        from ._template_catalog import _read_active_catalog

        active = _read_active_catalog()
        if active:
            _, _, entries, _ = active
            for entry in entries:
                name = entry["id"]
                by_name[name] = ActionTemplate(
                    name=name,
                    description=f"{name} {entry['version']} (Actions Templates release)",
                )
    except (OSError, ValueError):
        log.warning("Ignoring an invalid cached template catalog")
    return ActionTemplatesMetadata(hash=metadata.hash, templates=list(by_name.values()))


def handle_templates_command(args: ArgumentsNamespace) -> int:
    import sys

    from actions.server.vendored_deps.termcolors import bold_red

    from ._template_catalog import list_catalog, refresh_catalog

    try:
        if getattr(args, "templates_command", None) == "refresh":
            refresh_args = typing.cast(ArgumentsNamespaceTemplatesRefresh, args)
            receipt = refresh_catalog(
                refresh_args.catalog_url, refresh_args.catalog_sha256
            )
            sys.stdout.write(json.dumps(receipt, sort_keys=True) + "\n")
            return 0
        catalog = list_catalog()
        if getattr(args, "json", False):
            sys.stdout.write(
                json.dumps(catalog or {"origin": None, "templates": []}, sort_keys=True)
                + "\n"
            )
        elif not catalog:
            log.info("No verified external template catalog is installed.")
        else:
            log.info(
                "Verified catalog: %s %s revision %s (%s)",
                catalog["origin"],
                catalog["release"],
                catalog["revision"],
                catalog["sha256"],
            )
            for entry in catalog["templates"]:
                log.info(
                    "  %s %s (Runtime %s, RCC %s, Core %s)",
                    entry["id"],
                    entry["version"],
                    entry["runtime"],
                    entry["rcc"],
                    entry["core"],
                )
        return 0
    except Exception as error:
        log.critical(bold_red(f"\nTemplate catalog operation failed: {error}"))
        return 1


def handle_new_command(base_args: ArgumentsNamespace) -> int:
    new_args: ArgumentsNamespaceNew = typing.cast(ArgumentsNamespaceNew, base_args)

    if new_args.new_command == "list-templates":
        list_templates_args: ArgumentsNamespaceNewTemplates = typing.cast(
            ArgumentsNamespaceNewTemplates, base_args
        )

        return handle_list_templates(output_json=list_templates_args.json)

    return handle_new_project(
        directory=new_args.name,
        template_name=new_args.template,
        force=new_args.force,
        template_version=getattr(new_args, "template_version", None),
        offline=getattr(new_args, "offline", False),
    )
