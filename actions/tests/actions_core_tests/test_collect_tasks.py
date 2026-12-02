import json
import os

from devutils.fixtures import actions_run


def test_colect_tasks(datadir) -> None:
    from actions._collect_actions import collect_actions
    from actions._customization._plugin_manager import PluginManager

    tasks = tuple(collect_actions(PluginManager(), datadir, "main", glob="*action*.py"))
    assert len(tasks) == 1, f"Found: {tasks}"

    tasks = tuple(collect_actions(PluginManager(), datadir, "", glob="*action*.py"))
    assert len(tasks) == 4
    assert {t.name for t in tasks} == {"main", "sub", "main_errors", "task_with_args"}
    name_to_action = dict((t.name, f"{t.module_name}.{t.name}") for t in tasks)
    assert name_to_action == {
        "main": "actions.main",
        "sub": "sub.sub_action.sub",
        "main_errors": "actions.main_errors",
        "task_with_args": "actions.task_with_args",
    }, f"Found: {name_to_action}"

    tasks = tuple(
        collect_actions(PluginManager(), datadir, "not_there", glob="*action*.py")
    )
    assert len(tasks) == 0


def test_colect_tasks_from_package(datadir) -> None:
    from actions._collect_actions import collect_actions
    from actions._customization._plugin_manager import PluginManager

    tasks = tuple(
        collect_actions(PluginManager(), datadir / "in_init", glob="*action*.py")
    )
    assert len(tasks) == 1, f"Found: {tasks}"


def test_collect_tasks_integrated_error(tmpdir) -> None:
    result = actions_run(
        ["run", "dir_not_there", "-a=main"], returncode=1, cwd=str(tmpdir)
    )

    decoded = result.stdout.decode("utf-8", "replace")
    if "dir_not_there does not exist" not in decoded:
        raise AssertionError(f"Unexpected stdout: {decoded}")


def test_collect_tasks_integrated(datadir) -> None:
    from actions._logging import verify_log_messages_from_log_html

    result = actions_run(
        ["run", str(datadir), "-a", "main", "--glob", "*action*.py"],
        returncode=0,
        cwd=datadir,
    )

    assert not result.stderr, f"Error with command line: {result.args}: {result.stderr.decode('utf-8', 'replace')}"
    assert "In some method" in result.stdout.decode("utf-8")

    # That's the default.
    log_html = datadir / "output" / "log.html"
    assert log_html.exists(), "log.html not generated."
    verify_log_messages_from_log_html(
        log_html,
        [
            dict(message_type="SE", name="some_method"),
            dict(message_type="ST"),
            dict(message_type="ET"),
            dict(message_type="SR"),
            dict(message_type="ER"),
        ],
    )


def test_list_tasks_api(datadir, tmpdir, data_regression) -> None:
    def check(result):
        output = result.stdout.decode("utf-8")
        loaded = json.loads(output)
        assert len(loaded) == 4
        for entry in loaded:
            entry["file"] = os.path.basename(entry["file"])
        data_regression.check(loaded)

    # List with the dir as a target
    result = actions_run(
        ["list", str(datadir), "--skip-lint", "--glob", "*action*.py"],
        returncode=0,
        cwd=str(tmpdir),
    )
    check(result)

    # List without the dir as a target (must have the same output).
    result = actions_run(
        ["list", "--skip-lint", "--glob", "*action*.py"], returncode=0, cwd=datadir
    )
    check(result)


def test_list_tasks_api_resolves_annotated_list_model_schema(tmp_path) -> None:
    action_file = tmp_path / "schema_actions.py"
    action_file.write_text(
        "from typing import Annotated\n"
        "from pydantic import BaseModel, Field\n"
        "from actions import action\n"
        "\n"
        "class EvidenceSource(BaseModel):\n"
        "    reference: str\n"
        "    content: str\n"
        "\n"
        "@action\n"
        "def create_bundle(\n"
        "    sources: Annotated[list[EvidenceSource], Field(min_length=1, max_length=100)]\n"
        ") -> str:\n"
        "    return str(len(sources))\n",
        encoding="utf-8",
    )

    result = actions_run(
        ["list", str(action_file), "--skip-lint"],
        returncode=0,
        cwd=str(tmp_path),
    )

    discovered = json.loads(result.stdout.decode("utf-8"))
    assert len(discovered) == 1
    assert discovered[0]["input_schema"] == {
        "properties": {
            "sources": {
                "items": {
                    "properties": {
                        "reference": {"title": "Reference", "type": "string"},
                        "content": {"title": "Content", "type": "string"},
                    },
                    "required": ["reference", "content"],
                    "title": "EvidenceSource",
                    "type": "object",
                },
                "maxItems": 100,
                "minItems": 1,
                "title": "Sources",
                "type": "array",
            }
        },
        "required": ["sources"],
        "type": "object",
    }


def test_provide_output_in_stdout(datadir, tmpdir) -> None:
    from actions._logging import verify_log_messages_from_decoded_str

    result = actions_run(
        [
            "run",
            "-a=main",
            str(datadir),
            "--output",
            str(tmpdir),
            "--glob",
            "*action*.py",
        ],
        returncode=0,
        additional_env={"RC_LOG_OUTPUT_STDOUT": "1"},
    )

    verify_log_messages_from_decoded_str(
        result.stdout.decode("utf-8"),
        [
            dict(message_type="SE", name="some_method"),
            dict(message_type="ST"),
            dict(message_type="ET"),
            dict(message_type="SR"),
            dict(message_type="ER"),
        ],
    )


def test_error_in_stdout(datadir, tmpdir) -> None:
    from actions._logging import verify_log_messages_from_decoded_str

    result = actions_run(
        [
            "run",
            "-a=main_errors",
            str(datadir),
            "--output",
            str(tmpdir),
            "--glob",
            "*action*.py",
        ],
        returncode=1,
        additional_env={"RC_LOG_OUTPUT_STDOUT": "1"},
    )

    msgs = verify_log_messages_from_decoded_str(
        result.stdout.decode("utf-8"),
        [
            dict(message_type="SE", name="main_errors"),
            dict(message_type="ST"),
            dict(message_type="ET"),
            dict(message_type="SR"),
            dict(message_type="ER"),
            dict(message_type="STB"),
        ],
    )
    count = 0
    for msg in msgs:
        if msg["message_type"] == "STB":
            count += 1

    assert count == 1, "Only one Start Traceback message expected."


def test_collect_duplicated_tasks(datadir, tmpdir) -> None:
    result = actions_run(
        ["run", str(datadir / "dupe" / "dupe.py")],
        returncode=1,
        additional_env={"RC_LOG_OUTPUT_STDOUT": "1"},
    )
    assert "an action with the name 'main' was already found" in str(
        result.stdout.decode("utf-8")
    )


def test_annotated_underscore_parameter_discovers_and_converts():
    from typing import Annotated

    import pytest
    from pydantic import Field

    from actions._action import Action
    from actions._commands import _validate_and_convert_kwargs
    from actions._customization._plugin_manager import PluginManager
    from actions._exceptions import InvalidArgumentsError

    def run(_value: Annotated[int, Field(gt=0)]) -> int:
        return _value

    pm = PluginManager()
    task = Action(pm, "data", __file__, run, {})
    assert task.input_schema["properties"]["_value"]["exclusiveMinimum"] == 0
    assert _validate_and_convert_kwargs(pm, task, {"_value": 1})[0] == {"_value": 1}
    for invalid in (0, "2"):
        with pytest.raises(InvalidArgumentsError):
            _validate_and_convert_kwargs(pm, task, {"_value": invalid})


def test_annotated_models_enforce_bounds_and_use_current_model_identity():
    from typing import Annotated

    import pytest
    from pydantic import Field, create_model

    from actions._action import Action
    from actions._commands import _validate_and_convert_kwargs
    from actions._customization._plugin_manager import PluginManager
    from actions._exceptions import InvalidArgumentsError

    pm = PluginManager()
    for field_name in ("first", "second"):
        row = create_model(
            "Row", __module__="billing", **{field_name: (str, Field(alias="input"))}
        )

        def run(
            sources: Annotated[list[row], Field(min_length=1, max_length=100)],
        ) -> str:
            return getattr(sources[0], field_name)

        task = Action(pm, "billing", __file__, run, {})
        items = task.input_schema["properties"]["sources"]["items"]
        assert list(items["properties"]) == [field_name]
        converted, _ = _validate_and_convert_kwargs(
            pm, task, {"sources": [{field_name: "ok"}]}
        )
        assert task.run(**converted) == "ok"
        for invalid in ([], [{field_name: "extra"}] * 101):
            with pytest.raises(InvalidArgumentsError):
                _validate_and_convert_kwargs(pm, task, {"sources": invalid})


def test_annotated_alias_accepts_the_discovered_parameter_name():
    from typing import Annotated

    from pydantic import Field

    from actions._action import Action
    from actions._commands import _validate_and_convert_kwargs
    from actions._customization._plugin_manager import PluginManager

    def run(records: Annotated[list[int], Field(alias="items")]) -> int:
        return records[0]

    pm = PluginManager()
    task = Action(pm, "fixture", __file__, run, {})
    (key,) = task.input_schema["properties"]
    assert key == "records"
    converted, _ = _validate_and_convert_kwargs(pm, task, {key: [1]})
    assert task.run(**converted) == 1


def test_direct_annotated_model_preserves_schema_and_validation():
    from typing import Annotated

    from pydantic import AfterValidator, BaseModel, Field, TypeAdapter

    from actions._action import Action
    from actions._commands import _validate_and_convert_kwargs
    from actions._customization._plugin_manager import PluginManager

    class Color(BaseModel):
        name: str

    annotation = Annotated[
        Color,
        Field(description="A color to normalize"),
        AfterValidator(lambda color: Color(name=color.name.upper())),
    ]
    adapter = TypeAdapter(annotation)

    def run(color: annotation) -> str:
        return color.name

    pm = PluginManager()
    task = Action(pm, "fixture", __file__, run, {})
    expected = adapter.json_schema()
    assert (
        task.input_schema["properties"]["color"]["description"]
        == expected["description"]
    )
    payload = {"name": "blue"}
    converted, _ = _validate_and_convert_kwargs(pm, task, {"color": payload})
    assert task.run(**converted) == adapter.validate_python(payload).name == "BLUE"
