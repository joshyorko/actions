import hashlib
import io
import json
import stat
from concurrent.futures import ThreadPoolExecutor
import zipfile

import pytest


def _archive(members: dict[str, bytes]) -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in sorted(members.items()):
            archive.writestr(name, content)
    return output.getvalue()


def _fixture(
    revision: int,
    tag: str,
    archive: bytes | None = None,
    version: str = "0.1.0",
):
    archive = archive or _archive(
        {"README.md": b"starter\n", "package.yaml": b"name: starter\n"}
    )
    catalog = {
        "schema_version": 1,
        "repository": "joshyorko/actions-templates",
        "release_tag": tag,
        "revision": revision,
        "source_commit": "a" * 40,
        "templates": {
            "starter": {
                "version": version,
                "runtime": "1.2.0",
                "rcc": "18.20.0",
                "core": "1.1.1",
                "archive_url": f"https://github.com/joshyorko/actions-templates/releases/download/{tag}/starter-{version}.zip",
                "size": len(archive),
                "sha256": hashlib.sha256(archive).hexdigest(),
                "files": ["README.md", "package.yaml"],
            }
        },
    }
    body = json.dumps(catalog, sort_keys=True).encode()
    url = f"https://github.com/joshyorko/actions-templates/releases/download/{tag}/catalog.json"
    return url, hashlib.sha256(body).hexdigest(), body, archive


def test_refresh_pins_and_activates_a_complete_generation(monkeypatch, tmp_path):
    from actions.server import _template_catalog as catalog

    monkeypatch.setattr(catalog, "catalog_root", lambda: tmp_path / "cache")
    monkeypatch.setattr(
        catalog, "_runtime_tuple", lambda: ("1.2.0", "18.20.0", "1.1.1")
    )
    url, digest, body, archive = _fixture(1, "templates-0.1.0")
    monkeypatch.setattr(
        catalog,
        "_read_url",
        lambda requested, _limit: body if requested == url else archive,
    )

    receipt = catalog.refresh_catalog(url, digest)

    assert receipt == {
        "origin": "joshyorko/actions-templates",
        "release": "templates-0.1.0",
        "revision": 1,
        "sha256": digest,
    }
    assert catalog.list_catalog()["templates"][0]["version"] == "0.1.0"
    assert catalog.resolve_template("starter", "0.1.0").read_bytes() == archive
    assert (tmp_path / "cache" / "active-generation").read_text().strip() == digest


def test_exact_version_requires_matching_runtime_tuple(monkeypatch, tmp_path):
    from actions.server import _template_catalog as catalog

    monkeypatch.setattr(catalog, "catalog_root", lambda: tmp_path / "cache")
    monkeypatch.setattr(
        catalog, "_runtime_tuple", lambda: ("9.9.9", "18.20.0", "1.1.1")
    )
    url, digest, body, archive = _fixture(1, "templates-0.1.0")
    calls = []

    def fetch(requested, _limit):
        calls.append(requested)
        return body if requested == url else archive

    monkeypatch.setattr(catalog, "_read_url", fetch)
    with pytest.raises(catalog.CatalogError, match="requires Runtime/RCC/Core"):
        catalog.refresh_catalog(url, digest)
    assert calls == [url]


def test_bad_archive_does_not_replace_last_known_good_generation(monkeypatch, tmp_path):
    from actions.server import _template_catalog as catalog

    monkeypatch.setattr(catalog, "catalog_root", lambda: tmp_path / "cache")
    monkeypatch.setattr(
        catalog, "_runtime_tuple", lambda: ("1.2.0", "18.20.0", "1.1.1")
    )
    first = _fixture(1, "templates-0.1.0")
    monkeypatch.setattr(
        catalog,
        "_read_url",
        lambda requested, _limit: first[2] if requested == first[0] else first[3],
    )
    catalog.refresh_catalog(first[0], first[1])
    active = (tmp_path / "cache" / "active-generation").read_text()

    second = _fixture(2, "templates-0.2.0")
    corrupt = second[3][:-5]
    monkeypatch.setattr(
        catalog,
        "_read_url",
        lambda requested, _limit: second[2] if requested == second[0] else corrupt,
    )
    with pytest.raises(catalog.CatalogError, match="digest or size mismatch"):
        catalog.refresh_catalog(second[0], second[1])

    assert (tmp_path / "cache" / "active-generation").read_text() == active
    assert catalog.list_catalog()["revision"] == 1


def test_tampered_active_catalog_falls_back_to_retained_verified_generation(
    monkeypatch, tmp_path
):
    from actions.server import _template_catalog as catalog

    monkeypatch.setattr(catalog, "catalog_root", lambda: tmp_path / "cache")
    monkeypatch.setattr(
        catalog, "_runtime_tuple", lambda: ("1.2.0", "18.20.0", "1.1.1")
    )
    first = _fixture(1, "templates-0.1.0")
    second = _fixture(2, "templates-0.2.0", version="0.2.0")
    payloads = {first[0]: first[2], second[0]: second[2]}
    payloads[first[0].replace("catalog.json", "starter-0.1.0.zip")] = first[3]
    payloads[second[0].replace("catalog.json", "starter-0.2.0.zip")] = second[3]
    monkeypatch.setattr(
        catalog, "_read_url", lambda requested, _limit: payloads[requested]
    )
    catalog.refresh_catalog(first[0], first[1])
    catalog.refresh_catalog(second[0], second[1])
    active_digest = (tmp_path / "cache" / "active-generation").read_text().strip()
    (tmp_path / "cache" / "generations" / active_digest / "catalog.json").write_bytes(
        b"tampered"
    )

    assert catalog.list_catalog()["revision"] == 1
    assert catalog.resolve_template("starter", "0.1.0").is_file()


def test_exact_older_version_remains_available_after_refresh(monkeypatch, tmp_path):
    from actions.server import _template_catalog as catalog

    monkeypatch.setattr(catalog, "catalog_root", lambda: tmp_path / "cache")
    monkeypatch.setattr(
        catalog, "_runtime_tuple", lambda: ("1.2.0", "18.20.0", "1.1.1")
    )
    first = _fixture(1, "templates-0.1.0")
    second = _fixture(2, "templates-0.2.0", version="0.2.0")
    payloads = {
        first[0]: first[2],
        first[0].replace("catalog.json", "starter-0.1.0.zip"): first[3],
        second[0]: second[2],
        second[0].replace("catalog.json", "starter-0.2.0.zip"): second[3],
    }
    monkeypatch.setattr(
        catalog, "_read_url", lambda requested, _limit: payloads[requested]
    )

    catalog.refresh_catalog(first[0], first[1])
    catalog.refresh_catalog(second[0], second[1])

    assert catalog.resolve_template("starter", "0.1.0").is_file()
    assert catalog.resolve_template("starter").name == "0.2.0.zip"


def test_concurrent_catalog_refresh_never_activates_an_older_revision(
    monkeypatch, tmp_path
):
    from actions.server import _template_catalog as catalog

    monkeypatch.setattr(catalog, "catalog_root", lambda: tmp_path / "cache")
    monkeypatch.setattr(
        catalog, "_runtime_tuple", lambda: ("1.2.0", "18.20.0", "1.1.1")
    )
    first = _fixture(1, "templates-0.1.0")
    second = _fixture(2, "templates-0.2.0", version="0.2.0")
    payloads = {first[0]: first[2], second[0]: second[2]}
    payloads[first[0].replace("catalog.json", "starter-0.1.0.zip")] = first[3]
    payloads[second[0].replace("catalog.json", "starter-0.2.0.zip")] = second[3]
    monkeypatch.setattr(
        catalog, "_read_url", lambda requested, _limit: payloads[requested]
    )

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(
            pool.map(
                lambda pair: _refresh_outcome(catalog, pair),
                [(first[0], first[1]), (second[0], second[1])],
            )
        )

    assert "error" not in outcomes[1]
    assert catalog.list_catalog()["revision"] == 2


def _refresh_outcome(catalog, pair):
    try:
        return catalog.refresh_catalog(*pair)
    except catalog.CatalogError as error:
        return {"error": str(error)}


@pytest.mark.parametrize(
    "name,mode,valid",
    [
        ("../escape.py", stat.S_IFREG | 0o644, False),
        ("Readme.md", stat.S_IFREG | 0o644, True),
        ("README.md", stat.S_IFREG | 0o644, True),
        ("link", stat.S_IFLNK | 0o777, False),
        ("device", stat.S_IFCHR | 0o600, False),
    ],
)
def test_archive_paths_and_entry_types_are_checked(name, mode, valid):
    from actions.server import _template_catalog as catalog

    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        info = zipfile.ZipInfo(name)
        info.external_attr = mode << 16
        archive.writestr(info, b"x")
    payload = output.getvalue()

    if valid:
        catalog._validate_archive(payload, [name])
    else:
        with pytest.raises(catalog.CatalogError):
            catalog._validate_archive(payload, [name])


def test_catalog_url_rejects_floating_and_non_owner_origins():
    from actions.server import _template_catalog as catalog

    for url in (
        "https://github.com/joshyorko/actions-templates/releases/download/latest/catalog.json",
        "https://example.com/joshyorko/actions-templates/releases/download/v1/catalog.json",
        "https://cdn.sema4.ai/templates/v1/catalog.json",
    ):
        with pytest.raises(catalog.CatalogError):
            catalog._catalog_url(url)


def test_cached_legacy_generation_remains_independent_of_external_refresh(
    tmp_path, monkeypatch
):
    from actions.server import _new_project_helpers as helpers
    from actions.server import _template_catalog as catalog

    cache = tmp_path / "action-templates"
    monkeypatch.setattr(helpers, "_get_action_templates_dir_path", lambda: cache)
    helpers._ensure_latest_templates()
    legacy = (cache / "minimal.zip").read_bytes()

    monkeypatch.setattr(catalog, "catalog_root", lambda: cache)
    monkeypatch.setattr(
        catalog, "_runtime_tuple", lambda: ("1.2.0", "18.20.0", "1.1.1")
    )
    url, digest, body, archive = _fixture(1, "templates-0.1.0")
    monkeypatch.setattr(
        catalog,
        "_read_url",
        lambda requested, _limit: body if requested == url else archive,
    )
    catalog.refresh_catalog(url, digest)

    assert (cache / "minimal.zip").read_bytes() == legacy
    assert helpers._get_local_templates_metadata() is not None


def test_action_server_new_is_offline_and_does_not_initialize_rcc(
    monkeypatch, tmp_path
):
    from actions.server import _download_rcc
    from actions.server._cli_impl import _main_retcode
    from actions.server import _new_project_helpers

    monkeypatch.setattr(
        _new_project_helpers,
        "_get_action_templates_dir_path",
        lambda: tmp_path / "cache",
    )
    monkeypatch.setattr(
        _download_rcc,
        "download_rcc",
        lambda *args, **kwargs: pytest.fail("offline scaffold initialized RCC"),
    )

    project = tmp_path / "offline-project"
    assert (
        _main_retcode(
            ["new", "--name", str(project), "--template", "minimal", "--offline"]
        )
        == 0
    )
    assert (project / "package.yaml").is_file()


def test_project_generation_rejects_nonempty_destination_without_overwriting(
    monkeypatch, tmp_path
):
    from actions.server import _new_project_helpers as helpers

    monkeypatch.setattr(
        helpers, "_get_action_templates_dir_path", lambda: tmp_path / "cache"
    )
    project = tmp_path / "existing"
    project.mkdir()
    protected = project / "package.yaml"
    protected.write_text("owner data\n")
    helpers._ensure_latest_templates()

    with pytest.raises(RuntimeError, match="already exists and is not empty"):
        helpers._unpack_template("minimal", str(project))

    assert protected.read_text() == "owner data\n"
