def test_snapshot_generation_accepts_equivalent_datadir_spelling(tmp_path):
    from actions.server._action_package_handler import ActionPackageHandler

    project = tmp_path / "project"
    project.mkdir()
    (project / "package.yaml").write_text("name: probe\nversion: '1.0'\n")
    (project / "value.txt").write_text("same contents")
    data = tmp_path / "data"
    (data / "subdir").mkdir(parents=True)
    first, _ = ActionPackageHandler(
        str(project), data / "subdir" / ".."
    ).prepare_runtime_source_snapshot()
    second, _ = ActionPackageHandler(
        str(project), data
    ).prepare_runtime_source_snapshot()
    assert first.samefile(second)
    assert (second / "value.txt").read_text() == "same contents"
