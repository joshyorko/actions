"""Check an exact inbox wheel and sdist against the tagged source before upload."""

from __future__ import annotations

import re
import stat
import sys
import tarfile
import zipfile
from email.parser import BytesParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def verify(directory: Path, version: str) -> None:
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError("stable version required")
    stem = f"actions_inbound_email-{version}"
    wheel = directory / f"{stem}-py3-none-any.whl"
    sdist = directory / f"{stem}.tar.gz"
    if directory.is_symlink() or set(directory.iterdir()) != {wheel, sdist}:
        raise ValueError("unexpected distribution inventory")
    if any(path.is_symlink() or not path.is_file() for path in (wheel, sdist)):
        raise ValueError("regular distribution files required")

    package = ROOT / "src/actions/inbound_email"
    sources = {
        path.relative_to(ROOT / "src").as_posix(): path.read_bytes()
        for path in [*package.glob("*.py"), package / "py.typed"]
    }
    info = stem + ".dist-info"
    with zipfile.ZipFile(wheel) as archive:
        expected = set(sources) | {f"{info}/{name}" for name in ("METADATA", "WHEEL", "RECORD")}
        if sorted(archive.namelist()) != sorted(expected) or any(
            stat.S_ISLNK(item.external_attr >> 16) for item in archive.infolist()
        ):
            raise ValueError("unexpected wheel members")
        if any(archive.read(name) != data for name, data in sources.items()):
            raise ValueError("wheel source mismatch")
        metadata = archive.read(f"{info}/METADATA")

    files = {f"{stem}/src/{name}": data for name, data in sources.items()}
    for name in ("README.md", "pyproject.toml"):
        files[f"{stem}/{name}"] = (ROOT / name).read_bytes()
    with tarfile.open(sdist, "r:gz") as source:
        if sorted(source.getnames()) != sorted([*files, f"{stem}/PKG-INFO"]):
            raise ValueError("unexpected sdist members")
        for member in source:
            if not member.isfile():
                raise ValueError("non-regular sdist member")
            stream = source.extractfile(member)
            if stream is None:
                raise ValueError("missing sdist member")
            data = stream.read()
            if member.name in files and files[member.name] != data:
                raise ValueError("sdist source mismatch")
            if member.name.endswith("/PKG-INFO"):
                _identity(data, version)
    _identity(metadata, version)


def _identity(data: bytes, version: str) -> None:
    metadata = BytesParser().parsebytes(data)
    if metadata.get_all("Name") != ["actions-inbound-email"] or metadata.get_all("Version") != [
        version
    ]:
        raise ValueError("distribution metadata mismatch")


if __name__ == "__main__":
    verify(Path(sys.argv[1]), sys.argv[2])
