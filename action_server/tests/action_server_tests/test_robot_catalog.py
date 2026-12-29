import asyncio
from pathlib import Path
from types import SimpleNamespace

from actions.server import _api_robots
from actions.server._models import Action, ActionPackage, create_db


def _robot(root: Path, manifest: str = "robot.yaml") -> Path:
    root.mkdir(parents=True)
    (root / manifest).write_text("name: worker\ntasks:\n  Check:\n    shell: echo ok\n")
    return root


def test_catalog_follows_active_sources_and_preserves_distinct_robots(
    tmp_path, monkeypatch
):
    datadir = tmp_path / "runtime"
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(
        _api_robots, "get_settings", lambda: SimpleNamespace(datadir=datadir)
    )
    store = datadir / ".rcc-runtime-sources"
    prior = _robot(store / ("a" * 64) / "automation" / "worker")
    active = _robot(store / ("b" * 64) / "automation" / "worker")
    other = _robot(store / ("c" * 64) / "worker", "package.yaml")
    tasks = _robot(store / ("d" * 64) / "worker", "package.yaml")
    standalone = _robot(datadir / "local" / "worker")
    (standalone / "package.yaml").write_text("name: shadowed\ntasks:\n  Test: {}\n")
    imported = _robot(home / ".robots" / "worker")
    _robot(store / ".staging" / "partial")

    def catalog():
        robots = asyncio.run(_api_robots.get_robot_catalog()).robots
        assert all(robot.name == "worker" for robot in robots)
        return sorted(Path(robot.path) for robot in robots)

    with create_db(tmp_path / "server.db") as db:
        with db.transaction():
            db.insert(ActionPackage("tasks", "tasks", str(tasks.parent), "hash", "{}"))
            for key, path in (
                ("main", active.parents[1]),
                ("other", other.parent.relative_to(datadir)),
            ):
                db.insert(ActionPackage(key, key, str(path), "hash", "{}"))
                db.insert(Action(key, key, "check", "", "actions.py", 1, "{}", "{}"))

        assert catalog() == sorted([active, other, tasks, standalone, imported])
        with db.transaction():
            db.update_by_id(ActionPackage, "main", {"directory": str(prior.parents[1])})
            db.update_by_id(Action, "other", {"enabled": False})
        assert catalog() == sorted([prior, tasks, standalone, imported])
        assert (active / "robot.yaml").is_file()


def test_catalog_omits_unregistered_snapshots_without_parsing_them(
    tmp_path, monkeypatch
):
    datadir = tmp_path / "runtime"
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    monkeypatch.setattr(
        _api_robots, "get_settings", lambda: SimpleNamespace(datadir=datadir)
    )
    _robot(datadir / ".rcc-runtime-sources" / ("d" * 64) / "worker")
    parsed = []
    monkeypatch.setattr(
        _api_robots.yaml, "safe_load", lambda stream: parsed.append(stream.name)
    )
    with create_db(tmp_path / "server.db"):
        assert not asyncio.run(_api_robots.get_robot_catalog()).robots
    assert not parsed
