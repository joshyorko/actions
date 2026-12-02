import json
import logging
import typing
from pathlib import Path

from actions.server._protocols import ArgumentsNamespace, ArgumentsNamespaceEnv

if typing.TYPE_CHECKING:
    from actions.server._rcc import Rcc

log = logging.getLogger(__name__)


def handle_env_command(
    env_args: ArgumentsNamespace, actions_rcc: "Rcc", robots_rcc: "Rcc"
):
    parsed_args = typing.cast(ArgumentsNamespaceEnv, env_args)
    env_command = parsed_args.env_command
    if not env_command:
        log.critical("Command for env operation not specified.")
        return 1

    if env_command == "clean-tools-caches":
        log.info("Clearing tools caches, please wait...")
        actions_rcc.clean_tools_caches()
        return 0

    if env_command == "profile":
        profile_command = parsed_args.env_profile_command
        target = parsed_args.target
        if target not in ("actions", "robots"):
            log.critical("RCC profile operation requires --target actions or robots.")
            return 1
        rcc = actions_rcc if target == "actions" else robots_rcc

        if profile_command == "status":
            status_result = rcc.get_profile_status()
            if not status_result.success:
                log.critical(
                    status_result.message or "Unable to inspect RCC profile status."
                )
                return 1
            status = {"target": target, **(status_result.result or {})}
            if parsed_args.json:
                print(json.dumps(status, sort_keys=True))
            else:
                print(
                    f"RCC profile for {target}: {status['active_profile']}\n"
                    f"RCC home: {status['rcc_home']}\n"
                    f"RCC executable: {status['rcc_executable']}\n"
                    f"RCC version: {status['rcc_version']}\n"
                    f"Certificate verification: {status['verify_ssl']}\n"
                    f"Revocation checks disabled: {status['ssl_no_revoke']}"
                )
            return 0

        if profile_command == "import":
            result = rcc.import_profile(
                Path(parsed_args.filename), switch=parsed_args.switch
            )
        elif profile_command == "switch":
            result = rcc.switch_profile(parsed_args.name)
        else:
            log.critical("RCC profile command not specified.")
            return 1

        if not result.success:
            log.critical(result.message or "RCC profile operation failed.")
            return 1
        log.info("RCC profile %s completed for %s.", profile_command, target)
        return 0

    log.critical(f"Env command not recognized: {env_command}.")
    return 1
