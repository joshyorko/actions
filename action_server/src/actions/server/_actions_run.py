import datetime
import json
import logging
import time
import typing
from contextlib import nullcontext
from contextvars import ContextVar
from dataclasses import replace
from typing import Any, Callable, Dict, Protocol, Tuple

from fastapi import HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from starlette.concurrency import run_in_threadpool

from ._settings import (
    HEADER_ACTION_ASYNC_COMPLETION,
    HEADER_ACTION_INVOCATION_CONTEXT,
    HEADER_ACTION_SERVER_RUN_ID,
    HEADER_ACTIONS_ASYNC_CALLBACK,
    HEADER_ACTIONS_ASYNC_TIMEOUT,
    HEADER_ACTIONS_REQUEST_ID,
)

if typing.TYPE_CHECKING:
    from ._models import Action, ActionPackage, Run

log = logging.getLogger(__name__)

# Private listener admission is server-owned. Neither HTTP headers nor an
# invocation envelope may supply this commit guard.
_run_admission: ContextVar[Callable[[], typing.ContextManager[None]]] = ContextVar(
    "run_admission", default=nullcontext
)


# Note: for pydantic models, the following APIs are used:
# cls.model_validate(dict)
# cls.model_json_schema(by_alias=False)
# obj.model_dump(mode="json")
#
# Besides pydantic, the following basic types are accepted:
_spec_api_type_to_python_type = {
    "string": str,
    "integer": int,
    "number": float,
    "boolean": bool,
}


def _create_run_artifacts_dir(action: "Action", run_id: str) -> str:
    """
    Returns:
        The path, relative to the settings.artifacts_dir which should be used
        to store the output of the given run.
    """
    path = run_id
    from ._artifact_storage import get_artifact_storage

    get_artifact_storage().create_run_artifacts_dir(path)
    return path


def _create_run(
    action: "Action",
    run_id: str,
    inputs: dict,
    relative_artifacts_dir: str,
    request_id: str,
    *,
    schedule_execution_id: str | None = None,
) -> "Run":
    from actions.server._models import RUN_ID_COUNTER, Counter

    from ._database import datetime_to_str
    from ._models import Run, RunStatus, get_db
    from ._runs_state_cache import get_global_runs_state

    db = get_db()
    run_kwargs: Dict[str, Any] = dict(
        id=run_id,
        status=RunStatus.NOT_RUN,
        action_id=action.id,
        start_time=datetime_to_str(datetime.datetime.now(datetime.timezone.utc)),
        run_time=None,
        inputs=json.dumps(inputs),
        result=None,
        error_message=None,
        relative_artifacts_dir=relative_artifacts_dir,
        request_id=request_id,
    )
    with db.transaction():
        with db.cursor() as cursor:
            db.execute_update_returning(
                cursor,
                "UPDATE counter SET value=value+1 WHERE id=? RETURNING value",
                [RUN_ID_COUNTER],
            )
            counter_record = cursor.fetchall()
            if not counter_record:
                raise RuntimeError(
                    f"Error. No counter found for run_id. Counters in db: {db.all(Counter)}"
                )
            run_kwargs["numbered_id"] = counter_record[0][0]

        run = Run(**run_kwargs)
        db.insert(run)
        if schedule_execution_id is not None:
            with db.cursor() as cursor:
                db.execute_update_returning(
                    cursor,
                    "UPDATE schedule_execution SET run_id=? "
                    "WHERE id=? AND run_id IS NULL RETURNING id",
                    [run_id, schedule_execution_id],
                )
                if not cursor.fetchall():
                    raise RuntimeError("Schedule execution no longer accepts a Run")

    # Publish the durable cross-process binding before exposing the run.
    from ._artifact_storage import get_artifact_storage

    get_artifact_storage().bind_run(run.id, run.relative_artifacts_dir, run.__dict__)

    # Ok, transaction finished properly. Let's add it to our in-memory cache.
    global_runs_state = get_global_runs_state()
    global_runs_state.on_run_inserted(run)

    return run


def _update_run(run: "Run", initial_time: float, run_finished: bool, **changes):
    from actions.server._settings import get_settings

    from ._models import get_db
    from ._runs_state_cache import get_global_runs_state

    if run_finished:
        changes["run_time"] = time.monotonic() - initial_time

    db = get_db()
    changes_repr = []
    for k, v in changes.items():
        if k == "result":
            changes_repr.append(f"{k!r}: <redacted>")
        else:
            changes_repr.append(f"{k!r}: {v!r}")
    fields_changed = tuple(changes.keys())
    changes_str = ", ".join(changes_repr)

    url = f"{get_settings().base_url}/runs/{run.id}"

    log.info(f"Updating run {run.id} with changes: {changes_str} (see: {url})")
    with db.transaction():
        # Legacy execution cannot bypass the common scoped Run/Attempt fence.
        from .run_outputs.service import FenceRejected

        with db.cursor() as cursor:
            db.execute_update_returning(
                cursor,
                "UPDATE run SET status=status WHERE id=? AND NOT EXISTS "
                "(SELECT 1 FROM run_pin WHERE run_pin.run_id=run.id) RETURNING id",
                [run.id],
            )
            if not cursor.fetchall():
                raise FenceRejected("scoped Run requires common Attempt fencing")
        updated = replace(run, **changes)
        db.update(updated, *fields_changed)

    for key, value in changes.items():
        setattr(run, key, value)

    # Ok, transaction finished properly. Let's update our in-memory cache.
    global_runs_state = get_global_runs_state()
    global_runs_state.on_run_changed(run, changes)


def _set_run_as_finished_ok(run: "Run", result: str, initial_time: float) -> int:
    from ._models import RunStatus

    _update_run(run, initial_time, True, result=result, status=RunStatus.PASSED)
    return RunStatus.PASSED


def _set_run_as_finished_failed_with_response(
    run: "Run", result: str, initial_time: float
) -> int:
    from ._models import RunStatus

    _update_run(run, initial_time, True, status=RunStatus.FAILED, result=result)
    return RunStatus.FAILED


def _set_run_as_finished_cancelled(
    run: "Run", error_message: str, initial_time: float
) -> int:
    from ._models import RunStatus

    _update_run(
        run, initial_time, True, status=RunStatus.CANCELLED, error_message=error_message
    )
    return RunStatus.CANCELLED


def _set_run_as_finished_failed(
    run: "Run", error_message: str, initial_time: float
) -> int:
    from ._models import RunStatus

    _update_run(
        run, initial_time, True, status=RunStatus.FAILED, error_message=error_message
    )
    return RunStatus.FAILED


def _set_run_as_running(run: "Run", initial_time: float) -> int:
    from ._models import RunStatus

    _update_run(run, initial_time, False, status=RunStatus.RUNNING)
    return RunStatus.RUNNING


class IResponseHandler(Protocol):
    def set_run_id(self, run_id: str):
        pass

    def set_async_completion(self):
        pass


class ResponseHandler:
    def __init__(self, response: Response):
        self.response = response

    def set_run_id(self, run_id: str):
        self.response.headers[HEADER_ACTION_SERVER_RUN_ID] = run_id

    def set_async_completion(self):
        self.response.headers[HEADER_ACTION_ASYNC_COMPLETION] = "1"


class IInternalFuncAPI(Protocol):
    async def __call__(
        self,
        response_handler: IResponseHandler,
        inputs: dict,
        headers: dict,
        cookies: dict,
    ) -> Any:
        ...


class _ActionsRunner:
    """
    This is where the user actually runs something.

    Most methods run in a thread (so, be careful when talking to the database).

    We have to take care of making a run with the proper environment,
    creating the run, collecting output info, etc.
    """

    def __init__(
        self,
        action_package: "ActionPackage",
        action: "Action",
        input_schema_dict: dict,
        output_schema_dict: dict,
        input_validator: Callable[[dict], None],
        output_validator: Callable[[dict], None],
        inputs: dict,
        response_handler: IResponseHandler,
        headers: dict,
        cookies: dict,
        process_pool_generation: int,
    ) -> None:
        """
        Constructor. Still running in the main thread.
        """
        from concurrent.futures import Future
        from typing import Optional

        from actions.server._gen_ids import gen_uuid
        from actions.server._models import Run

        self.action_package = action_package
        self.action = action
        self.input_schema_dict = input_schema_dict
        self.output_schema_dict = output_schema_dict
        self.input_validator = input_validator
        self.output_validator = output_validator
        self.inputs = inputs
        self.response_handler = response_handler
        self.headers = headers
        self.cookies = cookies
        self.process_pool_generation = process_pool_generation

        timeout = headers.get(HEADER_ACTIONS_ASYNC_TIMEOUT, None)
        if timeout is not None:
            timeout = float(timeout)

        self.request_id: str = headers.get(HEADER_ACTIONS_REQUEST_ID, "")
        self.timeout: Optional[float] = timeout
        self.callback_url: Optional[str] = headers.get(
            HEADER_ACTIONS_ASYNC_CALLBACK, None
        )
        self._future: Optional[Future] = None
        # Reject invalid input before allocating artifacts or admitting a Run.
        try:
            input_validator(inputs)
        except Exception as e:
            raise RequestValidationError(
                [
                    f"The received input arguments (sent in the body) do not conform to the expected API. Details: {e}"
                ]
            )

        with _run_admission.get()():
            self._run_id = gen_uuid("run")
            self._run_status: Optional[int] = None

            self._relative_artifacts_path: str = _create_run_artifacts_dir(
                action, self._run_id
            )

            # The run is created right away so that new queries related to
            # this run will be able to find it (for instance, to cancel it
            # or get the run id from the request id).
            self._run: Run = _create_run(
                action,
                self._run_id,
                inputs,
                self._relative_artifacts_path,
                request_id=self.request_id,
            )

    def run_in_thread(self) -> Any:
        """
        This is where the action is actually run.

        This runs in a thread and spawns a new thread to actually run the
        action (this 2-thread approach is required because we need to be able
        to return to the client while the action is still running in the
        background).

        We have to take care of making a run with the proper environment,
        creating the run, collecting output info, etc.

        The return value is the result of the action (and is what will be
        returned to the client) or a return signalling that it's an async
        return (while the action is still running in the background).
        """
        assert self._future is None, "Future already set"
        from concurrent.futures import TimeoutError

        from actions.server._robo_utils import run_in_thread

        self.response_handler.set_run_id(self._run_id)

        from actions.server._runs_state_cache import get_global_runs_state

        runs_state = get_global_runs_state()
        runtime_info = runs_state.create_run_runtime_info(self._run_id)
        self._runtime_info = runtime_info
        submitted_at = time.monotonic()
        try:
            fut = run_in_thread.run_in_thread(self._run_action)
        except BaseException:
            try:
                from ._models import get_db

                with get_db().connect():
                    _set_run_as_finished_failed(
                        self._run, "Action worker submission failed", submitted_at
                    )
            except Exception:
                log.exception("Failed to record rejected Run %s", self._run_id)
            finally:
                runs_state.discard_run_runtime_info(self._run_id, runtime_info)
            raise
        self._future = fut
        fut.add_done_callback(
            lambda _future: runs_state.discard_run_runtime_info(
                self._run_id, runtime_info
            )
        )

        if self.timeout is None:
            # Wait for the future to be resolved.
            return fut.result()

        if self.timeout == 0:
            # Return immediately.
            return self._async_result()

        try:
            return fut.result(self.timeout)
        except TimeoutError:
            return self._async_result()

    def _async_result(self) -> Any:
        from actions.server._robo_utils import run_in_thread

        self.response_handler.set_async_completion()
        if self.callback_url:
            assert self._future is not None
            # Future serializes registration with completion. A finished Future
            # invokes the hook inline, so never do network IO in the hook.
            self._future.add_done_callback(
                lambda completed: run_in_thread.run_in_thread(self._deliver_callback)
            )
        return "async-return"

    def _run_action(self) -> Any:
        return self._run_action_impl()

    def _deliver_callback(self) -> None:
        import actions_http

        future = self._future
        assert future is not None and self.callback_url
        if future.cancelled() or future.exception() is not None:
            return

        headers = {HEADER_ACTION_SERVER_RUN_ID: self._run_id}
        if self.request_id:
            headers[HEADER_ACTIONS_REQUEST_ID] = self.request_id

        for attempt in range(3):
            if attempt:
                time.sleep(0.5)
            try:
                response = actions_http.post(
                    self.callback_url,
                    json=future.result(),
                    headers=headers,
                    timeout=10,
                    retries=False,
                    redirect=False,
                    preload_content=False,
                )
                try:
                    if 200 <= response.status < 300:
                        return
                    failure = f"HTTP {response.status}"
                finally:
                    response.close()
                    response.release_conn()
            except Exception as exc:
                # Transport errors can embed credential-bearing URLs.
                failure = type(exc).__name__
        log.error(
            "Callback delivery failed for Run %s after 3 attempts (%s)",
            self._run_id,
            failure,
        )

    def _run_action_impl(self) -> Any:
        from concurrent.futures import CancelledError
        from typing import Literal

        from actions.server._actions_process_pool import (
            ActionsProcessPool,
            ProcessHandle,
        )

        action_package: "ActionPackage" = self.action_package
        action: "Action" = self.action
        output_validator: Callable[[dict], None] = self.output_validator
        inputs: dict = self.inputs
        headers: dict = self.headers
        cookies: dict = self.cookies

        from actions.server._settings import get_settings

        from ._actions_process_pool import get_actions_process_pool
        from ._artifact_storage import get_artifact_storage
        from ._models import get_db

        settings = get_settings()
        artifact_storage = get_artifact_storage()

        runtime_info = self._runtime_info

        db = get_db()
        with db.connect():  # Connection is per-thread, so, we need to create a new one.
            actions_process_pool: ActionsProcessPool = get_actions_process_pool()
            process_handle: ProcessHandle
            relative_artifacts_path = self._relative_artifacts_path
            run = self._run

            try:
                # This can take some time to complete if multiple actions are
                # running in parallel (i.e.: the process pool may be full).
                initial_time = time.monotonic()  # Initial time
                if runtime_info.is_canceled():
                    raise CancelledError("Run canceled before process acquisition")
                process_handle_ctx = actions_process_pool.obtain_process_for_action(
                    action,
                    runtime_info,
                    generation=self.process_pool_generation,
                    action_package=action_package,
                )
                with process_handle_ctx as process_handle:
                    initial_time = time.monotonic()
                    run_artifacts_dir = artifact_storage.run_artifacts_dir(
                        relative_artifacts_path
                    )
                    input_json = run_artifacts_dir / "__action_server_inputs.json"
                    input_json.write_bytes(json.dumps(inputs).encode("utf-8"))
                    result_json = run_artifacts_dir / "__action_server_result.json"
                    output_file = run_artifacts_dir / "__action_server_output.txt"

                    returncode: int | Literal["<unset>"] = "<unset>"
                    _set_run_as_running(run, initial_time)

                    def on_cancel(*args, **kwargs):
                        log.info(
                            f"Killing process related to run {run.id} due to cancel request (pid: {process_handle.pid})."
                        )
                        process_handle.kill()

                    with runtime_info.on_cancel.register(on_cancel):
                        if runtime_info.is_canceled():
                            # Cancelled before the run was actually started.
                            raise CancelledError("Run canceled")

                        reuse_process = settings.reuse_processes
                        returncode = process_handle.run_action(
                            run,
                            action_package,
                            action,
                            input_json,
                            run_artifacts_dir,
                            output_file,
                            result_json,
                            headers,
                            cookies,
                            reuse_process,
                        )

                    error_msg = None
                    try:
                        run_result_str: str = result_json.read_text("utf-8", "replace")
                    except Exception:
                        error_msg = (
                            "It was not possible to collect the contents of the "
                            "result (json not created)."
                        )
                    else:
                        try:
                            result_contents = json.loads(run_result_str)
                        except Exception:
                            error_msg = f"Error loading the contents of {run_result_str} as json."

                    if error_msg is not None:
                        if runtime_info.is_canceled():
                            # When cancelled, these errors are expected (so, throw error that it's cancelled
                            # instead of the error message).
                            raise CancelledError(
                                f"Run cancelled, action: {action.name}"
                            )

                        raise RuntimeError(error_msg)

                    ret = result_contents.get("result")
                    result_str: str = json.dumps(ret, indent=4)
                    if ret is not None or returncode == 0:
                        try:
                            output_validator(ret)
                        except Exception as e:
                            show_str = result_str
                            if ret is None:
                                show_str = "None"
                            raise RuntimeError(
                                f"Inconsistent value returned from action.\ni.e.: the returned value: {show_str}\ndoes not match the expected output schema.\n"
                                f"Original error: {e}"
                            )

                    if returncode == 0:
                        _set_run_as_finished_ok(run, result_str, initial_time)
                        return ret

                    else:
                        if runtime_info.is_canceled():
                            raise CancelledError(
                                f"Run cancelled, action: {action.name}"
                            )

                        if ret:
                            # We have a return even with a failure. This means it's
                            # something as a Response(error=error_msg)
                            (
                                _set_run_as_finished_failed_with_response(
                                    run, result_str, initial_time
                                )
                            )
                            return ret

                    raise RuntimeError(  # Error in action itself.
                        result_contents.get(
                            "message",
                            f"Action {action.name} failed with returncode={returncode}",
                        )
                    )

            except BaseException as e:
                try:
                    if runtime_info.is_canceled() or isinstance(e, CancelledError):
                        log.exception(
                            f"Action {action.name} cancelled (run_id={run.id})"
                        )
                        _set_run_as_finished_cancelled(run, str(e), initial_time)
                    else:
                        log.exception(f"Action {action.name} failed (run_id={run.id})")
                        _set_run_as_finished_failed(run, str(e), initial_time)
                except Exception:
                    log.exception(
                        f"INTERNAL ERROR (unexpected) IN ACTION SERVER! Error setting run {run.id} as finished."
                    )

                raise HTTPException(status_code=500, detail=str(e))


def _name_as_class_name(name):
    return name.replace("_", " ").title().replace(" ", "")


def generate_func_from_action(
    action_package: "ActionPackage",
    action: "Action",
    display_name: str,
    *,
    process_pool_generation: int = 0,
) -> Tuple[
    Callable[[Response, Request], Any],
    IInternalFuncAPI,
    dict[str, object],
]:
    """
    This method generates the function which should be called from FastAPI.

    Initially it generated the function with the parameters required to build
    the openapi.json spec properly, but it was changed to deal with the body
    directly and provide the openapi.json bits needed as it's easier and more
    straightforward to deal with the json directly and validate it than to
    create an in-memory python method with the proper signature so that FastAPI
    will do the validation.

    Returns:
        Function/Open API spec for the function
    """
    input_schema_dict = json.loads(action.input_schema)
    output_schema_dict = json.loads(action.output_schema)

    openapi_extra = {
        "requestBody": {
            "content": {
                "application/json": {
                    "schema": input_schema_dict,
                }
            },
            "required": True,
        },
        "responses": {
            "200": {
                "content": {
                    "application/json": {
                        "schema": {
                            **output_schema_dict,
                            **{"title": f"Response for {display_name}"},
                        }
                    }
                },
                "description": "Successful Response",
            },
            "422": {
                "content": {
                    "application/json": {
                        "schema": {"$ref": "#/components/schemas/HTTPValidationError"}
                    }
                },
                "description": "Validation Error",
            },
        },
    }

    try:
        input_validator = _get_json_validator(input_schema_dict)
    except Exception:
        raise RuntimeError(
            f"Error making validator for input schema: {input_schema_dict}"
        )
    try:
        output_validator = _get_json_validator(output_schema_dict)
    except Exception:
        raise RuntimeError(
            f"Error making validator for output schema: {output_schema_dict}"
        )

    # The returned function must be async because we have to request the `body`

    async def func_fast_api(response: Response, request: Request):
        body = await request.body()
        try:
            inputs = json.loads(body)
        except Exception as e:
            raise RequestValidationError(
                [
                    f"The received input arguments (sent in the body) cannot be interpreted as json. Details: {e}"
                ]
            )
        headers = dict((x[0].lower(), x[1]) for x in request.headers.items())
        cookies = dict(request.cookies)
        response_handler = ResponseHandler(response)

        # Only the documented action context may move from HTTP
        # headers to the body. Admission and callback metadata stay server-owned.
        if headers.get(HEADER_ACTION_INVOCATION_CONTEXT):
            if not isinstance(inputs, dict) or "body" not in inputs:
                raise RequestValidationError(
                    ["Expected an invocation envelope with a body."]
                )
            body_inputs = inputs.pop("body")
            for key, value in inputs.items():
                if key != "x-action-context" or not isinstance(value, str):
                    raise RequestValidationError(["Invalid invocation context field."])
                headers[key] = value
            inputs = body_inputs

        return await func_internal(response_handler, inputs, headers, cookies)

    async def func_internal(
        response_handler: IResponseHandler, inputs: Any, headers: dict, cookies: dict
    ) -> Any:
        """
        This is an internal function that actually runs an action (in the threadpool) based on the user's inputs.

        Args:
            response_handler: The response handler to use (where we can set the run id and whether an async completion was done).
            inputs: The inputs to the action (gotten from the request based on the agent input).
            headers: The headers to the action (gotten from the request).
            cookies: The cookies to the action (gotten from the request).

        Returns:
            The result of the action.
        """
        runner = _ActionsRunner(
            action_package,
            action,
            input_schema_dict,
            output_schema_dict,
            input_validator,
            output_validator,
            inputs,
            response_handler,
            headers,
            cookies,
            process_pool_generation=process_pool_generation,
        )
        return await run_in_threadpool(runner.run_in_thread)

    return func_fast_api, func_internal, openapi_extra


def _iter_jsonschema_specifications():
    from pathlib import Path

    import jsonschema_specifications  # type: ignore
    from referencing import Resource

    parent = Path(jsonschema_specifications._core.__file__).absolute().parent

    for version in (parent / "schemas").iterdir():
        if version.name.startswith("."):
            continue
        for child in version.iterdir():
            children = [child] if child.is_file() else child.iterdir()
            for path in children:
                if path.name.startswith("."):
                    continue
                contents = json.loads(path.read_text(encoding="utf-8"))
                yield Resource.from_contents(contents)


def _fix_jsonschema_specifications():
    import jsonschema_specifications  # type: ignore
    from referencing.jsonschema import EMPTY_REGISTRY as _EMPTY_REGISTRY

    REGISTRY = (_iter_jsonschema_specifications() @ _EMPTY_REGISTRY).crawl()
    jsonschema_specifications.REGISTRY = REGISTRY


def _get_json_validator(schema: dict):
    # Dirty hack to make jsonschema_specifications work with pyoxidizer.
    # see: https://github.com/python-jsonschema/jsonschema-specifications/issues/61
    _fix_jsonschema_specifications()

    from jsonschema.validators import validator_for

    cls = validator_for(schema)
    cls.check_schema(schema)
    instance = cls(schema)
    return instance.validate


async def execute_action_for_scheduler(
    action: "Action",
    action_package: "ActionPackage",
    run_id: str,
    inputs: dict,
    relative_artifacts_dir: str,
) -> Tuple[bool, Any]:
    """
    Execute an action for the scheduler.

    This function is designed to be called by the scheduler to execute an action
    without requiring HTTP request/response handling.

    Args:
        action: The action to execute
        action_package: The action package containing the action
        run_id: The run ID (already created in the database)
        inputs: The input data for the action
        relative_artifacts_dir: Path to the artifacts directory (relative to settings.artifacts_dir)

    Returns:
        Tuple of (success: bool, result: Any)
        - success is True if the action completed successfully
        - result is the action result or error message
    """
    from concurrent.futures import CancelledError

    from actions.server._actions_process_pool import (
        ActionsProcessPool,
        get_actions_process_pool,
    )
    from actions.server._runs_state_cache import get_global_runs_state
    from actions.server._settings import get_settings

    from ._models import Run, get_db

    settings = get_settings()
    actions_process_pool: ActionsProcessPool = get_actions_process_pool()
    process_pool_generation = actions_process_pool.generation
    from ._artifact_storage import get_artifact_storage

    artifact_storage = get_artifact_storage()
    global_runs_state = get_global_runs_state()
    runtime_info = global_runs_state.create_run_runtime_info(run_id)

    db = get_db()

    # Get the run from the database
    with db.connect():
        run = db.first(Run, "SELECT * FROM run WHERE id = ?", [run_id])

    def _execute_in_thread():
        with db.connect():
            try:
                initial_time = time.monotonic()
                process_handle_ctx = actions_process_pool.obtain_process_for_action(
                    action,
                    runtime_info,
                    generation=process_pool_generation,
                    action_package=action_package,
                )
                with process_handle_ctx as process_handle:
                    initial_time = time.monotonic()
                    run_artifacts_dir = artifact_storage.run_artifacts_dir(
                        relative_artifacts_dir
                    )
                    input_json = run_artifacts_dir / "__action_server_inputs.json"
                    input_json.write_bytes(json.dumps(inputs).encode("utf-8"))
                    result_json = run_artifacts_dir / "__action_server_result.json"
                    output_file = run_artifacts_dir / "__action_server_output.txt"

                    _set_run_as_running(run, initial_time)

                    def on_cancel(*args, **kwargs):
                        log.info(
                            f"Killing process for scheduled run {run_id} due to cancel (pid: {process_handle.pid})."
                        )
                        process_handle.kill()

                    with runtime_info.on_cancel.register(on_cancel):
                        if runtime_info.is_canceled():
                            raise CancelledError("Run canceled")

                        reuse_process = settings.reuse_processes
                        returncode = process_handle.run_action(
                            run,
                            action_package,
                            action,
                            input_json,
                            run_artifacts_dir,
                            output_file,
                            result_json,
                            {},  # headers - empty for scheduler
                            {},  # cookies - empty for scheduler
                            reuse_process,
                        )

                    error_msg = None
                    try:
                        run_result_str: str = result_json.read_text("utf-8", "replace")
                    except Exception:
                        error_msg = "Failed to read action result (json not created)."
                    else:
                        try:
                            result_contents = json.loads(run_result_str)
                        except Exception:
                            error_msg = "Error parsing action result as JSON."

                    if error_msg is not None:
                        if runtime_info.is_canceled():
                            raise CancelledError(
                                f"Run cancelled, action: {action.name}"
                            )
                        _set_run_as_finished_failed(run, error_msg, initial_time)
                        return (False, error_msg)

                    ret = result_contents.get("result")
                    result_str: str = json.dumps(ret, indent=4)

                    if returncode == 0:
                        _set_run_as_finished_ok(run, result_str, initial_time)
                        return (True, ret)
                    else:
                        if runtime_info.is_canceled():
                            raise CancelledError(
                                f"Run cancelled, action: {action.name}"
                            )

                        if ret:
                            _set_run_as_finished_failed_with_response(
                                run, ret, initial_time
                            )
                            return (False, ret)

                        error_msg = result_contents.get(
                            "message", f"Action failed with return code {returncode}"
                        )
                        _set_run_as_finished_failed(run, error_msg, initial_time)
                        return (False, error_msg)

            except CancelledError as e:
                _set_run_as_finished_cancelled(run, str(e), time.monotonic())
                return (False, str(e))
            except Exception as e:
                log.exception(f"Error executing scheduled action {action.name}")
                _set_run_as_finished_failed(run, str(e), time.monotonic())
                return (False, str(e))

    import asyncio

    from actions.server._robo_utils import run_in_thread

    worker = run_in_thread.run_in_thread_asyncio(_execute_in_thread)
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        # Losing the Schedule claim must also stop the admitted Run.
        runtime_info.cancel()
        await asyncio.shield(worker)
        raise
