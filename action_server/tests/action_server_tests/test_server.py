import asyncio
import json
import os
import sys
import time
from pathlib import Path

import pytest
from action_server_tests.fixtures import ActionServerClient, ActionServerProcess

from actions.server._settings import HEADER_ACTION_SERVER_RUN_ID


@pytest.mark.integration_test
def test_action_server_starts(action_server_process: ActionServerProcess, tmpdir):
    action_server_process.start(db_file="server.db")
    assert action_server_process.port > 0
    assert action_server_process.host == "localhost"

    p = Path(str(tmpdir)) / ".sema4ai-test-action-server"
    assert p.exists()
    assert (p / "server.db").exists()


@pytest.mark.integration_test
def test_action_server_in_memory_db(action_server_process: ActionServerProcess, tmpdir):
    action_server_process.start()  # Default is starting in-memory
    assert action_server_process.port > 0
    assert action_server_process.host == "localhost"

    p = Path(str(tmpdir)) / ".sema4ai-test-action-server"
    assert p.exists()
    assert not (p / "server.db").exists()


@pytest.mark.integration_test
def test_schema_request_no_actions_registered(
    client: ActionServerClient, data_regression
) -> None:
    from action_server_tests.fixtures import fix_openapi_json

    openapi_json = client.get_openapi_json()
    data_regression.check(fix_openapi_json(json.loads(openapi_json)))


@pytest.mark.integration_test
def test_bad_return_on_no_conda(
    action_server_process: ActionServerProcess,
    client: ActionServerClient,
) -> None:
    from action_server_tests.fixtures import (
        BUILD_ENV_IN_TESTS_TIMEOUT,
        get_in_resources,
    )

    calculator = get_in_resources("no_conda", "calculator")
    action_server_process.start(
        db_file="server.db",
        cwd=calculator,
        actions_sync=True,
        timeout=BUILD_ENV_IN_TESTS_TIMEOUT,
        lint=False,
    )
    found = client.post_error("api/actions/calculator/bad-return-none/run", 500)
    message = found.json()["message"]
    assert message == (
        "Inconsistent value returned from action.\n"
        "i.e.: the returned value: None\n"
        "does not match the expected output schema.\n"
        "Original error: None is not of type 'string'\n\n"
        "Failed validating 'type' in schema:\n"
        "    {'type': 'string', 'description': ''}\n\n"
        "On instance:\n    None"
    )


@pytest.mark.integration_test
def test_run_id_in_response_header(
    action_server_process: ActionServerProcess,
    client: ActionServerClient,
) -> None:
    from action_server_tests.fixtures import (
        BUILD_ENV_IN_TESTS_TIMEOUT,
        get_in_resources,
    )
    from actions._logging._log_formatting import (
        pretty_format_logs_from_log_html_contents,
    )

    calculator = get_in_resources("no_conda", "calculator")
    action_server_process.start(
        db_file="server.db",
        cwd=calculator,
        actions_sync=True,
        timeout=BUILD_ENV_IN_TESTS_TIMEOUT,
    )
    import requests

    result = requests.post(
        client.build_full_url("api/actions/calculator/calculator-sum/run"),
        json={"v1": 1.0, "v2": 2.0},
    )
    assert result.status_code == 200
    assert json.loads(result.text) == 3.0
    run_id = result.headers[HEADER_ACTION_SERVER_RUN_ID]

    result = requests.get(
        client.build_full_url(f"api/runs/{run_id}"),
    )

    run_info = result.json()
    assert json.loads(run_info["inputs"]) == {"v1": 1.0, "v2": 2.0}
    assert json.loads(run_info["result"]) == 3.0
    assert run_info["id"] == run_id

    artifacts_response = client.get_json(
        f"api/runs/{run_id}/artifacts/text-content",
        params={"artifact_names": "log.html"},
    )
    log_html_contents = artifacts_response["log.html"]
    log_pretty_printed = pretty_format_logs_from_log_html_contents(log_html_contents)

    # Note: there are more contents, but the ones below are the ones we cane about
    expected = """
SR: calculator_actions.py - calculator_sum
    ST: Collect actions
    ET: PASS
    ST: calculator_sum
        SE: METHOD: calculator_sum
            EA: float: v1: 1.0
            EA: float: v2: 2.0
            R: float: 3.0
        EE: METHOD: PASS
        SE: METHOD: on_teardown_save_result
        EE: METHOD: PASS
    ET: PASS
    ST: Teardown actions
    ET: PASS
ER: PASS
"""

    for line in expected.splitlines():
        line = line.strip()
        assert line in log_pretty_printed, f"'{line}' not in:\n{log_pretty_printed}"

    # Also get the log.html through the {run_id}/log.html route
    log_html_contents = client.get_str(
        f"api/runs/{run_id}/log.html",
    )
    log_pretty_printed = pretty_format_logs_from_log_html_contents(log_html_contents)
    for line in expected.splitlines():
        line = line.strip()
        assert line in log_pretty_printed, f"'{line}' not in:\n{log_pretty_printed}"

    # Now, delete the log.html from disk and see that we "generate" a log.html on demand.
    # Note: we have to search for the log.html in the artifacts directory (glob recursively)
    artifacts_dir = action_server_process.datadir / "artifacts" / run_id
    log_html_path = artifacts_dir / "log.html"
    assert log_html_path.exists()
    log_html_path.unlink()
    assert not log_html_path.exists()

    log_html_contents = client.get_str(
        f"api/runs/{run_id}/log.html",
    )
    log_pretty_printed = pretty_format_logs_from_log_html_contents(log_html_contents)
    for line in expected.splitlines():
        line = line.strip()
        assert line in log_pretty_printed, f"'{line}' not in:\n{log_pretty_printed}"


@pytest.mark.integration_test
def test_global_return_reuse_process(
    action_server_process: ActionServerProcess,
    client: ActionServerClient,
) -> None:
    from action_server_tests.fixtures import (
        BUILD_ENV_IN_TESTS_TIMEOUT,
        get_in_resources,
    )

    calculator = get_in_resources("no_conda", "calculator")
    action_server_process.start(
        db_file="server.db",
        cwd=calculator,
        actions_sync=True,
        timeout=BUILD_ENV_IN_TESTS_TIMEOUT,
        min_processes=1,
        max_processes=1,
        reuse_processes=True,
    )
    found = client.post_get_str(
        "api/actions/calculator/global-return-reuse-process/run", {}
    )
    assert found == '"1"'
    found = client.post_get_str(
        "api/actions/calculator/global-return-reuse-process/run", {}
    )
    assert found == '"2"'


@pytest.mark.parametrize(
    "strategy",
    ["no-conda", "package.yaml", "package.yaml:uv"],
)
def test_import_action_server_strategies(
    action_server_datadir: Path,
    strategy: str,
) -> None:
    from action_server_tests.fixtures import actions_server_run, get_in_resources

    from actions.server._models import Action, ActionPackage, load_db

    if strategy == "package.yaml":
        root_dir = get_in_resources("hello")
    elif strategy == "package.yaml:uv":
        root_dir = get_in_resources("hello_uv")
    else:
        assert strategy == "no-conda"
        root_dir = get_in_resources("no_conda", "greeter")

    actions_server_run(
        [
            "import",
            f"--dir={root_dir}",
            "--db-file=server.db",
            "-v",
            "--datadir",
            action_server_datadir,
        ],
        returncode=0,
    )

    db_path = action_server_datadir / "server.db"
    with load_db(db_path) as db:
        with db.connect():
            actions = db.all(Action)
            action_packages = db.all(ActionPackage)

            assert len(action_packages) == 1
            action_package = next(iter(action_packages))
            env = json.loads(action_package.env_json)

            if strategy in ("package.yaml", "package.yaml:uv"):
                # hello
                assert len(actions) == 1
                assert env.get("PYTHON_EXE") not in (
                    None,
                    "",
                    sys.executable,
                ), "Expected custom env"
            else:
                # no_conda/greeter
                assert env.get("PYTHON_EXE") in (
                    None,
                    "",
                    sys.executable,
                ), "Expected current env"
                assert strategy == "no-conda"
                assert len(actions) == 1


def test_import_default_value(
    tmpdir,
    action_server_datadir: Path,
) -> None:
    from action_server_tests.fixtures import actions_server_run

    from actions.server._database import Database
    from actions.server._models import Action, load_db

    action_server_datadir.mkdir(parents=True, exist_ok=True)
    db_path = action_server_datadir / "server.db"
    assert not db_path.exists()

    calculator = Path(tmpdir) / "v1" / "calculator" / "action_calculator.py"
    calculator.parent.mkdir(parents=True, exist_ok=True)
    calculator.write_text(
        """
from actions import action

@action
def calculator_sum(v1: int = 5) -> float:
    return v1 + v2
"""
    )

    actions_server_run(
        [
            "import",
            f"--dir={calculator.parent}",
            "--db-file=server.db",
            "-v",
            "--skip-lint",
            "--datadir",
            action_server_datadir,
        ],
        returncode=0,
    )

    db: Database
    with load_db(db_path) as db:
        with db.connect():
            actions = db.all(Action)
            assert len(actions) == 1
            assert json.loads(actions[0].input_schema) == {
                "properties": {
                    "v1": {
                        "type": "integer",
                        "description": "",
                        "title": "V1",
                        "default": 5,
                    }
                },
                "type": "object",
            }


@pytest.mark.integration_test
def test_is_consequential_openapi_spec(
    action_server_process: ActionServerProcess,
    data_regression,
    tmpdir,
    action_server_datadir: Path,
    client: ActionServerClient,
) -> None:
    from action_server_tests.fixtures import fix_openapi_json

    action_server_datadir.mkdir(parents=True, exist_ok=True)
    db_path = action_server_datadir / "server.db"
    assert not db_path.exists()

    calculator = Path(tmpdir) / "v1" / "calculator" / "action_calculator.py"
    calculator.parent.mkdir(parents=True, exist_ok=True)
    calculator.write_text(
        """
from actions import action

@action(is_consequential=False)
def calculator_sum(v1: float, v2: float) -> float:
    return v1 + v2
"""
    )

    action_server_process.start(
        actions_sync=True, cwd=calculator.parent, db_file="server.db"
    )
    data_regression.check(fix_openapi_json(json.loads(client.get_openapi_json())))


@pytest.mark.integration_test
def test_import_no_conda(
    action_server_process: ActionServerProcess,
    data_regression,
    str_regression,
    tmpdir,
    action_server_datadir: Path,
    client: ActionServerClient,
) -> None:
    from action_server_tests.fixtures import actions_server_run, fix_openapi_json

    from actions.server._database import Database
    from actions.server._models import Action, load_db

    action_server_datadir.mkdir(parents=True, exist_ok=True)
    db_path = action_server_datadir / "server.db"
    assert not db_path.exists()

    calculator = Path(tmpdir) / "v1" / "calculator" / "action_calculator.py"
    calculator.parent.mkdir(parents=True, exist_ok=True)
    calculator.write_text(
        """
from actions import action

@action
def calculator_sum(v1: float, v2: float) -> float:
    return v1 + v2
"""
    )

    actions_server_run(
        [
            "import",
            f"--dir={calculator.parent}",
            "--db-file=server.db",
            "-v",
            "--skip-lint",
            "--datadir",
            action_server_datadir,
        ],
        returncode=0,
    )

    db: Database
    with load_db(db_path) as db:
        with db.connect():
            actions = db.all(Action)
            assert len(actions) == 1

    calculator.write_text(
        """
from actions import action

@action
def calculator_sum(v1: str, v2: str) -> str:
    return v1 + v2

@action
def another_action(a1: str, a2: str) -> str:
    return a1 + a2
"""
    )

    actions_server_run(
        [
            "import",
            f"--dir={calculator.parent}",
            "--db-file=server.db",
            "-v",
            "--skip-lint",
            "--datadir",
            action_server_datadir,
        ],
        returncode=0,
    )

    with load_db(db_path) as db:
        action_name_to_schema = {}
        with db.connect():
            actions = db.all(Action)
            assert len(actions) == 2
            for action in actions:
                action_name_to_schema[action.name] = action.input_schema
                assert action.enabled

    data_regression.check(
        action_name_to_schema, basename="test_import_no_conda_schema1"
    )

    calculator.write_text(
        """
from actions import action

@action
def calculator_sum(v1: float, v2: float) -> float:
    return v1 + v2
"""
    )

    action_server_process.start(
        actions_sync=True, cwd=calculator.parent, db_file="server.db"
    )
    # At this point the `another_action` is in the db, but it should be
    # disabled.

    # Check that it doesn't appear in the open api spec.
    str_regression.check(
        json.dumps(fix_openapi_json(json.loads(client.get_openapi_json())), indent=4)
    )

    action_server_process.stop()

    with load_db(db_path) as db:
        action_name_to_enabled = {}
        with db.connect():
            actions = db.all(Action)
            assert len(actions) == 2
            for action in actions:
                action_name_to_enabled[action.name] = action.enabled

    assert action_name_to_enabled == {"calculator_sum": True, "another_action": False}


@pytest.mark.integration_test
def test_full_run(
    action_server_process: ActionServerProcess,
    data_regression,
    base_case,
    client: ActionServerClient,
) -> None:
    from action_server_tests.fixtures import fix_openapi_json
    from actions._logging._log_formatting import (
        pretty_format_logs_from_log_html_contents,
    )

    from actions.server._database import Database, str_to_datetime
    from actions.server._models import Run, RunStatus, load_db

    openapi_json = client.get_openapi_json()
    data_regression.check(fix_openapi_json(json.loads(openapi_json)))

    db_path = base_case.db_path

    found = client.post_get_str("api/actions/greeter/greet/run", {"name": "Foo"})
    assert found == '"Hello Mr. Foo."', f"{found} != '\"Hello Mr. Foo.\"'"

    # 500 seems appropriate here as the user action didn't complete properly.
    client.post_error("api/actions/calculator/broken-action/run", 500)

    db: Database
    with load_db(db_path) as db:
        with db.connect():
            runs = db.all(Run)
            assert len(runs) == 2
            assert runs[0].status == RunStatus.PASSED
            assert runs[0].inputs == '{"name": "Foo"}'
            assert runs[0].result == '"Hello Mr. Foo."'

            assert runs[1].status == RunStatus.FAILED
            assert runs[1].inputs == "{}"
            assert runs[1].result is None

            for run in runs:
                assert (
                    run.run_time is not None and run.run_time > 0 and run.run_time < 100
                )

                # Just check that it works.
                str_to_datetime(run.start_time)

            # Check for the first run (where we write a custom artifact).
            run = runs[0]

            found = client.get_json(f"api/runs/{run.id}/artifacts")
            assert sorted(x["name"] for x in found) == sorted(
                (
                    "__action_server_inputs.json",
                    "log.html",
                    "output.robolog",
                    "__action_server_output.txt",
                    "__action_server_result.json",
                    "subdir/myfile.txt",
                )
            )

            # Multiple text files
            found = client.get_json(
                f"api/runs/{run.id}/artifacts/text-content",
                params=[
                    ("artifact_names", "__action_server_output.txt"),
                    ("artifact_names", "output.robolog"),
                ],
            )
            assert len(found) == 2
            assert (
                "Collecting action greet from: greeter_action.py"
                in found["__action_server_output.txt"]
            )
            assert '"PASS"' in found["output.robolog"]

            # Multiple given regexp
            found = client.get_json(
                f"api/runs/{run.id}/artifacts/text-content",
                params={"artifact_name_regexp": "__action_server.*"},
            )
            assert len(found) == 3

            # Just a single binary artifact
            found = client.get_str(
                f"api/runs/{run.id}/artifacts/binary-content",
                params={"artifact_name": "__action_server_output.txt"},
            )

            assert "Collecting action greet from: greeter_action.py" in found

            # Check that the contents of the log.html have what we expect.
            log_html_contents = client.get_str(
                f"api/runs/{run.id}/artifacts/binary-content",
                params={"artifact_name": "log.html"},
            )
            contents = pretty_format_logs_from_log_html_contents(log_html_contents)
            assert "EA: str: name: 'Foo'" in contents
            assert "R: str: 'Hello Mr. Foo.'" in contents


@pytest.mark.integration_test
def test_full_run_with_env_build(
    action_server_process: ActionServerProcess,
    data_regression,
    client: ActionServerClient,
    tmpdir,
) -> None:
    from action_server_tests.fixtures import (
        BUILD_ENV_IN_TESTS_TIMEOUT,
        get_in_resources,
    )
    from actions._logging._log_formatting import (
        pretty_format_logs_from_log_html_contents,
    )

    project = get_in_resources("hello_uv")
    action_server_process.start(
        db_file="server.db",
        cwd=project,
        actions_sync=True,
        timeout=BUILD_ENV_IN_TESTS_TIMEOUT,
        lint=False,
        env={
            "ROBOT_ROOT": str(tmpdir / "bad_root")
        },  # That's ok, the action server manages it properly.
    )

    response = client.post_get_response(
        "api/actions/hello-uv/hello/run", {"name": "Foo"}
    )
    found = response.text
    assert found == '"Hello Mr. Foo."', f"{found} != '\"Hello Mr. Foo.\"'"
    run_id = response.headers[HEADER_ACTION_SERVER_RUN_ID]

    # Check that the contents of the log.html have what we expect.
    log_html_contents = client.get_str(
        f"api/runs/{run_id}/artifacts/binary-content",
        params={"artifact_name": "log.html"},
    )
    contents = pretty_format_logs_from_log_html_contents(log_html_contents)
    assert "EA: str: name: 'Foo'" in contents
    assert "R: str: 'Hello Mr. Foo.'" in contents


@pytest.mark.integration_test
def test_routes(action_server_process: ActionServerProcess, data_regression):
    from action_server_tests.fixtures import fix_openapi_json
    from action_server_tests.sample_data import ACTION, ACTION_PACKAGE, RUN, RUN2

    from actions.server._database import Database
    from actions.server._models import create_db

    action_server_process.datadir.mkdir(parents=True, exist_ok=True)
    db_path = action_server_process.datadir / "server.db"
    db: Database
    with create_db(db_path) as db:
        with db.transaction():
            db.insert(ACTION_PACKAGE)
            db.insert(ACTION)
            db.insert(RUN)
            db.insert(RUN2)

    action_server_process.start(db_file="server.db")

    client = ActionServerClient(action_server_process)
    openapi_json = client.get_openapi_json()
    spec = json.loads(openapi_json)
    data_regression.check(fix_openapi_json(spec))

    runs = client.get_json("/api/runs")
    assert len(runs) == 2
    run0 = client.get_json(f"/api/runs/{runs[0]['id']}")
    assert run0["id"] == runs[0]["id"]

    client.get_error("/api/runs/bad-run-id", 404)


@pytest.mark.integration_test
def test_summary_run_list_is_bounded_and_legacy_list_and_detail_remain_full(
    action_server_process: ActionServerProcess,
):
    from dataclasses import replace

    from action_server_tests.sample_data import RUN, RUN2

    from actions.server._models import create_db

    input_payload = json.dumps(
        {"credential_like_value": "input-secret", "padding": "i" * 512_000}
    )
    result_payload = json.dumps(
        {"credential_like_value": "result-secret", "padding": "r" * 512_000}
    )
    sensitive_run = replace(
        RUN,
        id="run-sensitive-payload",
        numbered_id=3,
        inputs=input_payload,
        result=result_payload,
        error_message="error-secret",
    )
    robot_run = replace(
        RUN2,
        id="run-robot-summary",
        numbered_id=0,
        run_type="robot",
        action_id="",
        robot_package_path="p" * 4096,
        robot_task_name="t" * 2048,
    )

    action_server_process.datadir.mkdir(parents=True, exist_ok=True)
    with create_db(action_server_process.datadir / "server.db") as db:
        with db.transaction():
            db.insert(RUN)
            db.insert(RUN2)
            db.insert(sensitive_run)
            db.insert(robot_run)

    action_server_process.start(
        db_file="server.db",
        env={
            "ACTIONS_HOME": str(action_server_process.datadir / ".actions"),
            "ROBOTS_HOME": str(action_server_process.datadir / ".robots"),
        },
    )
    client = ActionServerClient(action_server_process)

    legacy_response = client.get_get_response("/api/runs", None)
    assert legacy_response.status_code == 200
    legacy_body = legacy_response.text
    assert len(legacy_body) > 1_000_000
    assert "input-secret" in legacy_body
    assert "result-secret" in legacy_body
    assert "error-secret" in legacy_body

    response = client.get_get_response("/api/runs/summary", None, params={"limit": 1})
    assert response.status_code == 200
    summary_body = response.text
    assert len(summary_body) < 16_384
    summaries = json.loads(summary_body)
    assert len(summaries) == 1
    summary = summaries[0]
    assert summary["id"] == sensitive_run.id
    for detail_field in (
        "inputs",
        "result",
        "error_message",
        "relative_artifacts_dir",
        "stdout",
        "stderr",
    ):
        assert detail_field not in summary
    assert "input-secret" not in summary_body
    assert "result-secret" not in summary_body
    assert "error-secret" not in summary_body

    paged_response = client.get_get_response(
        "/api/runs/summary", None, params={"limit": 1, "offset": 1}
    )
    assert paged_response.status_code == 200
    paged = json.loads(paged_response.text)
    assert [item["id"] for item in paged] == [RUN2.id]

    robot_response = client.get_get_response(
        "/api/runs/summary",
        None,
        params={"run_type": "robot", "limit": 1},
    )
    robot_summary = json.loads(robot_response.text)[0]
    assert robot_summary["id"] == robot_run.id
    assert len(robot_summary["robot_package_path"]) == 256
    assert robot_summary["robot_package_path"].endswith("…")
    assert len(robot_summary["robot_task_name"]) == 128
    assert robot_summary["robot_task_name"].endswith("…")

    import actions_http

    oversized_limit = actions_http.get(
        client.build_full_url("/api/runs/summary?limit=201"),
        **client.requests_kwargs(),
    )
    assert oversized_limit.status_code == 422

    detail_response = client.get_get_response(f"/api/runs/{sensitive_run.id}", None)
    assert detail_response.status_code == 200
    detail = json.loads(detail_response.text)
    assert detail["inputs"] == input_payload
    assert detail["result"] == result_payload
    assert detail["error_message"] == "error-secret"


@pytest.mark.integration_test
def test_summary_run_list_reports_corrupt_identity_without_disclosing_it(
    action_server_process: ActionServerProcess,
):
    from dataclasses import replace

    from action_server_tests.sample_data import RUN

    from actions.server._models import create_db

    private_bad_id = "corrupt-run-id-" + ("x" * 200)
    action_server_process.datadir.mkdir(parents=True, exist_ok=True)
    with create_db(action_server_process.datadir / "server.db") as db:
        with db.transaction():
            db.insert(replace(RUN, id=private_bad_id, numbered_id=1))

    action_server_process.start(db_file="server.db")
    client = ActionServerClient(action_server_process)
    import actions_http

    response = actions_http.get(
        client.build_full_url("/api/runs/summary"), **client.requests_kwargs()
    )

    assert response.status_code == 503
    assert response.text
    assert private_bad_id not in response.text
    assert "inputs" not in response.text
    assert "result" not in response.text


def test_run_summary_state_selects_only_summary_columns(monkeypatch, tmp_path):
    from dataclasses import replace

    from action_server_tests.sample_data import RUN

    from actions.server._models import create_db
    from actions.server._runs_state_cache import RunsState

    run = replace(
        RUN, inputs="input-secret" * 100_000, result="result-secret" * 100_000
    )
    with create_db(tmp_path / "server.db") as db:
        with db.transaction():
            db.insert(run)

        queries = []
        select = db.select

        def capture_select(model, sql, values=None):
            queries.append((model, sql, values))
            return select(model, sql, values)

        monkeypatch.setattr(db, "select", capture_select)
        state = RunsState(db)
        with state.semaphore:
            records = state.get_current_run_summaries(limit=1)

    assert len(records) == 1
    assert records[0].id == run.id
    assert not hasattr(records[0], "inputs")
    assert not hasattr(records[0], "result")
    assert not hasattr(records[0], "error_message")
    assert len(queries) == 1
    sql = queries[0][1]
    assert sql.startswith(
        "SELECT id, status, action_id, start_time, run_time, numbered_id, run_type, "
    )
    assert "robot_package_path, robot_task_name FROM run" in sql
    assert "SELECT *" not in sql
    assert "inputs" not in sql
    assert "result" not in sql
    assert "error_message" not in sql


def test_run_summary_invalid_database_text_returns_service_unavailable(
    monkeypatch, tmp_path
):
    from action_server_tests.sample_data import RUN

    from actions.server import _runs_state_cache
    from actions.server._api_run import list_run_summaries
    from actions.server._models import RUN_SUMMARY_UNAVAILABLE_MESSAGE, create_db
    from actions.server._runs_state_cache import RunsState

    with create_db(tmp_path / "server.db") as db:
        with db.transaction():
            db.insert(RUN)
            # Insert a real SQLite BLOB. Bound, valid UTF-8 bytes are decoded
            # by the database adapter before reaching the summary projection.
            db.execute(
                "UPDATE run SET robot_package_path=X'636F7272757074FF' WHERE id=?",
                [RUN.id],
            )

        state = RunsState(db)
        monkeypatch.setattr(_runs_state_cache, "get_global_runs_state", lambda: state)
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as error:
            list_run_summaries()

    assert error.value.status_code == 503
    assert error.value.detail == RUN_SUMMARY_UNAVAILABLE_MESSAGE
    assert "corrupt" not in str(error.value.detail)


def test_run_summary_fields_have_a_finite_page_budget():
    from types import SimpleNamespace

    from pydantic import ValidationError

    from actions.server._models import (
        RUN_LIST_MAX_ACTION_ID_CHARS,
        RUN_LIST_MAX_ACTION_NAME_CHARS,
        RUN_LIST_MAX_ID_CHARS,
        RUN_LIST_MAX_ITEMS,
        RUN_LIST_MAX_RESPONSE_BYTES,
        RUN_LIST_MAX_ROBOT_PACKAGE_PATH_CHARS,
        RUN_LIST_MAX_ROBOT_TASK_NAME_CHARS,
        RUN_LIST_MAX_START_TIME_CHARS,
        RunListItemModel,
    )

    run = SimpleNamespace(
        id="\x00" * RUN_LIST_MAX_ID_CHARS,
        status=4,
        action_id="\x00" * RUN_LIST_MAX_ACTION_ID_CHARS,
        start_time="\x00" * RUN_LIST_MAX_START_TIME_CHARS,
        run_time=1_000_000_000,
        numbered_id=9_223_372_036_854_775_807,
        run_type="robot",
        action_name="\x00" * (RUN_LIST_MAX_ACTION_NAME_CHARS * 4),
        robot_package_path="\x00" * (RUN_LIST_MAX_ROBOT_PACKAGE_PATH_CHARS * 4),
        robot_task_name="\x00" * (RUN_LIST_MAX_ROBOT_TASK_NAME_CHARS * 4),
    )
    summary = RunListItemModel.from_run(run).model_dump()
    assert summary["id"] == run.id
    assert summary["action_id"] == run.action_id
    assert summary["start_time"] == run.start_time
    assert len(summary["action_name"]) == RUN_LIST_MAX_ACTION_NAME_CHARS
    assert len(summary["robot_package_path"]) == RUN_LIST_MAX_ROBOT_PACKAGE_PATH_CHARS
    assert len(summary["robot_task_name"]) == RUN_LIST_MAX_ROBOT_TASK_NAME_CHARS
    assert summary["action_name"].endswith("…")
    assert summary["robot_package_path"].endswith("…")
    assert summary["robot_task_name"].endswith("…")
    assert "inputs" not in summary
    assert "result" not in summary
    assert "error_message" not in summary

    worst_case_page = json.dumps(
        [summary] * RUN_LIST_MAX_ITEMS,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    assert len(worst_case_page) <= RUN_LIST_MAX_RESPONSE_BYTES

    for field, max_chars in (
        ("id", RUN_LIST_MAX_ID_CHARS),
        ("action_id", RUN_LIST_MAX_ACTION_ID_CHARS),
    ):
        invalid_identity = SimpleNamespace(
            **{**run.__dict__, field: "x" * (max_chars + 1)}
        )
        with pytest.raises(ValidationError):
            RunListItemModel.from_run(invalid_identity)


def test_run_api_openapi_distinguishes_legacy_summary_and_detail_contracts():
    from fastapi import FastAPI

    from actions.server._api_run import run_api_router

    app = FastAPI()
    app.include_router(run_api_router)
    spec = app.openapi()

    legacy_items = spec["paths"]["/api/runs"]["get"]["responses"]["200"]["content"][
        "application/json"
    ]["schema"]["items"]["$ref"]
    summary_operation = spec["paths"]["/api/runs/summary"]["get"]
    summary_items = summary_operation["responses"]["200"]["content"][
        "application/json"
    ]["schema"]["items"]["$ref"]
    detail_schema = spec["paths"]["/api/runs/{run_id}"]["get"]["responses"]["200"][
        "content"
    ]["application/json"]["schema"]["$ref"]

    assert legacy_items == "#/components/schemas/RunDetailModel"
    assert summary_items == "#/components/schemas/RunListItemModel"
    assert detail_schema == "#/components/schemas/RunDetailModel"
    assert {parameter["name"] for parameter in summary_operation["parameters"]} == {
        "run_type",
        "limit",
        "search",
        "day",
        "status",
        "action",
        "package",
        "offset",
    }
    summary_fields = spec["components"]["schemas"]["RunListItemModel"]["properties"]
    assert all(
        field not in summary_fields
        for field in (
            "inputs",
            "result",
            "error_message",
            "relative_artifacts_dir",
            "stdout",
            "stderr",
        )
    )


@pytest.mark.integration_test
@pytest.mark.parametrize(
    "path",
    [
        "/overview",
        "/schedules",
        "/robots",
        "/work-items",
        "/analytics",
        "/logs/run-1",
        "/artifacts/run-1",
    ],
)
def test_runtime_deep_links_serve_frontend_index(
    action_server_process: ActionServerProcess,
    client: ActionServerClient,
    path: str,
) -> None:
    action_server_process.start()

    response = client.get_str(path)

    assert '<div id="root"></div>' in response


@pytest.mark.integration_test
def test_runtime_artifact_download_survives_frontend_fallback(
    action_server_process: ActionServerProcess,
    client: ActionServerClient,
) -> None:
    artifact = action_server_process.datadir / "artifacts" / "run-1" / "payload.bin"
    artifact.parent.mkdir(parents=True)
    artifact.write_bytes(b"raw artifact")
    action_server_process.start()

    assert '<div id="root"></div>' in client.get_str("/artifacts/run-1")
    assert client.get_str("/artifacts/run-1/payload.bin") == "raw artifact"


@pytest.mark.integration_test
def test_server_url_flag(action_server_process: ActionServerProcess, data_regression):
    from action_server_tests.fixtures import fix_openapi_json

    action_server_process.start(additional_args=["--server-url=https://foo.bar"])

    client = ActionServerClient(action_server_process)
    openapi_json = client.get_openapi_json()
    spec = json.loads(openapi_json)
    data_regression.check(fix_openapi_json(spec))


@pytest.mark.integration_test
def test_server_full_openapi_flag(
    action_server_process: ActionServerProcess, data_regression
):
    from action_server_tests.fixtures import fix_openapi_json

    action_server_process.start(additional_args=["--full-openapi-spec"])

    client = ActionServerClient(action_server_process)
    openapi_json = client.get_openapi_json()
    spec = json.loads(openapi_json)
    data_regression.check(fix_openapi_json(spec))


@pytest.mark.integration_test
def test_auth_routes(action_server_process: ActionServerProcess, data_regression):
    from action_server_tests.fixtures import fix_openapi_json, get_in_resources

    pack = get_in_resources("no_conda", "greeter")
    action_server_process.start(
        cwd=pack,
        actions_sync=True,
        db_file="server.db",
        additional_args=["--api-key=Foo"],
    )

    client = ActionServerClient(action_server_process)
    openapi_json = client.get_openapi_json()
    spec = json.loads(openapi_json)
    data_regression.check(fix_openapi_json(spec))

    client.post_error("api/actions/greeter/greet/run", 403)

    found = client.post_get_str(
        "api/actions/greeter/greet/run",
        {"name": "Foo"},
        {"Authorization": "Bearer Foo"},
    )
    assert found == '"Hello Mr. Foo."', f"{found} != '\"Hello Mr. Foo.\"'"


@pytest.mark.integration_test
def test_configured_api_key_protects_assembled_surfaces(
    action_server_process: ActionServerProcess,
):
    import actions_http
    from action_server_tests.fixtures import get_in_resources

    from actions.server._artifact_storage import create_artifact_storage

    pack = get_in_resources("no_conda", "greeter")
    action_server_process.start(
        cwd=pack,
        actions_sync=True,
        db_file="server.db",
        additional_args=["--api-key=Foo"],
    )

    client = ActionServerClient(action_server_process)
    authorized = {"Authorization": "Bearer Foo"}

    for path in (
        "/api/actionPackages",
        "/api/runs",
        "/api/analytics/summary",
        "/api/robots/catalog",
        "/api/work-items",
        "/api/schedules",
        "/api/schedule-groups",
        "/api/triggers",
    ):
        client.get_error(path, 403)
        response = client.get_get_response(path, None, headers=authorized)
        assert response.status_code == 200, (path, response.text)

    unauthenticated_work_item = client.post_error(
        "/api/work-items", 403, {"payload": {"probe": "unauthorized"}}
    )
    assert unauthenticated_work_item.status_code == 403
    work_items = client.get_json("/api/work-items", headers=authorized)
    assert work_items["total"] == 0

    schedule_payload = {
        "name": "unauthorized-schedule",
        "schedule_type": "interval",
        "interval_seconds": 60,
    }
    client.post_error("/api/schedules", 403, schedule_payload)
    schedules = client.get_json("/api/schedules", headers=authorized)
    assert all(
        item["name"] != schedule_payload["name"] for item in schedules["schedules"]
    )

    from actions.server._encryption import make_unencrypted_data_envelope

    secret_payload = {
        "data": make_unencrypted_data_envelope(
            {"secrets": {"probe": "authorized"}, "scope": "global"}
        )
    }
    secret_url = client.build_full_url("/api/secrets")
    secret_response = actions_http.post(
        secret_url,
        json=secret_payload,
        **client.requests_kwargs(),
    )
    assert secret_response.status_code == 403
    secret_response = actions_http.post(
        secret_url,
        json=secret_payload,
        headers=authorized,
        **client.requests_kwargs(),
    )
    assert secret_response.status_code == 200

    artifact_storage = create_artifact_storage(
        "local", action_server_process.datadir / "artifacts"
    )
    artifact_storage.create_run_artifacts_dir("runs/run-a")
    artifact_storage.write_text("runs/run-a", "payload.txt", "authorized artifact")
    artifact_storage.bind_run(
        "run-a",
        "runs/run-a",
        {"id": "run-a", "relative_artifacts_dir": "runs/run-a"},
    )
    client.get_error("/artifacts/run-a/payload.txt", 403)
    artifact_response = client.get_get_response(
        "/artifacts/run-a/payload.txt", None, headers=authorized
    )
    assert artifact_response.status_code == 200
    assert artifact_response.text == "authorized artifact"
    bindings_response = actions_http.get(
        client.build_full_url("/artifacts/.action-server-run-bindings.json"),
        headers=authorized,
        **client.requests_kwargs(),
    )
    assert bindings_response.status_code == 404

    client.get_error("/config", 200)
    client.get_error("/", 200)


@pytest.mark.integration_test
def test_configured_api_key_boundary_covers_exceptions_and_uploads(
    action_server_process: ActionServerProcess,
):
    import requests
    from action_server_tests.fixtures import get_in_resources

    pack = get_in_resources("no_conda", "greeter")
    temp_dir = action_server_process.datadir / "request-temp"
    temp_dir.mkdir(parents=True)
    action_server_process.start(
        cwd=pack,
        actions_sync=True,
        db_file="server.db",
        additional_args=["--api-key=Foo"],
        env={"TMPDIR": str(temp_dir)},
    )

    client = ActionServerClient(action_server_process)
    base_url = client.base_url
    authorized = {"Authorization": "Bearer Foo"}
    invalid = {"Authorization": "Bearer wrong"}

    protected_oauth_paths = (
        "/oauth2/logout?provider=google",
        "/oauth2/status",
        "/oauth2/create-reference-id",
    )
    for path in ("/api/runs", "/api/robots/catalog", *protected_oauth_paths):
        for headers in ({}, invalid):
            response = requests.get(f"{base_url}{path}", headers=headers, timeout=10)
            assert response.status_code == 403, f"{path}: {response.text}"

    for path in protected_oauth_paths:
        response = requests.get(f"{base_url}{path}", headers=authorized, timeout=10)
        assert response.status_code == 200, f"{path}: {response.text}"

    robot_response = requests.post(
        f"{base_url}/api/robots/import",
        files={"file": ("probe.zip", b"not a zip")},
        timeout=10,
    )
    assert robot_response.status_code == 403
    work_item_response = requests.post(
        f"{base_url}/api/work-items/missing/files",
        files={"file": ("probe.txt", b"probe")},
        timeout=10,
    )
    assert work_item_response.status_code == 403
    assert not (action_server_process.datadir / "workitems.db").exists()
    assert not (action_server_process.datadir / "work_item_files").exists()
    assert list(temp_dir.iterdir()) == []

    authorized_robot_response = requests.post(
        f"{base_url}/api/robots/import",
        files={"file": ("probe.zip", b"not a zip")},
        headers=authorized,
        timeout=10,
    )
    assert authorized_robot_response.status_code == 200

    work_item_create_response = requests.post(
        f"{base_url}/api/work-items",
        json={"payload": {"probe": "authorized"}},
        headers=authorized,
        timeout=10,
    )
    assert work_item_create_response.status_code == 200
    item_id = work_item_create_response.json()["id"]
    authorized_upload_response = requests.post(
        f"{base_url}/api/work-items/{item_id}/files",
        files={"file": ("probe.txt", b"probe")},
        headers=authorized,
        timeout=10,
    )
    assert authorized_upload_response.status_code == 200

    # OAuth login and callback are browser-facing local flow exceptions. They
    # must execute their own validation instead of being rejected by API auth.
    login_response = requests.get(
        f"{base_url}/oauth2/login",
        params={"provider": "missing", "scopes": "openid"},
        allow_redirects=False,
        timeout=10,
    )
    assert login_response.status_code != 403
    callback_response = requests.get(
        f"{base_url}/actions/oauth2?state=missing",
        timeout=10,
    )
    assert callback_response.status_code != 403

    trigger_response = requests.post(
        f"{base_url}/api/triggers",
        json={
            "name": "public-webhook",
            "execution_mode": "work_item",
            "webhook_secret": "",
        },
        headers=authorized,
        timeout=10,
    )
    assert trigger_response.status_code == 200, trigger_response.text
    trigger_id = trigger_response.json()["id"]

    webhook_response = requests.post(
        f"{base_url}/api/triggers/webhook/{trigger_id}",
        json={"probe": "public"},
        timeout=10,
    )
    assert webhook_response.status_code == 200, webhook_response.text

    admin_response = requests.get(f"{base_url}/api/triggers", timeout=10)
    assert admin_response.status_code == 403


def test_configured_api_key_rejects_before_body_receive():
    from actions.server._server import _ConfiguredAPIKeyMiddleware

    receive_called = False
    handler_called = False

    async def app(scope, receive, send):
        nonlocal handler_called
        handler_called = True

    wrapped = _ConfiguredAPIKeyMiddleware(app, api_key="secret")
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/robots/import",
        "headers": [
            (b"content-type", b"multipart/form-data; boundary=probe"),
        ],
    }

    async def receive():
        nonlocal receive_called
        receive_called = True
        return {"type": "http.request", "body": b"probe", "more_body": False}

    messages = []

    async def send(message):
        messages.append(message)

    asyncio.run(wrapped(scope, receive, send))

    assert messages[0]["status"] == 403
    assert not receive_called
    assert not handler_called

    scope["headers"] = [
        (b"authorization", b"Bearer secret"),
        (b"authorization", b"Bearer wrong"),
    ]
    asyncio.run(wrapped(scope, receive, send))

    assert messages[-2]["status"] == 403
    assert not receive_called
    assert not handler_called


@pytest.mark.integration_test
def test_server_process_pool(
    action_server_process: ActionServerProcess, data_regression
):
    from action_server_tests.fixtures import get_in_resources

    no_conda_dir = get_in_resources("no_conda")

    action_server_process.start(
        cwd=no_conda_dir,
        actions_sync=True,
        db_file="server.db",
        add_shutdown_api=True,
        min_processes=1,
        max_processes=2,
        reuse_processes=True,
    )


@pytest.mark.integration_test
def test_subprocesses_killed(
    action_server_process: ActionServerProcess, client: ActionServerClient
):
    from concurrent.futures import TimeoutError

    import requests
    from action_server_tests.fixtures import get_in_resources

    from actions.server._robo_utils.run_in_thread import run_in_thread

    no_conda_dir = get_in_resources("no_conda")
    action_server_process.start(
        cwd=no_conda_dir, actions_sync=True, db_file="server.db", add_shutdown_api=True
    )

    def request_in_thread():
        return requests.post(
            client.build_full_url("api/actions/no-conda/neverending-action/run"),
            json={},
        )

    fut = run_in_thread(request_in_thread)
    with pytest.raises(TimeoutError):
        fut.result(0.5)

    import psutil

    p = psutil.Process(action_server_process.process.pid)
    children_processes = list(p.children(recursive=True))

    # The first shutdown will not really shutdown while there are connections
    # open, so, a timeout is given to forcefully do the shutdown.
    requests.post(client.build_full_url("api/shutdown/"), params={"timeout": 5})
    request_result = fut.result(10)
    assert request_result.status_code == 500

    times = 10
    for i in range(times):

        def is_process_alive(pid):
            # Note: the process may be a zombie process in Linux
            # (althought it's killed it remains in that state
            # because we're monitoring it).
            try:
                proc = psutil.Process(pid)
                if proc.status() == psutil.STATUS_ZOMBIE:
                    return False
            except psutil.NoSuchProcess:
                return False
            return True

        for process in children_processes:
            if is_process_alive(process.pid):
                if i == times - 1:
                    raise AssertionError(
                        f"Process: {process} - {process.cmdline()} is still running."
                    )
                else:
                    time.sleep(0.2)
                    break
        else:
            break  # Ok, everything worked

    # Ok, check the logs for some output we expect to be there at startup/shutdown.
    datadir = action_server_process.datadir
    server_log_file = datadir / "server_log.txt"
    assert (
        server_log_file.exists()
    ), f"File not found: {server_log_file}. Files found: {list(datadir.iterdir())}"
    text = server_log_file.read_text(encoding="utf-8")
    assert text.count("Not exposing action server...") == 1
    assert text.count("Stopping action server...") == 1


@pytest.mark.integration_test
def test_import_task_options(
    action_server_process: ActionServerProcess,
    data_regression,
    str_regression,
    tmpdir,
    action_server_datadir: Path,
    client: ActionServerClient,
) -> None:
    from action_server_tests.fixtures import actions_server_run

    from actions.server._database import Database
    from actions.server._models import Action, load_db

    action_server_datadir.mkdir(parents=True, exist_ok=True)
    db_path = action_server_datadir / "server.db"
    assert not db_path.exists()

    calculator = Path(tmpdir) / "v1" / "calculator" / "action_calculator.py"
    calculator.parent.mkdir(parents=True, exist_ok=True)
    calculator.write_text(
        """
from actions import action

@action
def calculator_sum(v1: float, v2: float) -> float:
    return v1 + v2
"""
    )

    actions_server_run(
        [
            "import",
            f"--dir={calculator.parent}",
            "--db-file=server.db",
            "-v",
            "--skip-lint",
            "--datadir",
            action_server_datadir,
        ],
        returncode=0,
    )

    db: Database
    with load_db(db_path) as db:
        with db.connect():
            actions = db.all(Action)
            assert len(actions) == 1
            assert actions[0].is_consequential is None

    calculator.write_text(
        """
from actions import action

@action(is_consequential=True)
def calculator_sum(v1: str, v2: str) -> str:
    return v1 + v2
"""
    )

    actions_server_run(
        [
            "import",
            f"--dir={calculator.parent}",
            "--db-file=server.db",
            "-v",
            "--skip-lint",
            "--datadir",
            action_server_datadir,
        ],
        returncode=0,
    )

    with load_db(db_path) as db:
        with db.connect():
            actions = db.all(Action)
            assert len(actions) == 1
            assert actions[0].is_consequential is True

    calculator.write_text(
        """
from actions import action

@action(is_consequential=False)
def calculator_sum(v1: str, v2: str) -> str:
    return v1 + v2
"""
    )

    actions_server_run(
        [
            "import",
            f"--dir={calculator.parent}",
            "--db-file=server.db",
            "-v",
            "--skip-lint",
            "--datadir",
            action_server_datadir,
        ],
        returncode=0,
    )

    with load_db(db_path) as db:
        with db.connect():
            actions = db.all(Action)
            assert len(actions) == 1
            assert actions[0].is_consequential is False


@pytest.mark.integration_test
def test_port_in_use(action_server_process: ActionServerProcess, tmpdir):
    from actions.server._selftest import ActionServerExitedError

    action_server_datadir = tmpdir / ".actions_runtime_2"
    process2 = ActionServerProcess(Path(action_server_datadir))
    action_server_process.start()
    try:
        process2.start(port=action_server_process.port, verbose="")
    except ActionServerExitedError:
        pass
    else:
        raise AssertionError(
            "Did not expect that the action server would have started."
        )

    # Make sure we log uvicorn errors on no-verbose mode.
    stderr = process2.get_stderr()
    assert (
        "only one usage of each socket address" in stderr
        or "address already in use" in stderr
    )


@pytest.mark.integration_test
def test_action_package_rename(action_server_process: ActionServerProcess, tmpdir):
    import httpx

    from actions.server._models import load_db
    from actions.server._selftest import ActionServerExitedError

    calculator_dir = Path(tmpdir) / "calculator"
    calculator_file = calculator_dir / "action_calculator.py"
    calculator_dir.mkdir(parents=True, exist_ok=True)
    calculator_file.write_text(
        """from actions import action

@action
def calculator_sum(v1: float, v2: float) -> float:
    return v1 + v2
""",
        encoding="utf-8",
    )

    datadir = action_server_process.datadir

    def persisted_state():
        with load_db(datadir / "server.db") as db:
            with db.connect():
                with db.cursor() as cursor:
                    rows = []
                    for query in (
                        "SELECT * FROM action_package ORDER BY id",
                        "SELECT * FROM action ORDER BY id",
                        "SELECT * FROM mcp_catalog_name ORDER BY id",
                    ):
                        db.execute_query(cursor, query)
                        columns = tuple(column[0] for column in cursor.description)
                        rows.append(
                            tuple(
                                dict(zip(columns, row, strict=True))
                                for row in cursor.fetchall()
                            )
                        )
                return tuple(rows)

    def call_mcp(process, method: str, params: dict):
        headers = {
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2026-07-28",
            "Mcp-Method": method,
        }
        if "name" in params:
            headers["Mcp-Name"] = params["name"]
        with httpx.Client(
            base_url=f"http://{process.host}:{process.port}",
            timeout=10,
            trust_env=False,
        ) as mcp_client:
            response = mcp_client.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": method,
                    "params": {
                        **params,
                        "_meta": {
                            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                            "io.modelcontextprotocol/clientCapabilities": {},
                        },
                    },
                },
            )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert "error" not in payload, payload
        return payload["result"]

    def assert_serves_calculation(
        process: ActionServerProcess,
        expected_path: str,
        tool_name: str,
    ) -> None:
        current_client = ActionServerClient(process)
        openapi = json.loads(current_client.get_openapi_json())
        assert list(openapi["paths"].keys()) == [expected_path]
        response = current_client.post_get_response(
            expected_path.lstrip("/"),
            {"v1": 2.0, "v2": 3.0},
        )
        assert response.status_code == 200, response.text
        assert response.json() == 5.0

        tools = call_mcp(process, "tools/list", {})["tools"]
        assert {tool["name"] for tool in tools} == {
            tool_name,
            "catalog_search",
            "catalog_describe",
            "catalog_call",
        }
        result = call_mcp(
            process,
            "tools/call",
            {"name": tool_name, "arguments": {"v1": 2.0, "v2": 3.0}},
        )
        assert result["structuredContent"] == {"result": 5.0}

    action_server_process.start(
        actions_sync=True, cwd=calculator_dir, db_file="server.db"
    )
    original_path = "/api/actions/calculator/calculator-sum/run"
    try:
        assert_serves_calculation(
            action_server_process,
            original_path,
            "calculator_sum",
        )
        original_state = persisted_state()
    finally:
        action_server_process.stop()

    calculator_new_dir = Path(tmpdir) / "calculator_new"
    os.rename(calculator_dir, calculator_new_dir)

    rejected_process = ActionServerProcess(datadir)
    with pytest.raises(ActionServerExitedError) as error:
        rejected_process.start(
            actions_sync=True, cwd=calculator_new_dir, db_file="server.db"
        )
    diagnostic = str(error.value) + rejected_process.get_stderr()
    rejected_process.stop()
    assert (
        "MCP tool key 'calculator_sum' is reserved for ('calculator', 'calculator_sum')"
        in diagnostic
    )
    assert persisted_state() == original_state

    # The rejected rename leaves the original package pool and public action
    # usable after a sync-free restart from its last-good source directory.
    os.rename(calculator_new_dir, calculator_dir)
    retained_process = ActionServerProcess(datadir)
    retained_process.start(cwd=calculator_dir, db_file="server.db")
    try:
        assert_serves_calculation(
            retained_process,
            original_path,
            "calculator_sum",
        )
        assert persisted_state() == original_state
    finally:
        retained_process.stop()

    # A package rename is still supported when the new package also adopts a
    # fresh public action/MCP key instead of capturing the old owner's key.
    os.rename(calculator_dir, calculator_new_dir)
    calculator_file = calculator_new_dir / "action_calculator.py"
    calculator_file.write_text(
        """from actions import action

@action
def calculator_sum_renamed(v1: float, v2: float) -> float:
    return v1 + v2
""",
        encoding="utf-8",
    )

    renamed_path = "/api/actions/calculator-new/calculator-sum-renamed/run"
    renamed_process = ActionServerProcess(datadir)
    renamed_process.start(
        actions_sync=True, cwd=calculator_new_dir, db_file="server.db"
    )
    try:
        assert_serves_calculation(
            renamed_process,
            renamed_path,
            "calculator_sum_renamed",
        )
        renamed_state = persisted_state()
        packages, actions, bindings = renamed_state
        assert any(package["name"] == "calculator" for package in packages)
        assert any(package["name"] == "calculator_new" for package in packages)
        assert any(
            action["name"] == "calculator_sum_renamed" and action["enabled"]
            for action in actions
        )
        assert (
            "tool",
            "calculator_sum",
            "calculator",
            "calculator_sum",
        ) in {
            (
                binding["namespace"],
                binding["name"],
                binding["package_name"],
                binding["action_name"],
            )
            for binding in bindings
        }
        assert (
            "tool",
            "calculator_sum_renamed",
            "calculator_new",
            "calculator_sum_renamed",
        ) in {
            (
                binding["namespace"],
                binding["name"],
                binding["package_name"],
                binding["action_name"],
            )
            for binding in bindings
        }
    finally:
        renamed_process.stop()

    restarted_process = ActionServerProcess(datadir)
    restarted_process.start(
        actions_sync=True, cwd=calculator_new_dir, db_file="server.db"
    )
    try:
        assert_serves_calculation(
            restarted_process,
            renamed_path,
            "calculator_sum_renamed",
        )
        assert persisted_state() == renamed_state
    finally:
        restarted_process.stop()


@pytest.mark.integration_test
def test_action_package_cwd(
    action_server_process: ActionServerProcess, client: ActionServerClient, tmpdir
):
    def create_action(package_dir: Path):
        from actions.server._selftest import actions_server_run

        package_dir.mkdir(parents=True, exist_ok=True)
        (package_dir / "action.py").write_text(
            """
from actions import action
from pathlib import Path
import os

curdir = Path(__file__).absolute().parent

@action
def do_it() -> str:
    '''
    Returns 'Ok'
    '''
    assert Path('.').absolute() == curdir
    os.chdir(curdir.parent)
    assert Path('.').absolute() == curdir.parent
    print('pid', os.getpid())
    return 'Ok'
"""
        )

        actions_server_run(
            [
                "import",
                f"--dir={package_dir}",
                "--db-file=server.db",
                "-v",
                "--datadir",
                action_server_datadir,
            ],
            returncode=0,
        )

    action_server_datadir = action_server_process.datadir
    package_dir1 = Path(tmpdir) / "package1"
    create_action(package_dir1)

    package_dir2 = Path(tmpdir) / "package2"
    create_action(package_dir2)

    action_server_process.start(
        actions_sync=False,
        cwd=action_server_datadir,
        db_file="server.db",
        reuse_processes=True,
        min_processes=2,
        max_processes=2,
    )

    for _ in range(2):
        found1 = client.post_get_str("api/actions/package1/do-it/run", {})
        found2 = client.post_get_str("api/actions/package2/do-it/run", {})
        assert found1 == '"Ok"'
        assert found2 == '"Ok"'


@pytest.mark.integration_test
def test_kill_lock_holder(
    action_server_process: ActionServerProcess, tmpdir, action_server_datadir
):
    from actions.server._common.wait_for import wait_for_condition

    action_server_process.start(
        actions_sync=True,
        cwd=tmpdir,
        db_file="server.db",
    )

    wait_for_condition(lambda: action_server_process.process.is_alive())

    proc2 = ActionServerProcess(action_server_datadir)
    proc2.start(additional_args=["--kill-lock-holder"])
    try:
        wait_for_condition(lambda: proc2.process.is_alive())
        wait_for_condition(lambda: not action_server_process.process.is_alive())

        proc3 = ActionServerProcess(action_server_datadir)
        try:
            with pytest.raises(TimeoutError):
                proc3.start(timeout=5)
        finally:
            proc3.stop()  # Shouldn't really have started, but call to be safe.
    finally:
        proc2.stop()
