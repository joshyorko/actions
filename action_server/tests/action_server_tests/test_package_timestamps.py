from types import SimpleNamespace

import pytest


@pytest.mark.parametrize("changed", [False, True])
def test_package_member_compares_change_times_from_the_same_clock(
    tmp_path, monkeypatch, changed
):
    from actions.server.package import private_paths

    member = tmp_path / "package.yaml"
    member.write_bytes(b"name: example\n")
    original = private_paths.os.fstat
    calls = []

    def file_clock(fd):
        info = original(fd)
        if info.st_ino != member.stat().st_ino:
            return info
        # Windows path stat can expose creation time while fstat reports
        # the last metadata change. Each clock must be stable across a read.
        delta = 2 if changed and calls else 1
        calls.append(fd)
        return SimpleNamespace(
            st_dev=info.st_dev,
            st_ino=info.st_ino,
            st_mtime_ns=info.st_mtime_ns,
            st_ctime_ns=info.st_ctime_ns + delta,
            st_size=info.st_size,
            st_nlink=info.st_nlink,
            st_mode=info.st_mode,
        )

    monkeypatch.setattr(private_paths.os, "fstat", file_clock)
    if changed:
        with pytest.raises(private_paths.ActionServerValidationError):
            private_paths.read_member(tmp_path, member, set())
    else:
        data, _ = private_paths.read_member(tmp_path, member, set())
        assert data == member.read_bytes()
    assert len(calls) == 2
