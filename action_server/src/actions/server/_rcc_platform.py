"""Dependency-free RCC platform contract shared by wheel builds and startup."""

import hashlib
from pathlib import Path

# Digests are GitHub's immutable release-asset SHA-256 values for the exact
# official joshyorko/rcc release. Candidate builds must never populate this map.
RCC_RELEASE_SHA256: dict[str, dict[str, str]] = {
    "18.19.12": {
        "rcc-linuxarm64": "e161f9d750776c376ef19ba15676b166447bc12096d208de2ecbbe51899cb1d2",
    },
    "18.20.0": {
        "rcc-linux64": "b771816ae1f051528867ea4f9ee4fbdc1f47220203b79f083e7b7dc2e22fb72b",
        "rcc-linuxarm64": "e76be5c1aeb6b060da698c08ac4dad1e42abec5eb5593eba6b535c7fabbd8406",
        "rcc-macos64": "dc2e73f4ca5ea996e6abfad7299014cef444a3f7fbc97ea6b0a78927cc4693b8",
        "rcc-macosarm64": "850dc39e16694c77c1cf26c5fd40c039f05a6ecf7b58335a2c4738f6d7c201a0",
        "rcc-windows64.exe": "6ea8c679c5e947134e4962e580c9e17d53bbfb92ba31ba6e864954d5900deb90",
    },
}
# Retain this symbol for the existing Linux ARM64 qualification harness.
LINUX_ARM64_RELEASE_SHA256: dict[str, str] = {
    version: assets["rcc-linuxarm64"]
    for version, assets in RCC_RELEASE_SHA256.items()
    if "rcc-linuxarm64" in assets
}


def rcc_asset_name(system: str, machine: str) -> str:
    machine = machine.lower()
    assets = {
        ("linux", "x86_64"): "rcc-linux64",
        ("linux", "amd64"): "rcc-linux64",
        ("linux", "aarch64"): "rcc-linuxarm64",
        ("linux", "arm64"): "rcc-linuxarm64",
        ("darwin", "arm64"): "rcc-macosarm64",
        ("darwin", "aarch64"): "rcc-macosarm64",
        ("darwin", "x86_64"): "rcc-macos64",
        ("win32", "amd64"): "rcc-windows64.exe",
        ("win32", "x86_64"): "rcc-windows64.exe",
    }
    try:
        return assets[system, machine]
    except KeyError:
        raise RuntimeError(f"Unsupported RCC platform: {system}/{machine}") from None


def expected_sha256(version: str, asset: str) -> str:
    digest = (
        LINUX_ARM64_RELEASE_SHA256.get(version)
        if asset == "rcc-linuxarm64"
        else RCC_RELEASE_SHA256.get(version, {}).get(asset)
    )
    if digest is None:
        raise RuntimeError(
            f"RCC {version} {asset} requires an official release checksum "
            "and verified release metadata; candidate builds are test-only."
        )
    return digest


def verify_rcc(path: Path, version: str, asset: str) -> None:
    digest = expected_sha256(version, asset)
    with path.open("rb") as stream:
        header = stream.read(20)
        stream.seek(0)
        actual = hashlib.file_digest(stream, "sha256").hexdigest()
    if actual != digest:
        raise RuntimeError(f"RCC checksum mismatch for {asset}")
    if asset == "rcc-linuxarm64" and (
        header[:6] != b"\x7fELF\x02\x01" or header[18:20] != b"\xb7\x00"
    ):
        raise RuntimeError("RCC Linux ARM64 must be a little-endian AArch64 ELF64")
