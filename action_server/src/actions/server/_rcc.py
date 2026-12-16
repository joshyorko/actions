import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from subprocess import CalledProcessError, TimeoutExpired
from typing import Dict, Iterator, List, Optional, Tuple

import yaml

from actions.server._protocols import ActionResult, RCCActionResult, Sentinel
from actions.server._robo_utils.constants import NULL

log = logging.getLogger(__name__)


RCC_CLOUD_ROBOT_MUTEX_NAME = "rcc_cloud_activity"
RCC_CREDENTIALS_MUTEX_NAME = "rcc_credentials"
_PROFILE_NAME = re.compile(r"[^\W_][\w. -]{0,127}")
_ACTIVE_PROFILE_FILES = ("settings.yaml", "piprc", "micromambarc", "ca-bundle.pem")
_MAX_PROFILE_BYTES = 8 * 1024 * 1024
_CERTIFICATE_FAILURE_MARKERS = (
    "certificate",
    "cert_verify_failed",
    "ssl error",
    "schannel",
    "revocation",
    "crypt_e_no_revocation_check",
)


def _profile_filename(name: str) -> str:
    # Go strings.ToLower uses a simple per-rune mapping. Whole-string Python
    # lower casing changes final sigma and expands U+0130 to two code points.
    normalized = "".join(character.lower()[0] for character in name)
    return f"profile_{normalized}.yaml"


def _is_certificate_failure(message: str) -> bool:
    normalized = message.casefold()
    return any(marker in normalized for marker in _CERTIFICATE_FAILURE_MARKERS)


class EnvInfo(object):
    def __init__(self, env: Dict[str, str]):
        self.env = env


def as_str(s) -> str:
    if isinstance(s, bytes):
        return s.decode("utf-8", "replace")
    return str(s)


class Rcc(object):
    def __init__(
        self,
        rcc_location: Path,
        rcc_home: Optional[Path],
        profile_target: Optional[str] = None,
    ):
        self._rcc_location = rcc_location
        self.rcc_home = rcc_home
        self.profile_target = profile_target
        self.config_location = os.environ.get(
            "S4_ACTION_SERVER_RCC_CONFIG_LOCATION", ""
        )

    def _compute_env(self):
        env = os.environ.copy()
        env.pop("PYTHONPATH", "")
        env.pop("PYTHONHOME", "")
        env.pop("VIRTUAL_ENV", "")
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUNBUFFERED"] = "1"

        # Use ROBOCORP_HOME env var for holotree location
        # This enables separate holotrees for actions and robots to avoid lock contention
        if self.rcc_home:
            env["ROBOCORP_HOME"] = str(self.rcc_home)

        return env

    def _compute_launch_args_and_kwargs(
        self, cwd, env, args, stderr=Sentinel.SENTINEL
    ) -> Tuple[list, dict]:
        from actions.server._robo_utils.process import build_subprocess_kwargs

        if stderr is Sentinel.SENTINEL:
            stderr = subprocess.PIPE

        kwargs: dict = build_subprocess_kwargs(cwd, env, stderr=stderr)
        rcc_location = str(self._rcc_location)
        # Note: --sema4ai flag was introduced in RCC v19+
        # For older versions (like joshyorko/rcc v18.x), the flag doesn't exist
        # Using --robocorp for backward compatibility with v18.x
        args = (
            [rcc_location]
            + args
            + ["--controller", "action-server", "--bundled", "--robocorp"]
        )

        return args, kwargs

    def _run_rcc(
        self,
        args: List[str],
        timeout: float = 35,
        error_msg: str = "",
        mutex_name=None,
        cwd: Optional[str] = None,
        log_errors=True,
        stderr=Sentinel.SENTINEL,
        show_interactive_output: bool = False,
        hide_in_log: Optional[str] = None,
        log_output: bool = True,
        redact_certificate_errors: bool = False,
        progress_reporter=None,
    ) -> RCCActionResult:
        """
        Returns an ActionResult where the result is the stdout of the executed command.

        :param log_errors:
            If false, errors won't be logged (i.e.: should be false when errors-+
            are expected).

        :param stderr:
            If given sets the stderr redirection (by default it's subprocess.PIPE,
            but users could change it to something as subprocess.STDOUT).
        """
        from subprocess import check_output, list2cmdline

        from actions.server._robo_utils.process import check_output_interactive

        env = self._compute_env()
        rcc_home = env.get("ROBOCORP_HOME")
        if not rcc_home:
            rcc_home = "<unset>"

        args, kwargs = self._compute_launch_args_and_kwargs(cwd, env, args, stderr)
        cmdline = list2cmdline([str(x) for x in args])

        try:
            if mutex_name:
                from ._robo_utils.system_mutex import timed_acquire_mutex
            else:
                timed_acquire_mutex = NULL
            mutex_kwargs = {}
            if mutex_name and progress_reporter is not None:
                mutex_kwargs["cancelled"] = lambda: progress_reporter.cancelled
            with timed_acquire_mutex(mutex_name, timeout=15, **mutex_kwargs):
                if logging.root.level <= logging.DEBUG:
                    msg = f"Running: {cmdline}"
                    if hide_in_log:
                        msg = msg.replace(hide_in_log, "<HIDDEN_IN_LOG>")

                    log.debug(msg)

                curtime = time.monotonic()

                boutput: bytes
                # We have 2 main modes here: one in which we can print the output
                # interactively while the command is running and another where
                # we only print if some error happened.
                if not show_interactive_output and progress_reporter is None:
                    boutput = check_output(args, timeout=timeout, **kwargs)
                else:

                    def on_output(content):
                        try:
                            if show_interactive_output:
                                sys.stderr.buffer.write(content)
                        except BaseException:
                            log.exception("Error reporting interactive output.")

                    boutput = check_output_interactive(
                        args,
                        timeout=timeout,
                        progress_reporter=progress_reporter,
                        launch_guard=getattr(progress_reporter, "launch_guard", None),
                        on_stderr=on_output,
                        on_stdout=on_output,
                        **kwargs,
                    )

        except InterruptedError:
            if progress_reporter is not None and progress_reporter.cancelled:
                return RCCActionResult(
                    cmdline, success=False, message="RCC execution cancelled"
                )
            log.exception("Interrupted while running: %s", cmdline)
            return RCCActionResult(
                cmdline, success=False, message=f"Error running: {cmdline}"
            )

        except CalledProcessError as e:
            stdout = as_str(e.stdout)
            stderr = as_str(e.stderr)

            if redact_certificate_errors and _is_certificate_failure(stdout + stderr):
                return RCCActionResult(
                    cmdline,
                    success=False,
                    message="RCC certificate verification failed.",
                )
            msg = (
                f"Error running: {cmdline}.\nROBOCORP_HOME: {rcc_home}\n\n"
                f"Stdout: {stdout}\nStderr: {stderr}"
            )
            if hide_in_log:
                msg = msg.replace(hide_in_log, "<HIDDEN_IN_LOG>")

            if log_errors:
                log.exception(msg)
            if not error_msg:
                return RCCActionResult(cmdline, success=False, message=msg)
            else:
                additional_info = [error_msg]
                if stdout or stderr:
                    if stdout and stderr:
                        additional_info.append("\nDetails: ")
                        additional_info.append("\nStdout")
                        additional_info.append(stdout)
                        additional_info.append("\nStderr")
                        additional_info.append(stderr)

                    elif stdout:
                        additional_info.append("\nDetails: ")
                        additional_info.append(stdout)

                    elif stderr:
                        additional_info.append("\nDetails: ")
                        additional_info.append(stderr)

                return RCCActionResult(
                    cmdline, success=False, message="".join(additional_info)
                )

        except TimeoutExpired:
            msg = f"Timed out ({timeout}s elapsed) when running: {cmdline}"
            log.exception(msg)
            return RCCActionResult(cmdline, success=False, message=msg)

        except Exception:
            msg = f"Error running: {cmdline}"
            log.exception(msg)
            return RCCActionResult(cmdline, success=False, message=msg)

        if progress_reporter is not None and progress_reporter.cancelled:
            return RCCActionResult(
                cmdline, success=False, message="RCC execution cancelled"
            )

        output = boutput.decode("utf-8", "replace")

        do_log_as_info = log_output and (
            (log_errors and logging.root.level < logging.INFO)
            or logging.root.level <= logging.DEBUG
        )

        if do_log_as_info:
            elapsed = time.monotonic() - curtime
            msg = f"Output from: {cmdline} (took: {elapsed:.2f}s): {output}"
            if hide_in_log:
                msg = msg.replace(hide_in_log, "<HIDDEN_IN_LOG>")
            log.info(msg)

        return RCCActionResult(cmdline, success=True, message=None, result=output)

    def get_package_yaml_hash(self, package_yaml: Path, devenv: bool) -> str:
        args: list[str] = ["ht", "hash"]
        args.append(str(package_yaml))
        self._add_config_to_args(args)
        args.extend("--silent --no-temp-management --warranty-voided".split())
        if devenv:
            args.append("--devdeps")

        result = self._run_rcc(args)

        if result.success:
            if not result.result:
                raise RuntimeError(
                    f"No result found from running: {result.command_line}"
                )
            return result.result.strip()
        raise RuntimeError(
            f"Error when running: {result.command_line}: {result.message}"
        )

    def create_env_and_get_vars(
        self,
        datadir: Path,
        package_yaml: Path,
        package_yaml_hash: str,
        devenv: bool,
        progress_reporter=None,
    ) -> ActionResult[EnvInfo]:
        """
        Creates the environment if needed. Note: this function needs to be
        careful so that it doesn't call `_create_env_and_get_vars` unless
        the environment file really changed, as that will build an environment
        (with all the pypi/mamba caches it entails), meaning that if the user
        did use `action-server env clean-tools-caches` the caches will be
        rebuilt and the command will need to be called again.
        """

        env_info_dir = datadir / "env-info"
        env_info_dir.mkdir(parents=True, exist_ok=True)

        env_info_cache_file = env_info_dir / f"{package_yaml_hash}.json"
        if env_info_cache_file.exists():
            try:
                contents = env_info_cache_file.read_text(encoding="utf-8")
                if contents:
                    loaded = json.loads(contents)
                    loaded["lastUsage"] = self._get_curr_time_as_str()
                    env_info = EnvInfo(loaded["environ"])
                    python_exe = env_info.env.get("PYTHON_EXE")
                    if not python_exe or not os.path.exists(python_exe):
                        os.remove(env_info_cache_file)
                    else:
                        return ActionResult(True, None, env_info)
            except Exception:
                return ActionResult(
                    success=False,
                    message=(
                        f"It was not possible to get the environment info from:\n{env_info_cache_file}\n"
                        "to proceed delete that file or fix it (note: if the caches\n"
                        "were cleared they will need to be cleared again after restoring\n"
                        "the environment)."
                    ),
                )

        if progress_reporter is None:
            env_info_result = self._create_env_and_get_vars(
                package_yaml, package_yaml_hash, devenv
            )
        else:
            env_info_result = self._create_env_and_get_vars(
                package_yaml,
                package_yaml_hash,
                devenv,
                progress_reporter=progress_reporter,
            )
        if env_info_result.success:
            assert isinstance(env_info_result.result, EnvInfo)
            dump = {
                "environ": env_info_result.result.env,
                "lastUsage": self._get_curr_time_as_str(),
            }
            env_info_cache_file.write_text(json.dumps(dump), encoding="utf-8")
        return env_info_result

    def _get_curr_time_as_str(self):
        from datetime import datetime

        return datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f%Z")

    def _create_env_and_get_vars(
        self,
        package_yaml: Path,
        package_yaml_hash: str,
        devenv: bool,
        progress_reporter=None,
    ) -> ActionResult[EnvInfo]:
        """ """
        args = [
            "holotree",
            "variables",
            "--space",
            package_yaml_hash,
            str(package_yaml),
        ]
        self._add_config_to_args(args)
        args.append("--json")
        args.append("--no-retry-build")
        args.append("--no-pyc-management")

        if os.getenv("SEMA4AI_OPTIMIZE_FOR_CONTAINER") == "1":
            args.append("--liveonly")
        if devenv:
            args.append("--devdeps")

        timeout = 60 * 60  # Wait up to 1 hour for the env...
        ret = self._run_rcc(
            args,
            mutex_name=RCC_CLOUD_ROBOT_MUTEX_NAME,
            cwd=str(package_yaml.parent),
            timeout=timeout,  # Creating the env may be really slow!
            show_interactive_output=not self.profile_target
            and logging.root.level <= logging.DEBUG,
            redact_certificate_errors=bool(self.profile_target),
            **(
                {"progress_reporter": progress_reporter}
                if progress_reporter is not None
                else {}
            ),
        )

        def return_failure(msg: Optional[str]) -> ActionResult[EnvInfo]:
            log.critical(
                (
                    "Unable to create environment from:\n%s\n"
                    "To recreate the environment, please fix the related package.yaml"
                ),
                package_yaml,
            )

            if not msg:
                msg = "<unknown reason>"
            if self.profile_target and _is_certificate_failure(msg):
                msg += (
                    "\n\nRCC certificate or revocation failure detected. "
                    "Inspect the profile used by this Runtime target with:\n"
                    "action-server env profile status --target "
                    f"{self.profile_target} --json\n"
                    f"Effective RCC home: {self.rcc_home}\n"
                    "Import an approved corporate profile into this same home with:\n"
                    "action-server env profile import --target "
                    f"{self.profile_target} --filename approved-profile.yaml --switch\n"
                    "Use an approved profile with certificate verification enabled; "
                    "do not disable verification as a workaround."
                )
            log.critical(msg)
            action_result: ActionResult[EnvInfo] = ActionResult(False, msg, None)
            return action_result

        if not ret.success:
            return return_failure(ret.message)

        contents: Optional[str] = ret.result
        if not contents:
            return return_failure("Unable to get output when getting environment.")

        environ = {}
        for entry in json.loads(contents):
            key = str(entry["key"])
            value = str(entry["value"])
            if key:
                environ[key] = value

        if "CONDA_PREFIX" not in environ:
            msg = f"Did not find CONDA_PREFIX in {environ}"
            return return_failure(msg)

        # Derive PYTHON_EXE from CONDA_PREFIX if not explicitly set by RCC
        if "PYTHON_EXE" not in environ:
            conda_prefix = environ["CONDA_PREFIX"]
            # Try common Python locations in conda environment
            import platform

            if platform.system() == "Windows":
                python_candidates = [
                    os.path.join(conda_prefix, "python.exe"),
                    os.path.join(conda_prefix, "Scripts", "python.exe"),
                ]
            else:
                python_candidates = [
                    os.path.join(conda_prefix, "bin", "python3"),
                    os.path.join(conda_prefix, "bin", "python"),
                ]

            for candidate in python_candidates:
                if os.path.exists(candidate):
                    environ["PYTHON_EXE"] = candidate
                    break
            else:
                msg = (
                    f"Could not find Python executable in CONDA_PREFIX: {conda_prefix}"
                )
                return return_failure(msg)

        return ActionResult(True, None, EnvInfo(environ))

    def pull(self, url: str, directory: str) -> ActionResult[str]:
        args = ["pull", url, "--directory", directory]
        ret = self._run_rcc(args, mutex_name=RCC_CLOUD_ROBOT_MUTEX_NAME)
        if not ret.success:
            return ActionResult(False, ret.message, None)
        return ActionResult(True, None, ret.result)

    def _add_config_to_args(self, args: List[str]) -> List[str]:
        config_location = self.config_location
        if config_location:
            args.append("--config")
            args.append(config_location)
        return args

    def feedack_metric(self, name, value="+1") -> None:
        env = self._compute_env()

        args = ["feedback", "metric", "-t", "action-server", "-n", name, "-v", value]
        self._add_config_to_args(args)
        cwd = None
        args, kwargs = self._compute_launch_args_and_kwargs(cwd, env, args)
        try:
            subprocess.Popen(args, **kwargs)
        except BaseException:
            log.exception("Error submitting feedback.")

    def clean_tools_caches(self):
        args = ["config", "cleanup", "--caches"]
        self._add_config_to_args(args)
        self._run_rcc(args, timeout=600, show_interactive_output=True)

    def get_network_settings(self) -> ActionResult:
        args = ["config", "settings", "--json"]
        return self._run_rcc(args)

    def get_profile_status(self) -> ActionResult[dict[str, object]]:
        """Return a credential-free projection of the active RCC profile."""
        settings_result = self._run_rcc(
            ["config", "settings", "--json"],
            log_errors=False,
            log_output=False,
        )
        version_result = self._run_rcc(
            ["--version"], log_errors=False, log_output=False
        )
        if not settings_result.success or not version_result.success:
            return ActionResult(
                False,
                "Unable to inspect the selected RCC profile. Check the selected home "
                "and RCC installation.",
            )

        try:
            settings = json.loads(settings_result.result or "")
            current = settings["meta"]["name"]
            certificates = settings.get("certificates")
            if not isinstance(certificates, dict):
                raise ValueError("unexpected RCC certificate settings")
            verify_ssl = certificates["verify-ssl"]
            ssl_no_revoke = certificates["ssl-no-revoke"]
            version = (version_result.result or "").strip()
            if (
                not isinstance(current, str)
                or not _PROFILE_NAME.fullmatch(current)
                or not isinstance(verify_ssl, bool)
                or not isinstance(ssl_no_revoke, bool)
                or not version
            ):
                raise ValueError("unexpected RCC settings shape")
        except (KeyError, TypeError, ValueError):
            return ActionResult(
                False,
                "RCC returned an unsupported profile status. Verify the bundled RCC version.",
            )

        return ActionResult(
            True,
            result={
                "rcc_home": str(self.rcc_home) if self.rcc_home else None,
                "rcc_executable": str(self._rcc_location),
                "rcc_version": version,
                "active_profile": current,
                "verify_ssl": verify_ssl,
                "ssl_no_revoke": ssl_no_revoke,
            },
        )

    @staticmethod
    def _read_profile(filename: Path, *, activate: bool) -> tuple[str, bytes]:
        with filename.open("rb") as profile_file:
            contents = profile_file.read(_MAX_PROFILE_BYTES + 1)
        if len(contents) > _MAX_PROFILE_BYTES:
            raise ValueError
        profile = yaml.compose(contents, Loader=yaml.SafeLoader)

        def mapping(node: Optional[yaml.Node]) -> dict[str, yaml.Node]:
            if not isinstance(node, yaml.MappingNode):
                raise ValueError
            items = {}
            for key, value in node.value:
                if (
                    not isinstance(key, yaml.ScalarNode)
                    or key.tag != "tag:yaml.org,2002:str"
                    or key.value in items
                ):
                    raise ValueError
                items[key.value] = value
            return items

        fields = mapping(profile)
        name = fields.get("name")
        if (
            not isinstance(name, yaml.ScalarNode)
            or name.tag != "tag:yaml.org,2002:str"
            or not _PROFILE_NAME.fullmatch(name.value)
        ):
            raise ValueError
        if activate:
            settings = mapping(fields.get("settings"))
            meta = mapping(settings.get("meta"))
            active_name = meta.get("name")
            if (
                not isinstance(active_name, yaml.ScalarNode)
                or active_name.tag != "tag:yaml.org,2002:str"
                or active_name.value != name.value
            ):
                raise ValueError
            if "certificates" in settings:
                verify_ssl = mapping(settings["certificates"]).get("verify-ssl")
                if (
                    not isinstance(verify_ssl, yaml.ScalarNode)
                    or verify_ssl.tag != "tag:yaml.org,2002:bool"
                    or verify_ssl.value.lower() != "true"
                ):
                    raise ValueError
        return name.value, contents

    def _mutate_profile(
        self,
        *,
        filename: Optional[Path] = None,
        name: Optional[str] = None,
        activate: bool,
    ) -> ActionResult[None]:
        from ._robo_utils.system_mutex import timed_acquire_mutex

        home = self.rcc_home
        if home is None:
            return ActionResult(False, "An explicit RCC home is required.")
        home.mkdir(parents=True, exist_ok=True)

        try:
            with timed_acquire_mutex(
                RCC_CLOUD_ROBOT_MUTEX_NAME, timeout=15, raise_error_on_timeout=True
            ), tempfile.TemporaryDirectory(
                prefix=".actions-rcc-profile-", dir=home
            ) as temporary:
                backup = Path(temporary)
                importing = filename is not None
                if filename is None:
                    assert name is not None
                    filename = home / _profile_filename(name)
                profile_name, contents = self._read_profile(filename, activate=activate)
                if name is not None and _profile_filename(
                    profile_name
                ) != _profile_filename(name):
                    raise ValueError

                paths = list(_ACTIVE_PROFILE_FILES) if activate else []
                if importing:
                    paths.append(_profile_filename(profile_name))
                for leaf in paths:
                    current = home / leaf
                    if current.is_symlink() or (
                        current.exists() and not current.is_file()
                    ):
                        raise ValueError
                    if current.exists():
                        shutil.copy2(current, backup / leaf)

                if importing:
                    staged = backup / "incoming.yaml"
                    staged.write_bytes(contents)
                    args = ["configuration", "import", "--filename", str(staged)]
                    if activate:
                        args.append("--switch")
                else:
                    args = ["configuration", "switch", "--profile", profile_name]

                def restore() -> None:
                    for leaf in paths:
                        saved = backup / leaf
                        if saved.exists():
                            saved.replace(home / leaf)
                        else:
                            (home / leaf).unlink(missing_ok=True)

                try:
                    result = self._run_rcc(args, log_errors=False, log_output=False)
                except BaseException:
                    restore()
                    raise
                if result.success:
                    return ActionResult(True)
                try:
                    restore()
                except OSError:
                    return ActionResult(
                        False,
                        "RCC profile operation failed and its prior settings could not be restored.",
                    )
                return ActionResult(
                    False, "RCC profile operation failed. Prior settings were restored."
                )
        except (OSError, RuntimeError, ValueError, yaml.YAMLError):
            return ActionResult(
                False,
                "Unable to use the RCC profile. Check the selected home, profile name "
                "and file (maximum 8 MiB). Activation requires matching settings.meta.name "
                "and verify-ssl: true when certificates are configured.",
            )

    def import_profile(self, filename: Path, *, switch: bool) -> ActionResult[None]:
        """Import a profile into this RCC home without activating by default."""
        return self._mutate_profile(filename=filename, activate=switch)

    def switch_profile(self, name: str) -> ActionResult[None]:
        """Activate a named profile only within this RCC home."""
        if not _PROFILE_NAME.fullmatch(name):
            return ActionResult(False, "Invalid RCC profile name.")
        return self._mutate_profile(name=name, activate=True)


# Separate RCC instances for actions and robots to avoid holotree lock contention
_rcc_actions: Optional["Rcc"] = None
_rcc_robots: Optional["Rcc"] = None


@contextmanager
def initialize_rcc_actions(rcc_location: Path, actions_home: Path) -> Iterator[Rcc]:
    """
    Initialize RCC instance for action executions.
    Uses ACTIONS_HOME (defaults to ~/.actions) as ROBOCORP_HOME.
    """
    global _rcc_actions

    if _rcc_actions:
        yield _rcc_actions
        return

    rcc = Rcc(rcc_location, actions_home, profile_target="actions")
    _rcc_actions = rcc
    try:
        yield rcc
    finally:
        _rcc_actions = None


@contextmanager
def initialize_rcc_robots(rcc_location: Path, robots_home: Path) -> Iterator[Rcc]:
    """
    Initialize RCC instance for robot executions.
    Uses ROBOTS_HOME (defaults to ~/.robots) as ROBOCORP_HOME.
    """
    global _rcc_robots

    if _rcc_robots:
        yield _rcc_robots
        return

    rcc = Rcc(rcc_location, robots_home, profile_target="robots")
    _rcc_robots = rcc
    try:
        yield rcc
    finally:
        _rcc_robots = None


def get_rcc_actions() -> Rcc:
    """Get RCC instance for action executions."""
    assert _rcc_actions is not None, "Actions RCC not initialized"
    return _rcc_actions


def get_rcc_robots() -> Rcc:
    """Get RCC instance for robot executions."""
    assert _rcc_robots is not None, "Robots RCC not initialized"
    return _rcc_robots


# Legacy compatibility: initialize_rcc and get_rcc are aliases for the actions RCC
@contextmanager
def initialize_rcc(rcc_location: Path, rcc_home: Optional[Path]) -> Iterator[Rcc]:
    """
    Legacy function - initializes RCC for actions.
    For new code, prefer initialize_rcc_actions() and initialize_rcc_robots().
    """
    with initialize_rcc_actions(
        rcc_location, rcc_home if rcc_home else Path.home() / ".actions"
    ) as rcc:
        yield rcc


def get_rcc() -> Rcc:
    """
    Legacy function - returns the actions RCC instance.
    For new code, prefer get_rcc_actions() or get_rcc_robots().
    """
    return get_rcc_actions()
