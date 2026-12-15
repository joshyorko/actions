import datetime
import itertools
import threading
import typing
from concurrent import futures
from functools import partial
from pathlib import Path
from typing import Optional

import pytest
from pydantic.dataclasses import dataclass

from actions.server._database import Database, DBRules, datetime_to_str

_db_rules = DBRules()


@dataclass
class SomeActionPackage:
    id: int
    name: str
    condayaml: str


@dataclass
class SomeAction:
    id: int

    some_action_package_id: int
    _db_rules.indexes.add("SomeAction.some_action_package_id")
    _db_rules.foreign_keys.add("SomeAction.some_action_package_id")

    name: str
    docs: str
    file: str
    lineno: int
    input_schema: str
    output_schema: str


@dataclass
class SomeRun:
    id: int
    status: int

    some_action_id: int
    _db_rules.indexes.add("SomeRun.some_action_id")
    _db_rules.foreign_keys.add("SomeRun.some_action_id")

    start_time: str  # datetime iso format
    end_time: Optional[str]

    numbered_id: int
    _db_rules.unique_indexes.add("SomeRun.numbered_id")


def test_foreign_keys_validation(tmpdir) -> None:
    from actions.server._database import DBError

    db = Database(tmpdir / "test_foreign_keys_validation.db")
    with db.connect():
        db.initialize([SomeActionPackage, SomeAction])
        with db.transaction():
            db.create_tables(_db_rules)

        with db.transaction():
            with pytest.raises(DBError):
                db.insert(
                    SomeAction(1, 1, "action", "docs", "file", 22, "{}", "{}"),
                )

        with db.transaction():
            db.insert(SomeActionPackage(1, "action", ""))
            db.insert(
                SomeAction(1, 1, "action", "docs", "file", 22, "{}", "{}"),
            )


def test_database_schema_evolution(str_regression) -> None:
    from actions.server._models import get_all_model_classes, get_model_db_rules

    db = Database(":memory:")
    all_model_classes = get_all_model_classes()
    model_db_rules = get_model_db_rules()
    db.register_classes(all_model_classes)
    s = []
    for cls in all_model_classes:
        s.append(f"'''\n{db.create_table_sql(cls, model_db_rules).strip()}\n''',")
        s.extend(
            f"'''\n{x.strip()}\n''',"
            for x in db.create_unique_indexes_sql(cls, model_db_rules)
        )
        s.extend(
            f"'''\n{x.strip()}\n''',"
            for x in db.create_non_unique_indexes_sql(cls, model_db_rules)
        )

    new_lines = "\n\n\n"
    str_regression.check(
        f"IMPORTANT: If this file changes a new migration must be put in place!\n\n"
        f"[\n{new_lines.join(s)}\n]"
    )


def test_counters(tmpdir) -> None:
    from actions.server._database import DBError

    @dataclass
    class Counter:
        id: str
        value: int

    def _update_counter(db):
        with db.cursor() as cursor:
            db.execute_update_returning(
                cursor,
                "UPDATE counter SET value=value+1 WHERE id=? RETURNING value",
                ["foobar"],
            )
            return cursor.fetchall()[0][0]

    f = Path(str(tmpdir)) / "test_counters.db"

    def in_thread(
        ev: threading.Event,
        future1: futures.Future[int],
        future2: futures.Future[typing.Any],
    ):
        try:
            db = Database(f)
            with db.connect():
                with db.transaction():
                    future1.set_result(_update_counter(db))
                    ev.wait()
        except Exception as e:
            future2.set_exception(e)
        else:
            future2.set_result("worked")

    db = Database(f)
    with db.connect():
        db.initialize([Counter])

        with db.transaction():
            db.create_tables()
            db.insert(Counter("foobar", 1))

        with pytest.raises(RuntimeError):
            with db.transaction():
                assert _update_counter(db) == 2
                assert _update_counter(db) == 3
                raise RuntimeError("break")

        with pytest.raises(DBError):
            with db.transaction():
                # Rolled back, would start over...

                try:
                    ev = threading.Event()
                    future1: futures.Future[int] = futures.Future()
                    future2: futures.Future[typing.Any] = futures.Future()

                    # This will start a thread which will create a new connection
                    # which will create the transaction, update the counter and
                    # wait for the event to be released.
                    threading.Thread(
                        target=in_thread, args=(ev, future1, future2)
                    ).start()
                    assert future1.result() == 2

                    # This will not work because it can only work when
                    # the other transaction finishes (which won't because
                    # the transaction won't be closed until we release the
                    # event, so, we'll get a DBError here).
                    _update_counter(db)
                finally:
                    ev.set()

        assert future2.result() == "worked"
        assert db.first(Counter).value == 2


def test_migrate(database_v0: Path, tmpdir) -> None:
    from actions.server._models import Action, create_db
    from actions.server.migrations import (
        CURRENT_VERSION,
        MIGRATION_ID_TO_NAME,
        Migration,
        MigrationStatus,
        db_migration_status,
        migrate_db,
    )

    base_path = tmpdir / "check.db"
    with create_db(base_path) as base_db:
        with base_db.connect():
            base_table_and_columns = base_db.list_table_and_columns()
            base_indexes = base_db.list_indexes()

    db_path = database_v0
    assert db_migration_status(db_path) == MigrationStatus.NEEDS_MIGRATION
    assert migrate_db(db_path, CURRENT_VERSION)

    assert db_migration_status(db_path) == MigrationStatus.UP_TO_DATE
    db = Database(db_path)
    with db.connect():
        assert sorted(db.list_table_names()) == sorted(
            [
                "action",
                "action_package",
                "counter",
                "migration",
                "mcp_catalog_name",
                "mcp_resource_routing",
                "o_auth2_user_data",
                "run",
                "workspace",
                "run_admission",
                "run_access_grant",
                "run_pin",
                "run_attempt",
                "run_output",
                "invoice_review",
                "fenced_work_item",
                "foundry_package_revision",
                "foundry_deployment_revision",
                "foundry_deployment_head",
                "foundry_request",
                "foundry_audit",
                "foundry_access_grant",
                # Migration 19 adds immutable provider/source metadata.
                "foundry_source_revision",
                "foundry_provider_revision",
                "foundry_provider_availability",
                # Migrations 20/21 add associations, not another Run authority.
                "run_execution_intent",
                "run_task_receipt",
                # Migration 22 adds immutable Knowledge definition metadata.
                "knowledge_collection_revision",
                # Migration 23 adds identity-only child Run lineage.
                "run_child_lineage",
                "schedule",
                "schedule_execution",
                "schedule_group",
                "temp_user_session_data",
                "trigger",
                "trigger_invocation",
                "user_session",
            ]
        )
        assert db.all(Migration) == [
            Migration(*x) for x in MIGRATION_ID_TO_NAME.items()
        ]

        assert base_table_and_columns == db.list_table_and_columns()
        assert base_indexes == db.list_indexes()

        # V2 added an 'enabled' column in actions (default=True)
        actions = db.all(Action)
        assert len(actions) > 0
        for action in actions:
            assert action.enabled


def test_migration23_adds_child_lineage_after_schema22(database_v0: Path) -> None:
    from actions.server._database import Database
    from actions.server.migrations import Migration, migrate_db
    from actions.server.run_outputs.models import RunChildLineage

    db_path = database_v0
    assert migrate_db(db_path, to_version=22)
    db = Database(db_path)
    with db.connect():
        assert max(row.id for row in db.all(Migration)) == 22
        assert "run_child_lineage" not in db.list_table_names()

    assert migrate_db(db_path, to_version=23)
    with db.connect():
        assert max(row.id for row in db.all(Migration)) == 23
        assert "run_child_lineage" in db.list_table_names()
        assert db.all(RunChildLineage) == []


def test_migrate_v10_schema_without_legacy_columns_or_indexes(tmpdir) -> None:
    from actions.server._models import create_db
    from actions.server.migrations import Migration
    from actions.server.migrations.migration_align_schema_indexes import migrate

    db_path = tmpdir / "v10.db"
    with create_db(db_path) as db:
        with db.connect():
            with db.transaction():
                db.execute("DROP INDEX run_run_type_non_unique_index;")
                db.execute("DROP INDEX trigger_trigger_type_non_unique_index;")
                db.execute(
                    "UPDATE migration SET id = ?, name = ? WHERE id = ?;",
                    [10, "add_schedules", 11],
                )
                migrate(db)

            assert "stdout" not in db.list_table_and_columns()["run"]
            assert "stderr" not in db.list_table_and_columns()["run"]
            assert db.first(Migration, "SELECT * FROM migration WHERE id = 11")


def test_database_create_table(str_regression) -> None:
    db = Database(":memory:")
    # path = tmpdir / "test.db"
    # print(path)
    # db = Database(path)

    db.register_classes([SomeActionPackage, SomeAction, SomeRun])

    sql = db.create_table_sql(SomeAction, _db_rules)
    str_regression.check(sql, basename="some_action")

    sql = db.create_table_sql(SomeRun, _db_rules)
    str_regression.check(sql, basename="some_run")

    with db.connect():
        # Note: in-memory, as soon as we close the connection, it's gone.
        db.initialize([SomeActionPackage, SomeAction, SomeRun])
        db.create_tables(_db_rules)

        assert set(db.list_table_names()) == set(
            ["some_action_package", "some_action", "some_run"]
        )


def test_database_insert():
    db = Database(":memory:")
    with db.connect():
        # Note: in-memory, as soon as we close the connection, it's gone.
        db.initialize([SomeActionPackage, SomeAction, SomeRun])
        db.create_tables(_db_rules)

        insert = [
            SomeActionPackage(1, "my_name", "conda contents"),
            SomeActionPackage(2, "my_name2", "conda contents2"),
        ]
        with db.transaction():
            for i in insert:
                db.insert(i)

        found = "\n".join(str(x) for x in db.all(SomeActionPackage))
        assert found == "\n".join(str(x) for x in insert)

        assert str(db.first(SomeActionPackage)) == str(insert[0])
        assert str(
            db.first(
                SomeActionPackage,
                "SELECT * FROM some_action_package WHERE name=?",
                [insert[0].name],
            )
        ) == str(insert[0])


def test_database_update():
    db = Database(":memory:")
    with db.connect():
        # Note: in-memory, as soon as we close the connection, it's gone.
        db.initialize([SomeActionPackage])
        db.create_tables(_db_rules)

        instance = SomeActionPackage(1, "my_name", "conda contents")
        with db.transaction():
            db.insert(instance)

        assert str(db.first(SomeActionPackage)) == str(instance)

        instance.name = "new_name"
        with db.transaction():
            db.update(instance, "name")
        assert db.first(SomeActionPackage).name == "new_name"


def test_database_insert_or_update():
    db = Database(":memory:")
    with db.connect():
        # Note: in-memory, as soon as we close the connection, it's gone.
        db.initialize([SomeActionPackage])
        db.create_tables(_db_rules)

        instance = SomeActionPackage(1, "my_name", "conda contents")
        with db.transaction():
            db.insert_or_update(instance)

        assert str(db.first(SomeActionPackage)) == str(instance)

        with db.transaction():
            db.insert_or_update(instance, keys=["name"])
        assert str(db.first(SomeActionPackage)) == str(instance)

        instance_22 = SomeActionPackage(22, "my_name", "conda contents")
        with db.transaction():
            db.insert_or_update(instance_22, keys=["name"])
        assert str(db.first(SomeActionPackage)) == str(instance_22)

        instance_22_new_name = SomeActionPackage(22, "new_name", "conda contents")
        with db.transaction():
            db.insert_or_update(instance_22_new_name, keys=["id"])
        assert str(db.first(SomeActionPackage)) == str(instance_22_new_name)


def test_database_datetime(str_regression):
    db = Database(":memory:")
    with db.connect():
        # Note: in-memory, as soon as we close the connection, it's gone.
        db.initialize([SomeActionPackage, SomeAction, SomeRun])
        db.create_tables(_db_rules)

        date = datetime.datetime(
            2023, 11, 22, 13, 50, 37, 457881, tzinfo=datetime.timezone.utc
        )

        insert = [
            SomeActionPackage(1, "my_name", "conda contents"),
            SomeAction(1, 1, "action", "docs", "file", 22, "{}", "{}"),
            SomeRun(1, 1, 1, datetime_to_str(date), None, 2),
        ]
        with db.transaction():
            for i in insert:
                db.insert(i)

        import json

        str_regression.check(json.dumps(db.list_whole_db(), indent=4))


def test_database_transactions():
    db = Database(":memory:")
    with db.connect():
        db.initialize([SomeActionPackage, SomeAction, SomeRun])
        db.create_tables(_db_rules)

        assert len(db.all(SomeActionPackage)) == 0

        with pytest.raises(Exception):
            with db.transaction():
                db.insert(SomeActionPackage(1, "foo", "foo"))
                raise Exception("err here, should not commit")

        assert len(db.all(SomeActionPackage)) == 0
        with db.transaction():
            db.insert(SomeActionPackage(1, "foo", "foo"))
        assert len(db.all(SomeActionPackage)) == 1


@dataclass
class SomeObject:
    id: int


def test_database_limit_offset():
    db = Database(":memory:")
    with db.connect():
        db.initialize([SomeObject])
        db.create_tables(_db_rules)

        with db.transaction():
            for i in range(5):
                db.insert(SomeObject(id=i))

        assert len(db.all(SomeObject)) == 5
        assert [x.id for x in db.all(SomeObject, limit=3)] == list(range(3))
        assert [x.id for x in db.all(SomeObject, limit=3, offset=2)] == list(
            range(2, 5)
        )


def test_database_transactions_nested():
    db = Database(":memory:")
    with db.connect():
        db.initialize([SomeActionPackage, SomeAction, SomeRun])
        db.create_tables(_db_rules)

        assert len(db.all(SomeActionPackage)) == 0

        with db.transaction():
            try:
                with db.transaction():
                    db.insert(SomeActionPackage(1, "foo", "foo"))
                    raise Exception("err here, should not commit")
            except Exception:
                pass
            db.insert(SomeActionPackage(2, "bar", "bar"))

        assert str(db.all(SomeActionPackage)) == str(
            [SomeActionPackage(2, "bar", "bar")]
        )


def test_nested_transaction_savepoint_start_failure_preserves_error_and_counter():
    import sqlite3

    from actions.server._database import DBError

    db = Database(":memory:")
    savepoint_attempts = []
    nested_body_entered = False

    with db.connect():
        connection = db._tlocal.conn
        with db.transaction():
            db.execute("CREATE TABLE savepoint_failure_probe (value TEXT);")

        def deny_savepoint_start(action, first, second, _database, _source):
            if action == sqlite3.SQLITE_SAVEPOINT:
                savepoint_attempts.append((action, first, second))
                if first == "BEGIN":
                    return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        connection.set_authorizer(deny_savepoint_start)
        observed_error = None
        try:
            with db.transaction():
                with db.transaction():
                    nested_body_entered = True
        except Exception as error:
            observed_error = error
        finally:
            connection.set_authorizer(None)

        error_chain = []
        current_error = observed_error
        while current_error is not None and current_error not in error_chain:
            error_chain.append(current_error)
            current_error = current_error.__context__

        wrapped_sql_error = next(
            (error for error in error_chain if isinstance(error, DBError)), None
        )
        sqlite_error = (
            wrapped_sql_error.__context__ if wrapped_sql_error is not None else None
        )

        # The same connection must remain usable after the denied SAVEPOINT.
        recovery_nesting = []
        with db.transaction():
            recovery_nesting.append(db._tlocal.in_transaction)
            with db.transaction():
                recovery_nesting.append(db._tlocal.in_transaction)
                db.execute(
                    "INSERT INTO savepoint_failure_probe (value) VALUES ('recovered');"
                )
        recovered_values = connection.execute(
            "SELECT value FROM savepoint_failure_probe;"
        ).fetchall()

        assert savepoint_attempts == [
            (sqlite3.SQLITE_SAVEPOINT, "BEGIN", "savepoint_0")
        ]
        assert (
            type(observed_error),
            type(wrapped_sql_error),
            str(wrapped_sql_error),
            type(sqlite_error),
            str(sqlite_error),
            nested_body_entered,
            recovery_nesting,
            db._tlocal.in_transaction,
            connection.in_transaction,
            recovered_values,
        ) == (
            DBError,
            DBError,
            "Error running sql: 'savepoint savepoint_0;' with values: None",
            sqlite3.DatabaseError,
            "not authorized",
            False,
            [1, 2],
            0,
            False,
            [("recovered",)],
        )


def test_database_concurrency(datadir):
    db = Database(datadir / "my.db")
    with db.connect():
        db.initialize([SomeActionPackage, SomeAction, SomeRun])
        db.create_tables(_db_rules)

        assert len(db.all(SomeActionPackage)) == 0

    next_id = partial(next, itertools.count())

    ROUNDS = 8
    ENTRIES_IN_ROUND = 40

    def update_db():
        with db.connect():
            for _i in range(ENTRIES_IN_ROUND):
                with db.transaction():
                    db.insert(SomeActionPackage(next_id(), "foo", "foo"))
        return True

    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
        futures = [executor.submit(update_db) for _i in range(ROUNDS)]

        for future in concurrent.futures.as_completed(futures):
            assert future.result()

    # reset numbering and check updates
    next_id = partial(next, itertools.count())

    def update_record():
        with db.connect():
            for _i in range(ENTRIES_IN_ROUND):
                with db.transaction():
                    db.update_by_id(SomeActionPackage, next_id(), {"name": "bar"})
        return True

    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
        futures = [executor.submit(update_record) for _i in range(ROUNDS)]

        for future in concurrent.futures.as_completed(futures):
            assert future.result()

    with db.connect():
        for action_package in db.all(SomeActionPackage):
            assert action_package.name == "bar"


def test_database_temp_session_data_cleanup(tmpdir):
    from actions.server._models import TempUserSessionData
    from actions.server._user_session import _temp_session_data_cleanup, datetime_to_iso

    db = Database(":memory:")
    with db.connect():
        db.initialize([TempUserSessionData])
        db.create_tables(_db_rules)

        with db.transaction():
            curtime = datetime.datetime(
                year=2024, month=1, day=1, hour=1, minute=1, second=1, microsecond=1
            )

            before_time1 = curtime - datetime.timedelta(days=1)
            before_time2 = curtime - datetime.timedelta(microseconds=1)

            after_time1 = curtime + datetime.timedelta(days=1)
            after_time2 = curtime + datetime.timedelta(microseconds=1)
            times = [
                before_time1,
                before_time2,
                after_time1,
                after_time2,
            ]
            for time in times:
                db.insert(
                    TempUserSessionData(
                        user_session_id="foobar",
                        key="foobar",
                        data="foobar",
                        expires_at=datetime_to_iso(time),
                    )
                )

            _temp_session_data_cleanup(db, curtime)

            # get just the times and check them
            assert {x.expires_at for x in db.all(TempUserSessionData)} == {
                datetime_to_iso(after_time1),
                datetime_to_iso(after_time2),
            }
