"""Quiesced Runtime SQL and offline files with sealed outputs, launch intent and SDK state."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import replace
from uuid import uuid4

import pytest
from action_server_tests.test_foundry_package_registry import _registry
from action_server_tests.test_robot_package_admission import admitted_robot
from action_server_tests.test_robot_runtime_runner import (
    SyntheticAdapter,
    standalone_robot,
)

from actions.server._database import Database
from actions.server._datadir_restore import capture_offline_manifest, restore_offline
from actions.server._models import Run, RunStatus, get_all_model_classes
from actions.server._work_items_import import (
    load_work_items_module,
    load_work_items_types,
)
from actions.server.deployments.foundry_repository import FoundryRepository
from actions.server.deployments.foundry_service import FoundryDeploymentService
from actions.server.foundry.models import FoundryAccessGrant
from actions.server.foundry.robot_execution import RobotLaunchIntent
from actions.server.foundry.sql_authorization import SqlFoundryAuthorization
from actions.server.foundry.standalone_execution import StandaloneActionExecution
from actions.server.run_outputs.filesystem import FilesystemOutputProvider
from actions.server.run_outputs.models import RunOutput
from actions.server.run_outputs.service import (
    AccessDenied,
    FenceRejected,
    RunOutputService,
    _one,
)
from actions.server.run_outputs.types import Actor, OutputRef

pytestmark = pytest.mark.skipif(
    sys.platform != "linux", reason="Linux package and sealed-object provider"
)


@contextmanager
def objects(root):
    fd = os.open(root / "objects", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        with FilesystemOutputProvider(fd) as provider:
            yield provider
    finally:
        os.close(fd)


def queue(root):
    adapter, _ = load_work_items_types()
    return adapter(
        db_path=str(root / "workitems.db"), files_dir=str(root / "work_item_files")
    )


class LostAfterIntent(SyntheticAdapter):
    def execute(self, actor, fence, **kwargs):
        kwargs["lifecycle"].record_launch_intent(
            actor, fence, RobotLaunchIntent(kwargs["selection"], fence, str(uuid4()))
        )
        raise RuntimeError("lost after launch intent")


@pytest.fixture
def offline(tmp_path):
    with _detached_backup(tmp_path, tmp_path / "source" / "server.db") as case:
        yield case


@contextmanager
def _detached_backup(tmp_path, location, *, dump_sql=None):
    source = tmp_path / "source"
    source.mkdir()
    (source / "objects").mkdir()
    with objects(source) as provider, admitted_robot(location, provider) as admitted:
        case = standalone_robot(admitted, tmp_path)
        run = case.runner.execute(case.caller, case.ticket, case.service)
        assert run.status == RunStatus.PASSED
        row = case.db.first(
            RunOutput,
            "SELECT * FROM run_output WHERE run_id=? AND name=?",
            [run.id, "robot-stdout.log"],
        )
        ref = OutputRef(
            workspace_id=row.workspace_id, run_id=row.run_id, output_id=row.id
        )
        # A Run read grant alone must not imply access to the application.
        with pytest.raises(AccessDenied):
            with case.service.base.resolve(case.actor, ref.workspace_id, ref.handle):
                pytest.fail("read without application grant")
        with case.db.transaction():
            case.db.insert(
                FoundryAccessGrant(
                    str(uuid4()),
                    ref.workspace_id,
                    case.actor.principal_id,
                    "application",
                    str(case.refs.deployment_id.root),
                    '["read_application"]',
                )
            )
        with case.service.base.resolve(
            case.actor, ref.workspace_id, ref.handle
        ) as stream:
            assert stream.read() == SyntheticAdapter.stdout
        pending = case.service.dispatch_standalone(
            case.caller, {"value": "pending"}, "unknown-launch", lease_seconds=120
        )
        with pytest.raises(RuntimeError, match="lost after launch intent"):
            replace(case.runner, adapter_factory=LostAfterIntent).execute(
                case.caller, pending, case.service
            )
        intent = _one(case.db, Run, pending.fence.run_id).result
        assert json.loads(intent)["launch"]["launch_id"]
        snapshot = case.service.snapshot
        caller = case.caller
        runner = case.runner
    adapter = queue(source)
    item = adapter.seed_input({"synthetic": True}, files={"report.txt": b"attachment"})
    assert adapter.reserve_input() == item
    adapter.release_input(item, load_work_items_types()[1].DONE)
    original = capture_offline_manifest(source, offline=True)
    backup = tmp_path / "detached"
    shutil.copytree(source, backup)
    if dump_sql is not None:
        (backup / "runtime.pgdump").write_bytes(dump_sql())
    pinned = capture_offline_manifest(backup, offline=True, original_datadir=source)
    yield pinned, backup, item, caller, snapshot, pending, intent, ref, runner
    assert capture_offline_manifest(source, offline=True) == original


def test_restore_preserves_publication_but_refuses_relaunch(offline, tmp_path):
    _verify_restored(offline, tmp_path, tmp_path / "restored" / "server.db")


def _verify_restored(offline, tmp_path, location, *, restore_sql=None):
    pinned, backup, item, caller, snapshot, pending, intent, ref, runner = offline
    destination = tmp_path / "restored"
    receipt = restore_offline(pinned, destination, offline=True)
    assert receipt.manifest_sha256 == pinned.sha256
    assert receipt.rebased_attachments == 1
    if restore_sql is not None:
        restore_sql((destination / "runtime.pgdump").read_bytes())
    restored = queue(destination)
    assert restored.load_payload(item) == {"synthetic": True}
    assert restored.get_file(item, "report.txt") == b"attachment"
    with pytest.raises(load_work_items_module().EmptyQueue):
        restored.reserve_input()
    db = Database(location)
    with db.connect(), objects(destination) as provider:
        db.initialize(get_all_model_classes())
        registry = _registry(db, provider)
        service = RunOutputService(
            db, {snapshot.provider_key: provider}, capabilities=registry
        )
        assert _one(db, Run, ref.run_id).status == RunStatus.PASSED
        with service.resolve(caller.actor, ref.workspace_id, ref.handle) as output:
            assert output.run_id == ref.run_id
            assert output.read() == SyntheticAdapter.stdout
        with pytest.raises(AccessDenied):
            with service.resolve(
                Actor(principal_id=str(uuid4())), ref.workspace_id, ref.handle
            ):
                pytest.fail("foreign actor read a sealed output")
        deployments = FoundryDeploymentService(
            FoundryRepository(db), registry, SqlFoundryAuthorization(db), registry
        )
        restarted = StandaloneActionExecution(deployments, service, snapshot)
        assert _one(db, Run, pending.fence.run_id).result == intent
        before = SyntheticAdapter.calls
        with pytest.raises(FenceRejected, match="reconciliation"):
            runner.execute(caller, pending, restarted)
        assert SyntheticAdapter.calls == before
        assert _one(db, Run, pending.fence.run_id).result == intent
    assert (
        capture_offline_manifest(
            backup, offline=True, original_datadir=tmp_path / "source"
        )
        == pinned
    )


@pytest.mark.parametrize(
    "member", ["server.db", "workitems.db", "attachment", "object"]
)
def test_restore_refuses_independent_member_tampering(offline, tmp_path, member):
    pinned, backup, item, *_ = offline
    if member == "attachment":
        path = backup / "work_item_files" / item / "report.txt"
    elif member == "object":
        expected = hashlib.sha256(SyntheticAdapter.stdout).hexdigest()
        path = backup / next(
            m.path
            for m in pinned.members
            if m.sha256 == expected and m.path.startswith("objects/")
        )
        path.chmod(0o600)
    else:
        path = backup / member
    with path.open("ab") as stream:
        stream.write(b"tampered")
    target = tmp_path / "refused"
    with pytest.raises(ValueError):
        restore_offline(pinned, target, offline=True)
    assert not target.exists()


# Same digest as the repository PostgreSQL gate. Never use an ambient DB URL.
_POSTGRES = (
    "postgres@sha256:f7d23353e1b15400d22ebe31189f4d314b87a4c129cc400c8c2d8d4ca127bf81"
)


@pytest.mark.integration_test
@pytest.mark.postgresql
@pytest.mark.skipif(
    os.environ.get("ACTIONS_TEST_POSTGRES_RESTORE") != "1",
    reason="Requires the pinned PostgreSQL image and an owned Linux Docker fixture",
)
def test_quiesced_postgres_and_datadir_restore(tmp_path):
    """Restore a full custom dump, including a non-default table ACL."""
    import psycopg
    from psycopg import sql

    password = uuid4().hex
    writer_password = uuid4().hex
    container = (
        subprocess.run(
            [
                "docker",
                "run",
                "--pull=never",
                "--rm",
                "--detach",
                "--user",
                "postgres",
                "--name",
                f"actions-offline-restore-{uuid4().hex}",
                "--memory=512m",
                "--cpus=1",
                "--pids-limit=128",
                "--tmpfs",
                "/var/lib/postgresql/data:rw,size=256m,mode=0700,uid=70,gid=70",
                "--publish",
                "127.0.0.1::5432",
                "--env",
                "POSTGRES_PASSWORD",
                _POSTGRES,
            ],
            env={**os.environ, "POSTGRES_PASSWORD": password},
            stdout=subprocess.PIPE,
            check=True,
            timeout=30,
        )
        .stdout.decode()
        .strip()
    )

    def execute(*args, payload=None):
        return subprocess.run(
            ["docker", "exec", "-i", container, *args],
            input=payload,
            stdout=subprocess.PIPE,
            check=True,
            timeout=30,
        ).stdout

    def inventory(database):
        rows = execute(
            "psql",
            "-XAt",
            "--set",
            "ON_ERROR_STOP=1",
            "-d",
            database,
            "-c",
            "SELECT relname,pg_get_userbyid(relowner),relacl::text "
            "FROM pg_class WHERE relnamespace = 'public'::regnamespace "
            "AND relkind IN ('r','S') ORDER BY relname",
        )
        return dict(row.split("|", 1) for row in rows.decode().splitlines())

    try:
        binding = subprocess.check_output(
            ["docker", "port", container, "5432/tcp"], timeout=5, text=True
        ).strip()
        host, port = binding.rsplit(":", 1)
        assert host == "127.0.0.1" and port.isdecimal()
        deadline = time.monotonic() + 30
        while True:
            try:
                execute("pg_isready", "-h", host, "-U", "postgres")
                break
            except subprocess.CalledProcessError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("PostgreSQL readiness") from None
                time.sleep(0.2)
        with psycopg.connect(
            host=host,
            port=int(port),
            dbname="postgres",
            user="postgres",
            password=password,
            autocommit=True,
            connect_timeout=5,
        ) as admin:
            admin.execute(
                sql.SQL("CREATE ROLE fixture_writer LOGIN PASSWORD {}").format(
                    sql.Literal(writer_password)
                )
            )
            admin.execute("CREATE ROLE fixture_reader NOLOGIN")
            admin.execute("CREATE DATABASE original OWNER fixture_writer")
            admin.execute("CREATE DATABASE restored OWNER fixture_writer")

        location = f"postgresql://fixture_writer:{writer_password}@{binding}/"

        def dump_sql():
            execute(
                "psql",
                "-X",
                "--set",
                "ON_ERROR_STOP=1",
                "-d",
                "original",
                "-c",
                "SET ROLE fixture_writer; GRANT SELECT ON run TO fixture_reader",
            )
            return execute("pg_dump", "--format=custom", "--dbname=original")

        def restore_sql(archive):
            assert archive.startswith(b"PGDMP")
            execute(
                "pg_restore",
                "--exit-on-error",
                "--single-transaction",
                "--dbname=restored",
                payload=archive,
            )
            assert inventory("restored") == owners

        with _detached_backup(
            tmp_path, location + "original", dump_sql=dump_sql
        ) as offline:
            owners = inventory("original")
            assert owners["run"].startswith("fixture_writer|")
            assert "fixture_reader=r/fixture_writer" in owners["run"]
            _verify_restored(
                offline, tmp_path, location + "restored", restore_sql=restore_sql
            )
            assert inventory("original") == owners
            pinned, backup, *_ = offline
            with (backup / "runtime.pgdump").open("ab") as archive:
                archive.write(b"changed")
            with pytest.raises(ValueError):
                restore_offline(pinned, tmp_path / "refused", offline=True)
            assert not (tmp_path / "refused").exists()
    finally:
        subprocess.run(
            ["docker", "stop", "--time", "5", container],
            check=True,
            stdout=subprocess.DEVNULL,
            timeout=20,
        )
