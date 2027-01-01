import io
import os
from argparse import Namespace
from collections.abc import Iterator
from configparser import ConfigParser
from json import dumps, loads
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import AsyncMock, patch
from urllib.parse import urlparse

import pytest
from pytest import MonkeyPatch

from bandersnatch import delete as delete_module
from bandersnatch.configuration import BandersnatchConfig
from bandersnatch.delete import delete_packages, delete_path, delete_simple_page
from bandersnatch.errors import PackageNotFound
from bandersnatch.master import Master
from bandersnatch.mirror import BandersnatchMirror
from bandersnatch.utils import find, local_release_file_path

EXPECTED_WEB_BEFORE_DELETION = """\
json
json{0}cooper
json{0}unittest
packages
packages{0}69
packages{0}69{0}cooper-6.9.tar.gz
packages{0}69{0}cooper-6.9.tar.gz.metadata
packages{0}69{0}unittest-6.9.tar.gz
packages{0}69{0}unittest-6.9.tar.gz.metadata
packages{0}7b
packages{0}7b{0}cooper-6.9-py3-none-any.whl
packages{0}7b{0}cooper-6.9-py3-none-any.whl.metadata
packages{0}7b{0}unittest-6.9-py3-none-any.whl
packages{0}7b{0}unittest-6.9-py3-none-any.whl.metadata
pypi
pypi{0}cooper
pypi{0}cooper{0}json
pypi{0}unittest
pypi{0}unittest{0}json
simple
simple{0}cooper
simple{0}cooper{0}index.html
simple{0}unittest
simple{0}unittest{0}index.html\
""".format(os.sep)
EXPECTED_WEB_AFTER_DELETION = """\
json
packages
packages{0}69
packages{0}7b
pypi
simple\
""".format(os.sep)
MOCK_JSON_TEMPLATE = """{
    "releases": {
        "6.9": [
            {"url": "https://files.ph.org/packages/7b/PKGNAME-6.9-py3-none-any.whl"},
            {"url": "https://files.ph.org/packages/69/PKGNAME-6.9.tar.gz"}
        ]
    }
}
"""


def _fake_args() -> Namespace:
    return Namespace(
        dry_run=True,
        pypi_packages=["cooper", "unittest"],
        workers=0,
        skip_json_fetch=False,
    )


def _fake_config() -> ConfigParser:
    cp = ConfigParser()
    cp.add_section("mirror")
    cp["mirror"]["directory"] = "/tmp/unittest"
    cp["mirror"]["workers"] = "1"
    cp["mirror"]["storage-backend"] = "filesystem"
    cp["mirror"]["storage-filesystem-manage-permissions"] = "true"
    cp["mirror"]["hash-index"] = "true"
    return cp


@pytest.mark.asyncio
async def test_delete_path(reset_storage_plugins: None) -> None:
    # 'delete_path' is one of the few places 'storage_backend_plugins' is used without the 'clear_cache' option.
    # For interactive use this is not relevant, but when running tests there can be an order-dependent error
    # caused by 'delete_path' trying to use the event loop from a previous test. The storage plugin initializer
    # gets the current event loop and saves it in an attribute, but test event loops are scoped, so if a plugin
    # is created in one event loop scope and used in another the stored loop will be closed.
    BandersnatchConfig().read_dict(_fake_config())
    with TemporaryDirectory() as td:
        td_path = Path(td)
        fake_path = td_path / "unittest-file.tgz"
        with patch("bandersnatch.delete.logger.info") as mock_log:
            assert await delete_path(fake_path, True) == 0
            assert mock_log.call_count == 1

        with patch("bandersnatch.delete.logger.debug") as mock_log:
            assert await delete_path(fake_path, False) == 0
            assert mock_log.call_count == 1

        fake_path.touch()
        # Remove file
        assert await delete_path(fake_path, False) == 0
        # File should be gone - We should log that via debug
        with patch("bandersnatch.delete.logger.debug") as mock_log:
            assert await delete_path(fake_path, False) == 0
            assert mock_log.call_count == 1


@pytest.mark.asyncio
async def test_delete_packages() -> None:
    args = _fake_args()
    config = _fake_config()
    master = Master("https://unittest.org")

    with TemporaryDirectory() as td:
        td_path = Path(td)
        config["mirror"]["directory"] = td
        web_path = td_path / "web"
        json_path = web_path / "json"
        json_path.mkdir(parents=True)
        pypi_path = web_path / "pypi"
        pypi_path.mkdir(parents=True)
        simple_path = web_path / "simple"

        # Setup web tree with some json, package index.html + fake blobs
        for package_name in args.pypi_packages:
            package_simple_path = simple_path / package_name
            package_simple_path.mkdir(parents=True)
            package_index_path = package_simple_path / "index.html"
            package_index_path.touch()

            package_json_str = MOCK_JSON_TEMPLATE.replace("PKGNAME", package_name)
            package_json_path = json_path / package_name
            with package_json_path.open("w") as pjfp:
                pjfp.write(package_json_str)
            legacy_json_path = pypi_path / package_name / "json"
            legacy_json_path.parent.mkdir()
            legacy_json_path.write_bytes(package_json_path.read_bytes())

            package_json = loads(package_json_str)
            for _version, blobs in package_json["releases"].items():
                for blob in blobs:
                    url_parts = urlparse(blob["url"])
                    blob_path = web_path / url_parts.path[1:]
                    blob_path.parent.mkdir(parents=True, exist_ok=True)
                    blob_path.touch()
                    # PEP 658/714 core metadata should also get removed
                    blob_path.with_name(f"{blob_path.name}.metadata").touch()

        # See we have a correct mirror setup
        assert find(web_path) == EXPECTED_WEB_BEFORE_DELETION

        args.dry_run = True
        assert await delete_packages(config, args, master) == 0

        args.dry_run = False
        with patch("bandersnatch.delete.logger.info") as mock_log:
            assert await delete_packages(config, args, master) == 0
            assert mock_log.call_count == 1

        # See we've deleted it all
        assert find(web_path) == EXPECTED_WEB_AFTER_DELETION


@pytest.mark.asyncio
async def test_delete_packages_reads_the_json_through_the_storage_backend() -> None:
    """Both JSON checks go through the backend, so a backend that serves the
    JSON without it being on the local filesystem still cleans up the blobs."""
    args = _fake_args()
    args.pypi_packages = ["cooper"]
    args.dry_run = False
    config = _fake_config()
    master = Master("https://unittest.org")

    with TemporaryDirectory() as td:
        td_path = Path(td)
        config["mirror"]["directory"] = td
        web_path = td_path / "web"
        json_path = web_path / "json"
        json_path.mkdir(parents=True)
        (web_path / "pypi").mkdir(parents=True)
        (web_path / "simple" / "cooper").mkdir(parents=True)
        (web_path / "simple" / "cooper" / "index.html").touch()

        package_json_str = MOCK_JSON_TEMPLATE.replace("PKGNAME", "cooper")
        blob_paths = []
        for _version, blobs in loads(package_json_str)["releases"].items():
            for blob in blobs:
                blob_path = web_path / urlparse(blob["url"]).path[1:]
                blob_path.parent.mkdir(parents=True, exist_ok=True)
                blob_path.touch()
                blob_paths.append(blob_path)
        assert blob_paths

        # The JSON is served by the backend only: it is deliberately absent
        # from the local filesystem.
        json_full_path = json_path / "cooper"
        real_plugins = delete_module.storage_backend_plugins

        def backend_serving_json(
            *plugin_args: Any, **plugin_kwargs: Any
        ) -> Iterator[Any]:
            backend = next(iter(real_plugins(*plugin_args, **plugin_kwargs)))

            class BackendWithJSON:
                def __getattr__(self, name: str) -> Any:
                    return getattr(backend, name)

                def exists(self, path: Any) -> bool:
                    if Path(path) == json_full_path:
                        return True
                    return backend.exists(path)

                def open_file(self, path: Any, *args: Any, **kwargs: Any) -> Any:
                    if Path(path) == json_full_path:
                        return io.StringIO(package_json_str)
                    return backend.open_file(path, *args, **kwargs)

            return iter([BackendWithJSON()])

        with patch.object(
            delete_module, "storage_backend_plugins", backend_serving_json
        ):
            assert await delete_packages(config, args, master) == 0

        assert not json_full_path.exists()
        for blob_path in blob_paths:
            assert not blob_path.exists()


@pytest.mark.asyncio
async def test_delete_packages_no_exist() -> None:
    args = _fake_args()
    master = Master("https://unittest.org")
    with patch("bandersnatch.delete.logger.error") as mock_log:
        assert await delete_packages(_fake_config(), args, master) == 0
        assert mock_log.call_count == len(args.pypi_packages)


@pytest.mark.asyncio
async def test_delete_packages_skip_json_fetch(mirror: BandersnatchMirror) -> None:
    """--skip-json-fetch must skip the fetch but still delete local artifacts.

    Regression test: previously the flag `continue`d past the whole deletion
    path, so a package with no local /json/<name> (the case the flag targets)
    kept its simple index / legacy metadata and falsely reported success.
    """
    args = _fake_args()
    args.skip_json_fetch = True
    args.dry_run = False
    args.pypi_packages = ["cooper", "unittest"]
    config = _fake_config()
    config["mirror"]["directory"] = str(mirror.homedir)
    master = mirror.master
    get_package_metadata = AsyncMock()
    with patch.object(master, "get_package_metadata", get_package_metadata):
        # Local simple + legacy (pypi/<name>/json) pages, but no json/<name>
        created: list[Path] = []
        for package_name in args.pypi_packages:
            simple_dir = mirror.webdir / "simple" / package_name
            simple_dir.mkdir(parents=True)
            index_page = simple_dir / "index.html"
            index_page.touch()
            legacy_dir = mirror.webdir / "pypi" / package_name
            legacy_dir.mkdir(parents=True)
            legacy_json = legacy_dir / "json"
            legacy_json.touch()
            created += [index_page, legacy_json]

        with patch("bandersnatch.delete.logger.info") as mock_log:
            assert await delete_packages(config, args, master) == 0
            calls = [str(call) for call in mock_log.call_args_list]
            assert any("Skipping JSON fetch" in c for c in calls)

        # No remote fetch was attempted ...
        get_package_metadata.assert_not_called()
        # ... but local cleanup still ran
        for path in created:
            assert not path.exists(), f"{path} should have been deleted"
        for package_name in args.pypi_packages:
            assert not (mirror.webdir / "simple" / package_name).exists()


@pytest.mark.asyncio
async def test_delete_simple_page() -> None:
    with TemporaryDirectory() as td:
        td_path = Path(td)
        packages = ["foo", "bar"]
        # creating simple pages
        for p in packages:
            index = td_path / p
            index_hashed = td_path / p[0] / p
            json_dir = index / "json"
            hashed_json_dir = index_hashed / "json"
            index.mkdir(parents=True)
            index_hashed.mkdir(parents=True)
            json_dir.mkdir(parents=True)
            hashed_json_dir.mkdir(parents=True)
            (index / "index.html").touch()
            (index_hashed / "index.html").touch()
        await delete_simple_page(td_path, "foo", dry_run=False)
        assert not (td_path / "foo" / "index.html").exists()
        assert not (td_path / "foo" / "json").exists()
        assert (td_path / "f" / "foo").exists()
        assert (td_path / "f" / "foo" / "index.html").exists()
        assert (td_path / "bar").exists()
        assert (td_path / "bar" / "index.html").exists()
        await delete_simple_page(td_path, "foo", hash_index=True, dry_run=False)
        assert not (td_path / "f" / "foo" / "index.html").exists()
        assert not (td_path / "f" / "foo" / "json").exists()


@pytest.mark.asyncio
async def test_delete_simple_page_keeps_hash_index_letter_folder() -> None:
    with TemporaryDirectory() as td:
        td_path = Path(td)
        for package in ("q", "qrcode"):
            page_dir = td_path / "q" / package
            page_dir.mkdir(parents=True)
            (page_dir / "index.html").touch()
        await delete_simple_page(td_path, "q", hash_index=True, dry_run=False)
        assert not (td_path / "q" / "q").exists()
        assert (td_path / "q" / "qrcode" / "index.html").exists()


@pytest.mark.asyncio
async def test_delete_package_json_not_exists(
    mirror: BandersnatchMirror, monkeypatch: MonkeyPatch
) -> None:
    master = mirror.master
    get_package_metadata_404 = AsyncMock(side_effect=PackageNotFound("cooper"))
    monkeypatch.setattr(master, "get_package_metadata", get_package_metadata_404)
    package_simple_dir = mirror.webdir / "simple" / "cooper"
    package_simple_dir.mkdir()
    index_page = package_simple_dir / "index.html"
    index_page.touch()
    assert index_page.exists()
    args = _fake_args()
    args.dry_run = False
    config = _fake_config()
    config["mirror"]["directory"] = str(mirror.homedir)
    assert await delete_packages(config, args, master) == 0
    assert not index_page.exists()
    assert not package_simple_dir.exists()


def _package_file_url(*parts: str) -> str:
    return "https://files.example.test/packages/" + "/".join(parts)


@pytest.mark.asyncio
async def test_delete_packages_refuses_release_url_outside_mirror() -> None:
    """delete refuses a release URL that leaves the mirror and still removes a local file.

    The decoy files live in the same temporary directory as the mirror, outside
    the mirror directory. They are files, not directories.
    """
    args = _fake_args()
    args.dry_run = False
    args.pypi_packages = ["cooper"]
    config = _fake_config()
    config["mirror"]["hash-index"] = "false"
    master = Master("https://unittest.org")
    parent = ".."
    encoded_parent = "%2e%2e"
    with TemporaryDirectory() as td:
        root = Path(td)
        mirror_dir = root / "mirror"
        web = mirror_dir / "web"
        good = web / "packages" / "7b" / "cooper-1.0.whl"
        good.parent.mkdir(parents=True)
        good.write_bytes(b"wheel")
        good.with_name(f"{good.name}.metadata").write_bytes(b"meta")
        decoy = root / "decoy.bin"
        encoded = root / "encoded.bin"
        decoy.write_bytes(b"keep")
        encoded.write_bytes(b"keep")
        literal_url = _package_file_url(parent, parent, parent, decoy.name)
        encoded_url = _package_file_url(
            encoded_parent, encoded_parent, encoded_parent, encoded.name
        )
        assert local_release_file_path(web, literal_url) is None
        assert local_release_file_path(web, encoded_url) is None
        package_json = {
            "releases": {
                "1.0": [
                    {"url": _package_file_url("7b", good.name)},
                    {"url": literal_url},
                    {"url": encoded_url},
                ]
            }
        }
        json_path = web / "json" / "cooper"
        json_path.parent.mkdir(parents=True)
        json_path.write_text(dumps(package_json), encoding="utf-8")
        config["mirror"]["directory"] = str(mirror_dir)

        assert await delete_packages(config, args, master) == 0

        assert not good.exists()
        assert not good.with_name(f"{good.name}.metadata").exists()
        assert decoy.read_bytes() == b"keep"
        assert encoded.read_bytes() == b"keep"
        assert mirror_dir.is_dir()
        assert (web / "packages").is_dir()
        assert not json_path.exists()
