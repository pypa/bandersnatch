import asyncio
import configparser
import json
import logging
import os
import sqlite3
import sys
import tempfile
import threading
import unittest.mock as mock
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from shutil import rmtree
from tempfile import gettempdir
from typing import Any
from unittest.mock import AsyncMock

import pytest
from aiohttp.client_exceptions import ServerTimeoutError

import bandersnatch
from bandersnatch.errors import PackageNotFound
from bandersnatch.filter import LoadedFilters
from bandersnatch.master import Master
from bandersnatch.storage import PATH_TYPES, FileSpec
from bandersnatch.tests.mock_config import mock_config
from bandersnatch.utils import convert_url_to_path, find
from bandersnatch_storage_plugins.filesystem import FilesystemStorage

from bandersnatch.verify import (  # isort:skip
    DownloadStats,
    get_latest_json,
    delete_unowned_files,
    load_package,
    log_download_summary,
    metadata_verify,
    verify_producer,
    verify,
    _parse_release_file_size,
)


def _make_fs_storage(directory: Path | str) -> FilesystemStorage:
    """Create a FilesystemStorage backed by *directory* for use in tests."""
    cfg = configparser.ConfigParser()
    cfg.read_dict({
        "mirror": {
            "storage-backend": "filesystem",
            "directory": str(directory),
            "workers": "2",
            "compare-method": "hash",
            "digest_name": "sha256",
            "stop-on-error": "false",
        }
    })
    return FilesystemStorage(config=cfg)


def _verify_mirror_config(
    tmp_path: Path, verifiers: str = "1"
) -> configparser.ConfigParser:
    """Full mirror config for verify_producer() / metadata_verify() integration tests."""
    cfg = configparser.ConfigParser()
    cfg.read_dict({
        "mirror": {
            "storage-backend": "filesystem",
            "directory": str(tmp_path),
            "master": "https://unittest.org",
            "timeout": "10",
            "global-timeout": "1800",
            "workers": "1",
            "verifiers": verifiers,
            "compare-method": "hash",
            "digest_name": "sha256",
            "stop-on-error": "false",
        }
    })
    return cfg


class VerifyArgs:
    dry_run = True
    json_update = False
    delete = False
    workers = 1


async def do_nothing(*args: Any, **kwargs: Any) -> None:
    pass


async def do_nothing_stats(*args: Any, **kwargs: Any) -> DownloadStats:
    return DownloadStats()


def some_paths(*_: Any, **__: Any) -> list[Path]:
    return [Path("/data/pypi/web/json/bandersnatch"), Path("/data/pypi/web/json/black")]


class FakeConfig:
    def get(self, section: str, item: str, fallback: str = "") -> str:
        if section == "mirror":
            if item == "directory":
                return "/data/pypi"
            if item == "master":
                return "https://unittest.org"
            if item == "storage-backend":
                return "filesystem"
        return fallback

    def getfloat(self, section: str, item: str, fallback: float = 0.5) -> float:
        return fallback

    def getint(self, section: str, item: str, fallback: int = 5) -> int:
        return fallback

    def getboolean(self, section: str, item: str, fallback: bool = False) -> bool:
        if section == "mirror":
            if item == "stop-on-error":
                return False
        return fallback


# TODO: Support testing sharded simple dirs
class FakeMirror:
    def __init__(self, entropy: str = "") -> None:
        self.mirror_base = Path(gettempdir()) / f"pypi_unittest_{os.getpid()}{entropy}"
        if self.mirror_base.exists():
            return
        self.web_base = self.mirror_base / "web"
        self.web_base.mkdir(parents=True)
        self.json_path = self.web_base / "json"
        self.package_path = self.web_base / "packages"
        self.pypi_path = self.web_base / "pypi"
        self.simple_path = self.web_base / "simple"

        for web_dir in (
            self.json_path,
            self.package_path,
            self.pypi_path,
            self.simple_path,
        ):
            web_dir.mkdir()

        self.pypi_packages = {
            "bandersnatch": {
                "bandersnatch-0.6.9": {
                    "filename": "bandersnatch-0.6.9.tar.gz",
                    "contents": "69",
                    "sha256": (
                        "b35e87b5838011a3637be660e4238af9a55e4edc74404c990f7a558e7f416658"
                    ),  # noqa: E501
                    "url": (
                        "https://test.pypi.org/packages/8f/1a/6969/bandersnatch-0.6.9.tar.gz"
                    ),  # noqa: E501
                }
            },
            "black": {
                "black-2018.6.9": {
                    "filename": "black-2018.6.9.tar.gz",
                    "contents": "69",
                    "sha256": (
                        "b35e87b5838011a3637be660e4238af9a55e4edc74404c990f7a558e7f416658"
                    ),  # noqa: E501
                    "url": (
                        "https://test.pypi.org/packages/8f/1a/6969/black-2018.6.9.tar.gz"
                    ),  # noqa: E501
                },
                "black-2019.6.9": {
                    "filename": "black-2019.6.9.tar.gz",
                    "contents": "1469",
                    "sha256": (
                        "c896470f5975bd5dc7d173871faca19848855b01bacf3171e9424b8a993b528b"
                    ),  # noqa: E501
                    "url": (
                        "https://test.pypi.org/packages/8f/1a/1aa0/black-2019.6.9.tar.gz"
                    ),  # noqa: E501
                },
            },
        }

        # Create each subdir of web
        self.setup_json()
        self.setup_simple()
        self.setup_packages()

    def clean_up(self) -> None:
        if self.mirror_base.exists():
            rmtree(self.mirror_base)

    def setup_json(self) -> None:
        for pkg in self.pypi_packages.keys():
            pkg_json = self.json_path / pkg
            pkg_json.touch()
            pkg_legacy_json = self.pypi_path / pkg / "json"
            pkg_legacy_json.parent.mkdir()
            pkg_legacy_json.symlink_to(str(pkg_json))

    def setup_packages(self) -> None:
        for _pkg, dists in self.pypi_packages.items():
            for _version, metadata in dists.items():
                dist_file = self.web_base / convert_url_to_path(metadata["url"])
                dist_file.parent.mkdir(exist_ok=True, parents=True)
                with dist_file.open("w") as dfp:
                    dfp.write(metadata["contents"])

    def setup_simple(self) -> None:
        for pkg in self.pypi_packages.keys():
            pkg_dir = self.simple_path / pkg
            pkg_dir.mkdir()
            index_path = pkg_dir / "index.html"
            index_path.touch()


@pytest.mark.asyncio
async def test_verify_producer(monkeypatch: pytest.MonkeyPatch) -> None:
    fm = FakeMirror("test_async_verify")
    fc = configparser.ConfigParser()
    fc["mirror"] = {}
    fc["mirror"]["verifiers"] = "2"
    storage_backend = _make_fs_storage(fm.mirror_base)
    master = Master("https://unittest.org")
    json_files = ["web/json/bandersnatch", "web/json/black"]
    processed: list[str] = []

    async def track_verify(*args: Any, **kwargs: Any) -> None:
        processed.append(args[3])

    monkeypatch.setattr(bandersnatch.verify, "verify", track_verify)
    await verify_producer(
        master, fc, storage_backend, [], fm.mirror_base, json_files, mock.Mock(), None
    )
    assert sorted(processed) == sorted(json_files)


@pytest.mark.asyncio
async def test_verify_producer_distributes_work_with_multiple_verifiers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Each package is verified exactly once with multiple concurrent consumers."""
    fc = _verify_mirror_config(tmp_path, verifiers="3")
    storage_backend = FilesystemStorage(config=fc)
    json_files = ["pkgone", "pkgtwo", "pkgthree"]
    processed: list[str] = []

    async def track_verify(*args: Any, **kwargs: Any) -> None:
        processed.append(args[3])

    monkeypatch.setattr(bandersnatch.verify, "verify", track_verify)
    await verify_producer(
        Master("https://unittest.org"),
        fc,
        storage_backend,
        [],
        tmp_path,
        json_files,
        mock.Mock(),
        None,
    )

    assert sorted(processed) == sorted(json_files)
    assert len(processed) == len(json_files)


@pytest.mark.asyncio
async def test_verify_producer_extra_verifiers_finish_cleanly(
    tmp_path: Path,
) -> None:
    """Idle consumers exit when the queue is drained (verifiers > package count)."""
    import hashlib

    fc = _verify_mirror_config(tmp_path, verifiers="5")
    storage_backend = FilesystemStorage(config=fc)

    jsonpath = tmp_path / "web" / "json"
    jsonpath.mkdir(parents=True)
    url = "https://files.pythonhosted.org/packages/aa/bb/only.whl"
    sha256 = hashlib.sha256(b"content").hexdigest()
    (jsonpath / "onlypkg").write_text(_pkg_json("only.whl", url, sha256, 100))

    stats = await verify_producer(
        Master("https://unittest.org"),
        fc,
        storage_backend,
        [],
        tmp_path,
        ["onlypkg"],
        VerifyArgs(),  # type: ignore[arg-type]
        None,
    )

    assert stats == DownloadStats(file_count=1, total_bytes=100, unknown_size_count=0)


def test_fake_mirror() -> None:
    expected_mirror_layout = """\
web
web{0}json
web{0}json{0}bandersnatch
web{0}json{0}black
web{0}packages
web{0}packages{0}8f
web{0}packages{0}8f{0}1a
web{0}packages{0}8f{0}1a{0}1aa0
web{0}packages{0}8f{0}1a{0}1aa0{0}black-2019.6.9.tar.gz
web{0}packages{0}8f{0}1a{0}6969
web{0}packages{0}8f{0}1a{0}6969{0}bandersnatch-0.6.9.tar.gz
web{0}packages{0}8f{0}1a{0}6969{0}black-2018.6.9.tar.gz
web{0}pypi
web{0}pypi{0}bandersnatch
web{0}pypi{0}bandersnatch{0}json
web{0}pypi{0}black
web{0}pypi{0}black{0}json
web{0}simple
web{0}simple{0}bandersnatch
web{0}simple{0}bandersnatch{0}index.html
web{0}simple{0}black
web{0}simple{0}black{0}index.html""".format(os.sep)
    fm = FakeMirror("_mirror_base_test")
    assert expected_mirror_layout == find(str(fm.mirror_base), True)
    fm.clean_up()


@pytest.mark.asyncio
async def test_delete_unowned_files(caplog: pytest.LogCaptureFixture) -> None:
    executor = ThreadPoolExecutor(max_workers=2)
    fm = FakeMirror("_test_delete_files")
    storage_backend = _make_fs_storage(fm.mirror_base)
    # Leave out black-2018.6.9.tar.gz so it gets deleted
    all_pkgs = [
        fm.mirror_base / "web/packages/8f/1a/1aa0/black-2019.6.9.tar.gz",
        fm.mirror_base / "web/packages/8f/1a/6969/bandersnatch-0.6.9.tar.gz",
    ]
    with caplog.at_level(logging.INFO):
        await delete_unowned_files(
            storage_backend, fm.mirror_base, executor, all_pkgs, True
        )
        await delete_unowned_files(
            storage_backend, fm.mirror_base, executor, all_pkgs, False
        )
    assert "Deleting 1 unowned files" in caplog.text
    deleted_path = fm.mirror_base / "web/packages/8f/1a/6969/black-2018.6.9.tar.gz"
    assert not deleted_path.exists()
    fm.clean_up()


@pytest.mark.asyncio
async def test_delete_unowned_files_keeps_hash_collisions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = _make_fs_storage(tmp_path)
    packages = tmp_path / "web" / "packages"
    owned = packages / "aa" / "bb" / "release-1.0.tar.gz"
    unowned = packages / "cc" / "dd" / owned.name
    for path, data in ((owned, b"referenced release"), (unowned, b"unowned release")):
        path.parent.mkdir(parents=True)
        path.write_bytes(data)
    monkeypatch.setattr(bandersnatch.verify, "_path_key", lambda _: 42, raising=False)

    with ThreadPoolExecutor(max_workers=1) as executor:
        await delete_unowned_files(storage, tmp_path, executor, [owned], False)

    assert owned.read_bytes() == b"referenced release"
    assert unowned.read_bytes() == b"unowned release"


def test_file_index_supports_legacy_sqlite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sqlite3, "sqlite_version_info", (3, 7, 15))
    owned = tmp_path / "owned"
    unowned = tmp_path / "unowned"

    with bandersnatch.verify._file_index([owned]) as index:
        assert index.record_unowned([owned, unowned, unowned]) == 1
        row = index.connection.execute("SELECT rowid FROM unowned").fetchone()
        assert row == (1,)
        assert list(index.unowned()) == [str(unowned)]


@pytest.mark.asyncio
async def test_delete_unowned_files_incomplete_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = _make_fs_storage(tmp_path)
    attempted = mock.Mock()

    def interrupted_scan(packages_path: PATH_TYPES) -> Iterator[Path]:
        for i in range(600):
            yield tmp_path / str(i)
        raise OSError("interrupted listing")

    monkeypatch.setattr(storage, "iter_package_files", interrupted_scan)
    monkeypatch.setattr(storage, "delete_package_file", attempted)
    with ThreadPoolExecutor(max_workers=1) as executor:
        with pytest.raises(OSError, match="interrupted listing"):
            await delete_unowned_files(storage, tmp_path, executor, [], False)
    attempted.assert_not_called()


@pytest.mark.asyncio
async def test_delete_unowned_files_attempts_all_unowned_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = _make_fs_storage(tmp_path)
    owned = tmp_path / "owned"
    orphans = [tmp_path / f"{i:03d}" for i in range(600)]
    stored = [owned, *orphans, orphans[1]]
    monkeypatch.setattr(storage, "iter_package_files", lambda _: iter(stored))
    attempted: list[Path] = []
    loop = asyncio.get_running_loop()
    submit = loop.run_in_executor
    pending: set[asyncio.Future] = set()
    peak = 0

    def track_pending(*args: Any) -> asyncio.Future:
        nonlocal peak
        future = submit(*args)
        pending.add(future)
        future.add_done_callback(pending.discard)
        peak = max(peak, len(pending))
        return future

    monkeypatch.setattr(loop, "run_in_executor", track_pending)

    def delete(path: Path) -> None:
        attempted.append(path)
        if path == orphans[0]:
            raise PermissionError("in use")

    monkeypatch.setattr(storage, "delete_package_file", delete)
    with ThreadPoolExecutor(max_workers=1) as executor:
        with pytest.raises(PermissionError, match="in use"):
            await delete_unowned_files(storage, tmp_path, executor, [owned], False)
    assert sorted(attempted) == orphans
    assert peak < len(orphans)


@pytest.mark.asyncio
async def test_delete_unowned_files_with_tempdir_in_mirror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = _make_fs_storage(tmp_path)
    packages = tmp_path / "web" / "packages"
    scratch = packages / "scratch"
    scratch.mkdir(parents=True)
    orphan = scratch / "old file"
    orphan.touch()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    delete = mock.Mock()
    monkeypatch.setattr(storage, "delete_package_file", delete)

    with ThreadPoolExecutor(max_workers=1) as executor:
        await delete_unowned_files(storage, tmp_path, executor, [], False)
    delete.assert_called_once_with(orphan)


@pytest.mark.asyncio
async def test_verify_joins_consumers_on_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _verify_mirror_config(tmp_path, verifiers="2")
    storage = _make_fs_storage(tmp_path)
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def verify_package(
        master: Master, config: Any, storage: Any, name: str, *args: Any, **kwargs: Any
    ) -> None:
        if name == "broken":
            await started.wait()
            raise ValueError("broken metadata")
        started.set()
        try:
            await asyncio.Future()
        finally:
            stopped.set()

    monkeypatch.setattr(bandersnatch.verify, "verify", verify_package)
    with pytest.raises(ValueError, match="broken metadata"):
        await verify_producer(
            mock.Mock(), config, storage, [], tmp_path, ["broken", "slow"], mock.Mock()
        )
    assert stopped.is_set()


@pytest.mark.asyncio
async def test_get_latest_json(tmp_path: Path) -> None:
    json_path = tmp_path / "web" / "json" / "bandersnatch"
    metadata = {"info": {"name": "bandersnatch"}, "releases": {}}
    master = Master("https://unittest.org")
    with mock.patch.object(
        master, "get_package_metadata", return_value=metadata
    ) as fetch:
        await get_latest_json(master, json_path, _make_fs_storage(tmp_path))
    fetch.assert_awaited_once_with("bandersnatch", serial=None)
    assert json.loads(json_path.read_text()) == metadata
    # Match Mirror.save_json_metadata formatting.
    assert json_path.read_text() == json.dumps(metadata, indent=4, sort_keys=True)


@pytest.mark.asyncio
async def test_get_latest_json_without_serial_header(
    tmp_path: Path, master: Master, package_json: dict[str, Any]
) -> None:
    # Static mirrors (e.g. the bundled nginx configs) send no X-PYPI-LAST-SERIAL.
    session: Any = master.session
    fake_response = session.get("https://pypi.example.com/pypi/x/json")
    fake_response.headers = {}
    session.get.side_effect = lambda *args, **kwargs: fake_response
    json_path = tmp_path / "web" / "json" / "bandersnatch"

    await get_latest_json(master, json_path, _make_fs_storage(tmp_path))

    assert json.loads(json_path.read_text()) == package_json


@pytest.mark.asyncio
async def test_get_latest_json_writes_in_executor(tmp_path: Path) -> None:
    json_path = tmp_path / "web" / "json" / "bandersnatch"
    metadata = {"info": {"name": "bandersnatch"}, "releases": {}}
    master = Master("https://unittest.org")
    storage = _make_fs_storage(tmp_path)
    loop_thread = threading.get_ident()
    write_threads: list[int] = []
    rewrite = storage.rewrite

    def recording_rewrite(*args: Any, **kwargs: Any) -> Any:
        write_threads.append(threading.get_ident())
        return rewrite(*args, **kwargs)

    with (
        ThreadPoolExecutor(max_workers=1) as executor,
        mock.patch.object(storage, "rewrite", recording_rewrite),
        mock.patch.object(master, "get_package_metadata", return_value=metadata),
    ):
        await get_latest_json(master, json_path, storage, executor)

    assert len(write_threads) == 1
    assert write_threads[0] != loop_thread
    assert json.loads(json_path.read_text()) == metadata


@pytest.mark.asyncio
async def test_metadata_verify(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeArgs:
        delete = True
        dry_run = True
        workers = 2

    fa = FakeArgs()
    fc = FakeConfig()
    monkeypatch.setattr(bandersnatch.verify, "verify_producer", do_nothing_stats)
    monkeypatch.setattr(bandersnatch.verify, "delete_unowned_files", do_nothing)
    monkeypatch.setattr(Path, "iterdir", some_paths)
    await metadata_verify(fc, fa)  # type: ignore


@pytest.mark.asyncio
async def test_get_latest_json_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FakeArgs:
        delete = True
        dry_run = False
        json_update = True
        workers = 2

    fa = FakeArgs()
    fc = FakeConfig()
    storage_backend = _make_fs_storage(tmp_path)

    master = Master(fc.get("mirror", "master"))
    get_package_metadata_timeout = AsyncMock(side_effect=ServerTimeoutError)
    monkeypatch.setattr(master, "get_package_metadata", get_package_metadata_timeout)

    jsonpath = tmp_path / "web" / "json"
    jsonpath.mkdir(parents=True)
    jsonfile = jsonpath / "bandersnatch"
    jsonfile.write_text('{"info": {"name": "bandersnatch"}, "releases": {}}')
    all_package_files: list[Path] = []

    await verify(
        master, fc, storage_backend, "bandersnatch", tmp_path, all_package_files, fa  # type: ignore
    )
    get_package_metadata_timeout.assert_awaited_once_with("bandersnatch", serial=None)
    assert jsonfile.read_text() == '{"info": {"name": "bandersnatch"}, "releases": {}}'
    assert not all_package_files


@pytest.mark.asyncio
@pytest.mark.parametrize("delete", [True, False])
async def test_get_latest_json_404(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, delete: bool
) -> None:
    class FakeArgs:
        delete = True
        dry_run = False
        json_update = True
        workers = 2

    fa = FakeArgs()
    fa.delete = delete
    fc = FakeConfig()
    storage_backend = _make_fs_storage(tmp_path)

    master = Master(fc.get("mirror", "master"))
    get_package_metadata_404 = AsyncMock(side_effect=PackageNotFound("bandersnatch"))
    monkeypatch.setattr(master, "get_package_metadata", get_package_metadata_404)

    jsonpath = tmp_path / "web" / "json"
    jsonpath.mkdir(parents=True)
    jsonfile = jsonpath / "bandersnatch"
    jsonfile.write_text('{"info": {"name": "bandersnatch"}, "releases": {}}')
    all_package_files: list[Path] = []

    await verify(
        master, fc, storage_backend, "bandersnatch", tmp_path, all_package_files, fa  # type: ignore # noqa: E501
    )
    assert jsonfile.exists() == (not delete)
    assert not all_package_files


@pytest.mark.asyncio
async def test_verify_url_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FakeArgs:
        delete = True
        dry_run = False
        json_update = False
        workers = 2

    fa = FakeArgs()
    fc = FakeConfig()
    storage_backend = _make_fs_storage(tmp_path)

    master = Master(fc.get("mirror", "master"))

    jsonpath = tmp_path / "web" / "json"
    jsonpath.mkdir(parents=True, exist_ok=True)
    jsonfile = jsonpath / "bandersnatch"
    with jsonfile.open("w") as f:
        f.write(
            '{"releases":{"1.0":["url":"https://unittests.org/packages/a0/a0/a0a0/package-1.0.0.exe"}]}}'  # noqa: E501
        )
    all_package_files: list[Path] = []

    await verify(master, fc, storage_backend, "bandersnatch", tmp_path, all_package_files, fa)  # type: ignore # noqa: E501
    assert jsonfile.exists()
    assert not all_package_files


@pytest.mark.asyncio
async def test_verify_files_default_missing(tmp_path: Path) -> None:
    """verify_files yields a FileSpec when the file does not exist."""
    import datetime

    storage_backend = _make_fs_storage(tmp_path)
    spec = FileSpec(
        path=tmp_path / "missing.whl",
        url="https://example.com/missing.whl",
        filename="missing.whl",
        size=100,
        digests={"sha256": "abc123"},
        upload_time=datetime.datetime(2024, 1, 1, tzinfo=datetime.UTC),
    )
    bad = [s async for s in storage_backend.verify_files([spec])]
    assert bad == [spec]


@pytest.mark.asyncio
async def test_verify_files_default_valid(tmp_path: Path) -> None:
    """verify_files does not yield a spec whose digest matches the stored file."""
    import datetime
    import hashlib

    content = b"hello bandersnatch"
    f = tmp_path / "pkg.whl"
    f.write_bytes(content)
    sha256 = hashlib.sha256(content).hexdigest()

    storage_backend = _make_fs_storage(tmp_path)
    spec = FileSpec(
        path=f,
        url="https://example.com/pkg.whl",
        filename="pkg.whl",
        size=len(content),
        digests={"sha256": sha256},
        upload_time=datetime.datetime(2024, 1, 1, tzinfo=datetime.UTC),
    )
    bad = [s async for s in storage_backend.verify_files([spec])]
    assert bad == []


@pytest.mark.asyncio
async def test_verify_files_default_corrupt(tmp_path: Path) -> None:
    """verify_files yields a spec when the stored digest does not match."""
    import datetime

    f = tmp_path / "pkg.whl"
    f.write_bytes(b"corrupted content")

    storage_backend = _make_fs_storage(tmp_path)
    spec = FileSpec(
        path=f,
        url="https://example.com/pkg.whl",
        filename="pkg.whl",
        size=len(b"corrupted content"),
        digests={"sha256": "deadbeef" * 8},
        upload_time=datetime.datetime(2024, 1, 1, tzinfo=datetime.UTC),
    )
    bad = [s async for s in storage_backend.verify_files([spec])]
    assert bad == [spec]


@pytest.mark.asyncio
async def test_verify_files_stat_mode(tmp_path: Path) -> None:
    """With compare-method=stat, a matching upload_time skips the hash check."""
    import datetime

    f = tmp_path / "pkg.whl"
    f.write_bytes(b"data")

    cfg = configparser.ConfigParser()
    cfg.read_dict({
        "mirror": {
            "storage-backend": "filesystem",
            "directory": str(tmp_path),
            "workers": "2",
            "compare-method": "stat",
            "digest_name": "sha256",
        }
    })
    storage_backend = FilesystemStorage(config=cfg)

    # Set the upload time on disk to match what the spec says.
    upload_time = datetime.datetime(2024, 6, 1, tzinfo=datetime.UTC)
    storage_backend.set_upload_time(f, upload_time)

    spec = FileSpec(
        path=f,
        url="https://example.com/pkg.whl",
        filename="pkg.whl",
        size=4,
        digests={"sha256": "wrong_hash_should_not_be_checked"},
        upload_time=upload_time,
    )
    bad = [s async for s in storage_backend.verify_files([spec])]
    assert bad == []


def test_iter_package_files(tmp_path: Path) -> None:
    """iter_package_files yields real files without any keep_file concepts."""
    packages = tmp_path / "web" / "packages"
    (packages / "8f" / "1a").mkdir(parents=True)
    f1 = packages / "8f" / "1a" / "pkg-1.0.whl"
    f2 = packages / "8f" / "1a" / "pkg-2.0.whl"
    f1.write_bytes(b"a")
    f2.write_bytes(b"b")

    storage_backend = _make_fs_storage(tmp_path)
    found = set(storage_backend.iter_package_files(packages))
    assert found == {f1, f2}


def _pkg_json(
    filename: str, url: str, sha256: str, size: int | None, name: str = "mypackage"
) -> str:
    """Minimal PyPI-style JSON for a single-file package."""
    return json.dumps({
        "info": {"name": name},
        "releases": {
            "1.0": [{
                "filename": filename,
                "url": url,
                "size": size,
                "digests": {"sha256": sha256},
                "upload_time_iso_8601": "2024-01-01T00:00:00Z",
            }]
        },
    })


@pytest.mark.asyncio
async def test_verify_skips_invalid_metadata(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """verify() skips JSON that parses but lacks required PyPI metadata."""
    jsonpath = tmp_path / "web" / "json"
    jsonpath.mkdir(parents=True)
    (jsonpath / "badpackage").write_text(json.dumps({"releases": {}}))

    class FakeArgs:
        dry_run = False
        json_update = False
        delete = False
        workers = 1

    fc = FakeConfig()
    storage_backend = _make_fs_storage(tmp_path)
    master = Master(fc.get("mirror", "master"))
    all_files: list[PATH_TYPES] = []

    with caplog.at_level("ERROR"):
        await verify(
            master,
            fc,  # type: ignore[arg-type]
            storage_backend,
            "badpackage",
            tmp_path,
            all_files,
            FakeArgs(),  # type: ignore[arg-type]
        )

    assert all_files == []
    assert "into a Package" in caplog.text


@pytest.mark.asyncio
async def test_verify_skips_malformed_json(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """verify() skips JSON files that fail to parse."""
    jsonpath = tmp_path / "web" / "json"
    jsonpath.mkdir(parents=True)
    (jsonpath / "badpackage").write_text("{not valid json")

    class FakeArgs:
        dry_run = False
        json_update = False
        delete = False
        workers = 1

    fc = FakeConfig()
    storage_backend = _make_fs_storage(tmp_path)
    master = Master(fc.get("mirror", "master"))
    all_files: list[PATH_TYPES] = []

    with caplog.at_level("ERROR"):
        await verify(
            master,
            fc,  # type: ignore[arg-type]
            storage_backend,
            "badpackage",
            tmp_path,
            all_files,
            FakeArgs(),  # type: ignore[arg-type]
        )

    assert all_files == []
    assert "metadata:" in caplog.text
    assert "into a Package" not in caplog.text


@pytest.mark.asyncio
async def test_verify_dry_run_logs_but_does_not_fetch(tmp_path: Path) -> None:
    """verify() logs [DRY RUN] and never calls fetch_and_store when dry_run=True."""
    content = b"wheel content"
    import hashlib

    sha256 = hashlib.sha256(content).hexdigest()
    url = "https://files.pythonhosted.org/packages/aa/bb/cc/mypackage-1.0.whl"

    jsonpath = tmp_path / "web" / "json"
    jsonpath.mkdir(parents=True)
    (jsonpath / "mypackage").write_text(
        _pkg_json("mypackage-1.0.whl", url, sha256, len(content))
    )

    class FakeArgs:
        dry_run = True
        json_update = True
        delete = False
        workers = 1

    fc = FakeConfig()
    storage_backend = _make_fs_storage(tmp_path)
    master = Master(fc.get("mirror", "master"))
    all_files: list[PATH_TYPES] = []

    with (
        mock.patch.object(master, "get_package_metadata") as metadata_fetch,
        mock.patch("bandersnatch.verify.fetch_and_store") as mock_fetch,
    ):
        await verify(master, fc, storage_backend, "mypackage", tmp_path, all_files, FakeArgs())  # type: ignore

    metadata_fetch.assert_not_called()
    mock_fetch.assert_not_called()
    assert len(all_files) == 1  # spec was registered


@pytest.mark.asyncio
async def test_verify_remediates_missing_file(tmp_path: Path) -> None:
    """verify() calls fetch_and_store for a file that verify_files reports as bad."""
    import hashlib

    content = b"wheel content"
    sha256 = hashlib.sha256(content).hexdigest()
    url = "https://files.pythonhosted.org/packages/aa/bb/cc/mypackage-1.0.whl"

    jsonpath = tmp_path / "web" / "json"
    jsonpath.mkdir(parents=True)
    (jsonpath / "mypackage").write_text(
        _pkg_json("mypackage-1.0.whl", url, sha256, len(content))
    )

    class FakeArgs:
        dry_run = False
        json_update = False
        delete = False
        workers = 1

    fc = FakeConfig()
    storage_backend = _make_fs_storage(tmp_path)
    master = Master(fc.get("mirror", "master"))

    async def _noop_fetch(*args: Any, **kwargs: Any) -> None:
        pass

    all_files: list[PATH_TYPES] = []
    with mock.patch(
        "bandersnatch.verify.fetch_and_store", side_effect=_noop_fetch
    ) as mock_fetch:
        await verify(master, fc, storage_backend, "mypackage", tmp_path, all_files, FakeArgs())  # type: ignore

    mock_fetch.assert_called_once()
    assert len(all_files) == 1


@pytest.mark.asyncio
async def test_verify_skips_release_url_outside_mirror(tmp_path: Path) -> None:
    """verify() never fetches to a path that leaves the mirror packages dir."""
    url = "https://files.pythonhosted.org/packages/../../../escaped.whl"

    jsonpath = tmp_path / "web" / "json"
    jsonpath.mkdir(parents=True)
    (jsonpath / "mypackage").write_text(_pkg_json("escaped.whl", url, "00", 1))

    class FakeArgs:
        dry_run = False
        json_update = False
        delete = False
        workers = 1

    fc = FakeConfig()
    storage_backend = _make_fs_storage(tmp_path)
    master = Master(fc.get("mirror", "master"))

    all_files: list[PATH_TYPES] = []
    with mock.patch("bandersnatch.verify.fetch_and_store") as mock_fetch:
        await verify(master, fc, storage_backend, "mypackage", tmp_path, all_files, FakeArgs())  # type: ignore

    mock_fetch.assert_not_called()
    assert all_files == []


@pytest.mark.asyncio
async def test_verify_remediates_missing_core_metadata(tmp_path: Path) -> None:
    """verify() backfills PEP 658/714 core metadata files advertised in JSON."""
    import hashlib

    content = b"wheel content"
    sha256 = hashlib.sha256(content).hexdigest()
    metadata_sha256 = hashlib.sha256(b"Metadata-Version: 2.4").hexdigest()
    url = "https://files.pythonhosted.org/packages/aa/bb/cc/mypackage-1.0.whl"

    # Release file is already mirrored + current; its .metadata file is missing
    artifact = tmp_path / "web" / convert_url_to_path(url)
    artifact.parent.mkdir(parents=True)
    artifact.write_bytes(content)

    pkg_json = json.loads(_pkg_json("mypackage-1.0.whl", url, sha256, len(content)))
    pkg_json["releases"]["1.0"][0]["core-metadata"] = {"sha256": metadata_sha256}
    jsonpath = tmp_path / "web" / "json"
    jsonpath.mkdir(parents=True)
    (jsonpath / "mypackage").write_text(json.dumps(pkg_json))

    class FakeArgs:
        dry_run = False
        json_update = False
        delete = False
        workers = 1

    fc = FakeConfig()
    storage_backend = _make_fs_storage(tmp_path)
    master = Master(fc.get("mirror", "master"))
    all_files: list[PATH_TYPES] = []

    with mock.patch(
        "bandersnatch.verify.fetch_and_store", return_value=0
    ) as mock_fetch:
        await verify(master, fc, storage_backend, "mypackage", tmp_path, all_files, FakeArgs())  # type: ignore

    # Only the missing metadata file needed fetching + checksum verification
    mock_fetch.assert_called_once()
    assert mock_fetch.call_args[0][2] == f"{url}.metadata"
    assert mock_fetch.call_args[0][4] == metadata_sha256
    assert mock_fetch.call_args.kwargs["digest_name"] == "sha256"
    # Both files are owned by the mirror so --delete keeps them
    assert len(all_files) == 2
    assert all_files[1] == artifact.with_name(f"{artifact.name}.metadata")


@pytest.mark.asyncio
async def test_verify_defers_fetch_exception(tmp_path: Path) -> None:
    """When fetch_and_store raises, the error is logged and deferred to on_error."""
    import hashlib

    content = b"data"
    sha256 = hashlib.sha256(content).hexdigest()
    url = "https://files.pythonhosted.org/packages/aa/bb/cc/mypackage-1.0.whl"

    jsonpath = tmp_path / "web" / "json"
    jsonpath.mkdir(parents=True)
    (jsonpath / "mypackage").write_text(
        _pkg_json("mypackage-1.0.whl", url, sha256, len(content))
    )

    class FakeArgs:
        dry_run = False
        json_update = False
        delete = False
        workers = 1

    fc = FakeConfig()
    storage_backend = _make_fs_storage(tmp_path)
    master = Master(fc.get("mirror", "master"))

    async def _failing_fetch(*args: Any, **kwargs: Any) -> None:
        raise ValueError("download failed")

    with mock.patch("bandersnatch.verify.fetch_and_store", side_effect=_failing_fetch):
        with mock.patch("bandersnatch.verify.on_error") as mock_on_error:
            await verify(master, fc, storage_backend, "mypackage", tmp_path, [], FakeArgs())  # type: ignore

    mock_on_error.assert_called_once()
    call_exc = mock_on_error.call_args[0][1]
    assert isinstance(call_exc, ValueError)


# ---------------------------------------------------------------------------
# storage.py base-class coverage
# ---------------------------------------------------------------------------


def test_stamp_file_metadata_calls_set_upload_time_and_set_hash(tmp_path: Path) -> None:
    """The base stamp_file_metadata calls set_upload_time then set_hash."""
    import datetime
    import hashlib

    storage_backend = _make_fs_storage(tmp_path)
    f = tmp_path / "pkg.whl"
    f.write_bytes(b"content")

    upload_time = datetime.datetime(2024, 1, 1, tzinfo=datetime.UTC)
    sha256 = hashlib.sha256(b"content").hexdigest()

    with mock.patch.object(storage_backend, "set_upload_time") as mock_upload:
        with mock.patch.object(storage_backend, "set_hash") as mock_hash:
            storage_backend.stamp_file_metadata(f, sha256, upload_time)

    mock_upload.assert_called_once_with(f, upload_time)
    mock_hash.assert_called_once_with(f, sha256, "sha256")


def test_iter_package_files_nonexistent_path(tmp_path: Path) -> None:
    """iter_package_files returns nothing when packages_path does not exist."""
    storage_backend = _make_fs_storage(tmp_path)
    result = list(storage_backend.iter_package_files(tmp_path / "does_not_exist"))
    assert result == []


@pytest.mark.asyncio
async def test_verify_files_stat_mode_mismatch(tmp_path: Path) -> None:
    """With compare-method=stat, a file whose upload time does not match is flagged."""
    import datetime

    f = tmp_path / "pkg.whl"
    f.write_bytes(b"data")

    cfg = configparser.ConfigParser()
    cfg.read_dict({
        "mirror": {
            "storage-backend": "filesystem",
            "directory": str(tmp_path),
            "workers": "2",
            "compare-method": "stat",
            "digest_name": "sha256",
            "stop-on-error": "false",
        }
    })
    storage_backend = FilesystemStorage(config=cfg)

    wrong_time = datetime.datetime(2020, 1, 1, tzinfo=datetime.UTC)
    spec = FileSpec(
        path=f,
        url="https://example.com/pkg.whl",
        filename="pkg.whl",
        size=len(b"data"),
        digests={"sha256": "dontcare"},
        upload_time=wrong_time,
    )
    bad = [s async for s in storage_backend.verify_files([spec])]
    assert bad == [spec]


# ---------------------------------------------------------------------------
# filesystem.py coverage — empty-parent cleanup after delete
# ---------------------------------------------------------------------------


def test_delete_package_file_removes_empty_parent(tmp_path: Path) -> None:
    """delete_package_file removes the parent directory when it becomes empty."""
    pkg_dir = tmp_path / "packages" / "aa" / "bb"
    pkg_dir.mkdir(parents=True)
    pkg_file = pkg_dir / "pkg-1.0.whl"
    pkg_file.write_bytes(b"x")

    storage_backend = _make_fs_storage(tmp_path)
    storage_backend.delete_package_file(pkg_file)

    assert not pkg_file.exists()
    assert not pkg_dir.exists()


def test_parse_release_file_size() -> None:
    assert _parse_release_file_size({"filename": "a.whl", "size": 1024}, "pkg") == 1024
    assert _parse_release_file_size({"filename": "a.whl"}, "pkg") is None
    assert _parse_release_file_size({"filename": "a.whl", "size": "bad"}, "pkg") is None
    assert _parse_release_file_size({"filename": "a.whl", "size": -5}, "pkg") is None


def test_download_stats_addition() -> None:
    left = DownloadStats(file_count=1, total_bytes=100, unknown_size_count=1)
    right = DownloadStats(file_count=2, total_bytes=250, unknown_size_count=0)
    total = left + right
    assert total == DownloadStats(file_count=3, total_bytes=350, unknown_size_count=1)


def test_log_download_summary(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.INFO):
        log_download_summary(DownloadStats(), dry_run=True)
    assert "[DRY RUN] No files would be downloaded" in caplog.text

    caplog.clear()
    with caplog.at_level(logging.INFO):
        log_download_summary(
            DownloadStats(file_count=2, total_bytes=2048),
            dry_run=True,
        )
    assert "Would download 2 files" in caplog.text
    assert "~2 KiB" in caplog.text
    assert "unknown sizes" not in caplog.text

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        log_download_summary(
            DownloadStats(
                file_count=1,
                total_bytes=0,
                unknown_size_count=1,
            ),
            dry_run=True,
        )

    assert "unknown sizes in metadata" in caplog.text


def test_log_download_summary_live_run(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.INFO):
        log_download_summary(
            DownloadStats(file_count=2, total_bytes=2048),
            dry_run=False,
        )

    assert "[DRY RUN]" not in caplog.text
    assert "Downloaded 2 files (2 KiB)" in caplog.text


@pytest.mark.asyncio
async def test_verify_dry_run_accumulates_download_stats(tmp_path: Path) -> None:
    """verify() adds missing release files to stats when dry_run=True."""
    import hashlib

    content = b"wheel content"
    sha256 = hashlib.sha256(content).hexdigest()
    url = "https://files.pythonhosted.org/packages/aa/bb/cc/mypackage-1.0.whl"

    jsonpath = tmp_path / "web" / "json"
    jsonpath.mkdir(parents=True)
    (jsonpath / "mypackage").write_text(
        _pkg_json("mypackage-1.0.whl", url, sha256, len(content))
    )

    class FakeArgs:
        dry_run = True
        json_update = False
        delete = False
        workers = 1

    fc = FakeConfig()
    storage_backend = _make_fs_storage(tmp_path)
    master = Master(fc.get("mirror", "master"))
    stats = DownloadStats()

    await verify(
        master,
        fc,  # type: ignore[arg-type]
        storage_backend,
        "mypackage",
        tmp_path,
        [],
        FakeArgs(),  # type: ignore[arg-type]
        stats=stats,
    )

    assert stats == DownloadStats(
        file_count=1, total_bytes=len(content), unknown_size_count=0
    )


@pytest.mark.asyncio
async def test_verify_dry_run_unknown_size_in_stats(tmp_path: Path) -> None:
    """Release files missing size metadata are skipped."""
    import hashlib

    sha256 = hashlib.sha256(b"wheel content").hexdigest()
    url = "https://files.pythonhosted.org/packages/aa/bb/cc/mypackage-1.0.whl"

    jsonpath = tmp_path / "web" / "json"
    jsonpath.mkdir(parents=True)
    (jsonpath / "mypackage").write_text(
        _pkg_json("mypackage-1.0.whl", url, sha256, None)
    )

    class FakeArgs:
        dry_run = True
        json_update = False
        delete = False
        workers = 1

    fc = FakeConfig()
    storage_backend = _make_fs_storage(tmp_path)
    master = Master(fc.get("mirror", "master"))
    stats = DownloadStats()

    await verify(
        master,
        fc,  # type: ignore[arg-type]
        storage_backend,
        "mypackage",
        tmp_path,
        [],
        FakeArgs(),  # type: ignore[arg-type]
        stats=stats,
    )

    assert stats == DownloadStats()


@pytest.mark.asyncio
async def test_verify_skips_invalid_release_file_size(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """verify() skips release files whose size metadata is not a valid integer."""
    jsonpath = tmp_path / "web" / "json"
    jsonpath.mkdir(parents=True)
    (jsonpath / "mypackage").write_text(
        json.dumps({
            "info": {"name": "mypackage"},
            "releases": {
                "1.0": [{
                    "filename": "mypackage-1.0.whl",
                    "url": (
                        "https://files.pythonhosted.org/packages/aa/bb/cc/"
                        "mypackage-1.0.whl"
                    ),
                    "size": "not-a-number",
                    "digests": {"sha256": "abc"},
                    "upload_time_iso_8601": "2024-01-01T00:00:00Z",
                }]
            },
        })
    )

    class FakeArgs:
        dry_run = True
        json_update = False
        delete = False
        workers = 1

    fc = FakeConfig()
    storage_backend = _make_fs_storage(tmp_path)
    master = Master(fc.get("mirror", "master"))
    all_files: list[PATH_TYPES] = []
    stats = DownloadStats()

    with caplog.at_level(logging.ERROR):
        await verify(
            master,
            fc,  # type: ignore[arg-type]
            storage_backend,
            "mypackage",
            tmp_path,
            all_files,
            FakeArgs(),  # type: ignore[arg-type]
            stats=stats,
        )

    release_file = tmp_path / "web/packages/aa/bb/cc/mypackage-1.0.whl"
    assert all_files == [
        release_file,
        release_file.with_name("mypackage-1.0.whl.metadata"),
    ]
    assert stats == DownloadStats()
    assert "Invalid size" in caplog.text


@pytest.mark.asyncio
async def test_verify_producer_merges_dry_run_download_stats(
    tmp_path: Path,
) -> None:
    """verify_producer() merges per-consumer dry-run stats across verifiers."""
    import hashlib

    fc = _verify_mirror_config(tmp_path, verifiers="2")
    storage_backend = FilesystemStorage(config=fc)
    master = Master("https://unittest.org")

    jsonpath = tmp_path / "web" / "json"
    jsonpath.mkdir(parents=True)
    packages = (
        ("pkgone", 1000),
        ("pkgtwo", 2500),
    )
    for name, size in packages:
        url = f"https://files.pythonhosted.org/packages/aa/bb/{name}.whl"
        sha256 = hashlib.sha256(b"content").hexdigest()
        (jsonpath / name).write_text(_pkg_json(f"{name}.whl", url, sha256, size))

    stats = await verify_producer(
        master,
        fc,
        storage_backend,
        [],
        tmp_path,
        [name for name, _ in packages],
        VerifyArgs(),  # type: ignore[arg-type]
        None,
    )

    assert stats == DownloadStats(file_count=2, total_bytes=3500, unknown_size_count=0)


@pytest.mark.asyncio
async def test_verify_producer_returns_empty_stats_without_dry_run(
    tmp_path: Path,
) -> None:
    fc = _verify_mirror_config(tmp_path)
    storage_backend = FilesystemStorage(config=fc)

    class LiveRunArgs:
        dry_run = False
        json_update = False
        delete = False
        workers = 1

    stats = await verify_producer(
        Master("https://unittest.org"),
        fc,
        storage_backend,
        [],
        tmp_path,
        [],
        LiveRunArgs(),  # type: ignore[arg-type]
        None,
    )

    assert stats == DownloadStats()


@pytest.mark.asyncio
async def test_verify_producer_dry_run_no_downloads_when_files_valid(
    tmp_path: Path,
) -> None:
    """verify_producer() reports zero downloads when all expected files exist."""
    import hashlib

    content = b"wheel content"
    sha256 = hashlib.sha256(content).hexdigest()
    url = "https://files.pythonhosted.org/packages/aa/bb/cc/mypackage-1.0.whl"
    artifact = tmp_path / "web" / convert_url_to_path(url)
    artifact.parent.mkdir(parents=True)
    artifact.write_bytes(content)

    jsonpath = tmp_path / "web" / "json"
    jsonpath.mkdir(parents=True)
    (jsonpath / "mypackage").write_text(
        _pkg_json("mypackage-1.0.whl", url, sha256, len(content))
    )

    fc = _verify_mirror_config(tmp_path)
    storage_backend = FilesystemStorage(config=fc)

    stats = await verify_producer(
        Master("https://unittest.org"),
        fc,
        storage_backend,
        [],
        tmp_path,
        ["mypackage"],
        VerifyArgs(),  # type: ignore[arg-type]
        None,
    )

    assert stats == DownloadStats()


@pytest.mark.asyncio
async def test_verify_records_stats_when_not_dry_run(tmp_path: Path) -> None:
    import hashlib

    content = b"wheel content"
    sha256 = hashlib.sha256(content).hexdigest()
    url = "https://files.pythonhosted.org/packages/aa/bb/cc/mypackage-1.0.whl"

    jsonpath = tmp_path / "web" / "json"
    jsonpath.mkdir(parents=True)
    (jsonpath / "mypackage").write_text(
        _pkg_json("mypackage-1.0.whl", url, sha256, len(content))
    )

    class LiveRunArgs:
        dry_run = False
        json_update = False
        delete = False
        workers = 1

    fc = FakeConfig()
    storage_backend = _make_fs_storage(tmp_path)
    master = Master(fc.get("mirror", "master"))
    stats = DownloadStats()

    with mock.patch("bandersnatch.verify.fetch_and_store", return_value=len(content)):
        await verify(
            master,
            fc,  # type: ignore[arg-type]
            storage_backend,
            "mypackage",
            tmp_path,
            [],
            LiveRunArgs(),  # type: ignore[arg-type]
            stats=stats,
        )

    assert stats == DownloadStats(
        file_count=1,
        total_bytes=len(content),
        unknown_size_count=0,
    )


@pytest.mark.asyncio
async def test_metadata_verify_dry_run_logs_download_summary(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """metadata_verify() logs the dry-run download summary after verify_producer()."""
    import hashlib

    content = b"wheel content"
    sha256 = hashlib.sha256(content).hexdigest()
    url = "https://files.pythonhosted.org/packages/aa/bb/cc/mypackage-1.0.whl"

    jsonpath = tmp_path / "web" / "json"
    jsonpath.mkdir(parents=True)
    (jsonpath / "mypackage").write_text(
        _pkg_json("mypackage-1.0.whl", url, sha256, len(content))
    )

    cfg = _verify_mirror_config(tmp_path)

    class Args:
        dry_run = True
        delete = False
        json_update = False
        workers = 1

    with caplog.at_level(logging.INFO):
        assert await metadata_verify(cfg, Args()) == 0  # type: ignore[arg-type]

    assert "Would download 1 files (~" in caplog.text


@pytest.mark.asyncio
async def test_metadata_verify_dry_run_no_downloads_when_files_valid(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """metadata_verify() logs zero-download summary when mirror is complete."""
    import hashlib

    content = b"wheel content"
    sha256 = hashlib.sha256(content).hexdigest()
    url = "https://files.pythonhosted.org/packages/aa/bb/cc/mypackage-1.0.whl"
    artifact = tmp_path / "web" / convert_url_to_path(url)
    artifact.parent.mkdir(parents=True)
    artifact.write_bytes(content)

    jsonpath = tmp_path / "web" / "json"
    jsonpath.mkdir(parents=True)
    (jsonpath / "mypackage").write_text(
        _pkg_json("mypackage-1.0.whl", url, sha256, len(content))
    )

    class Args:
        dry_run = True
        delete = False
        json_update = False
        workers = 1

    with caplog.at_level(logging.INFO):
        assert (
            await metadata_verify(_verify_mirror_config(tmp_path), Args())  # type: ignore[arg-type]
        ) == 0

    assert "[DRY RUN] No files would be downloaded" in caplog.text


@pytest.mark.asyncio
async def test_metadata_verify_live_run_logs_download_summary(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """metadata_verify() logs the live-run download summary after verify_producer()."""
    import hashlib

    content = b"wheel content"
    sha256 = hashlib.sha256(content).hexdigest()
    url = "https://files.pythonhosted.org/packages/aa/bb/cc/mypackage-1.0.whl"

    jsonpath = tmp_path / "web" / "json"
    jsonpath.mkdir(parents=True)
    (jsonpath / "mypackage").write_text(
        _pkg_json("mypackage-1.0.whl", url, sha256, len(content))
    )

    cfg = _verify_mirror_config(tmp_path)

    class Args:
        dry_run = False
        delete = False
        json_update = False
        workers = 1

    with caplog.at_level(logging.INFO):
        with mock.patch(
            "bandersnatch.verify.fetch_and_store", return_value=len(content)
        ):
            assert await metadata_verify(cfg, Args()) == 0  # type: ignore[arg-type]

    assert "Downloaded 1 files (" in caplog.text
    assert "[DRY RUN]" not in caplog.text


@pytest.mark.asyncio
async def test_load_package_applies_project_filter_plugins(tmp_path: Path) -> None:
    """load_package() skips packages excluded by project filter plugins."""
    jsonpath = tmp_path / "web" / "json"
    jsonpath.mkdir(parents=True)
    for filename, pkg_name in (
        ("blocked-pkg", "blocked-pkg"),
        ("allowed-pkg", "allowed-pkg"),
        ("secretpkg", "SecretPkg"),
    ):
        (jsonpath / filename).write_text(
            json.dumps({
                "info": {"name": pkg_name, "version": "1.0"},
                "releases": {},
            })
        )

    storage = _make_fs_storage(tmp_path)
    master = Master("https://unittest.org")

    class UpdateArgs:
        dry_run = False
        json_update = True
        delete = False

    try:
        mock_config("""\
[plugins]
enabled =
    blocklist_project
    regex_project

[blocklist]
packages =
    blocked-pkg

[filter_regex]
packages =
    ^Secret.*
""")
        with mock.patch(
            "bandersnatch.verify.get_latest_json", new_callable=AsyncMock
        ) as mock_get_latest:
            assert (
                await load_package(
                    master,
                    storage,
                    "blocked-pkg",
                    tmp_path,
                    UpdateArgs(),  # type: ignore[arg-type]
                )
                is None
            )
            mock_get_latest.assert_not_awaited()

            # Regex matching the raw metadata name filters after loading JSON
            assert (
                await load_package(
                    master,
                    storage,
                    "secretpkg",
                    tmp_path,
                    VerifyArgs(),  # type: ignore[arg-type]
                )
                is None
            )

            pkg = await load_package(
                master,
                storage,
                "allowed-pkg",
                tmp_path,
                VerifyArgs(),  # type: ignore[arg-type]
            )
            assert pkg is not None
            assert pkg.name == "allowed-pkg"

        mock_config("""\
[plugins]
enabled =
    allowlist_project

[allowlist]
packages =
    allowed-pkg
""")
        assert (
            await load_package(
                master,
                storage,
                "blocked-pkg",
                tmp_path,
                VerifyArgs(),  # type: ignore[arg-type]
            )
            is None
        )
        allowed = await load_package(
            master,
            storage,
            "allowed-pkg",
            tmp_path,
            VerifyArgs(),  # type: ignore[arg-type]
        )
        assert allowed is not None
        assert allowed.name == "allowed-pkg"
    finally:
        mock_config("")


@pytest.mark.asyncio
async def test_load_package_applies_metadata_filter_plugins(tmp_path: Path) -> None:
    """load_package() skips packages excluded by metadata filter plugins."""
    import hashlib

    jsonpath = tmp_path / "web" / "json"
    jsonpath.mkdir(parents=True)
    sha256 = hashlib.sha256(b"data").hexdigest()
    (jsonpath / "smallpkg").write_text(
        _pkg_json(
            "smallpkg-1.0.whl",
            "https://files.pythonhosted.org/packages/aa/bb/smallpkg-1.0.whl",
            sha256,
            50,
        )
    )
    (jsonpath / "bigpkg").write_text(
        _pkg_json(
            "bigpkg-1.0.whl",
            "https://files.pythonhosted.org/packages/aa/bb/bigpkg-1.0.whl",
            sha256,
            500,
        )
    )

    storage = _make_fs_storage(tmp_path)
    master = Master("https://unittest.org")

    try:
        mock_config("""\
[plugins]
enabled =
    size_project_metadata

[size_project_metadata]
max_package_size = 100B
""")
        assert (
            await load_package(
                master,
                storage,
                "bigpkg",
                tmp_path,
                VerifyArgs(),  # type: ignore[arg-type]
            )
            is None
        )
        small = await load_package(
            master,
            storage,
            "smallpkg",
            tmp_path,
            VerifyArgs(),  # type: ignore[arg-type]
        )
        assert small is not None
    finally:
        mock_config("")


@pytest.mark.asyncio
async def test_verify_producer_applies_all_filters_and_loads_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """verify_producer() enforces project/file filters and initializes filters once."""
    import hashlib

    from bandersnatch_filter_plugins import filename_name

    monkeypatch.setattr(filename_name.ExcludePlatformFilter, "_patterns", [])
    monkeypatch.setattr(filename_name.ExcludePlatformFilter, "_python_patterns", [])
    monkeypatch.setattr(filename_name.ExcludePlatformFilter, "_packagetypes", [])
    monkeypatch.setattr(
        filename_name.ExcludePlatformFilter, "_architectures_excluded", []
    )

    sha256 = hashlib.sha256(b"wheel").hexdigest()
    jsonpath = tmp_path / "web" / "json"
    jsonpath.mkdir(parents=True)

    (jsonpath / "blocked-pkg").write_text(
        json.dumps({
            "info": {"name": "blocked-pkg", "version": "1.0"},
            "releases": {
                "1.0": [{
                    "filename": "blocked_pkg-1.0-py3-none-any.whl",
                    "url": (
                        "https://files.pythonhosted.org/packages/aa/bb/"
                        "blocked_pkg-1.0-py3-none-any.whl"
                    ),
                    "size": 100,
                    "digests": {"sha256": sha256},
                    "upload_time_iso_8601": "2024-01-01T00:00:00Z",
                }]
            },
        })
    )
    (jsonpath / "kept-pkg").write_text(
        json.dumps({
            "info": {"name": "kept-pkg", "version": "1.0"},
            "releases": {
                "1.0": [
                    {
                        "filename": "kept_pkg-1.0-cp312-cp312-win_amd64.whl",
                        "url": (
                            "https://files.pythonhosted.org/packages/cc/dd/"
                            "kept_pkg-1.0-cp312-cp312-win_amd64.whl"
                        ),
                        "size": 200,
                        "digests": {"sha256": sha256},
                        "upload_time_iso_8601": "2024-01-01T00:00:00Z",
                    },
                    {
                        "filename": "kept_pkg-1.0-cp312-cp312-manylinux_2_17_x86_64.whl",
                        "url": (
                            "https://files.pythonhosted.org/packages/ee/ff/"
                            "kept_pkg-1.0-cp312-cp312-manylinux_2_17_x86_64.whl"
                        ),
                        "size": 150,
                        "digests": {"sha256": sha256},
                        "upload_time_iso_8601": "2024-01-01T00:00:00Z",
                    },
                ]
            },
        })
    )

    cfg = _verify_mirror_config(tmp_path)
    storage = FilesystemStorage(config=cfg)
    owned_files: list[PATH_TYPES] = []

    try:
        mock_config("""\
[plugins]
enabled =
    blocklist_project
    exclude_platform

[blocklist]
packages =
    blocked-pkg
platforms =
    windows
""")
        with mock.patch(
            "bandersnatch.verify.LoadedFilters", wraps=LoadedFilters
        ) as spy_filters:
            stats = await verify_producer(
                Master("https://unittest.org"),
                cfg,
                storage,
                owned_files,
                tmp_path,
                ["blocked-pkg", "kept-pkg"],
                VerifyArgs(),  # type: ignore[arg-type]
                None,
            )

        assert spy_filters.call_count == 1
        assert stats == DownloadStats(file_count=1, total_bytes=150)
        assert (
            [Path(p).name for p in owned_files]
            == ["kept_pkg-1.0-cp312-cp312-manylinux_2_17_x86_64.whl"]
        )
    finally:
        mock_config("")


@pytest.mark.asyncio
async def test_metadata_verify_delete_removes_filtered_project_files(
    tmp_path: Path,
) -> None:
    """metadata_verify --delete removes release files of projects excluded by filters."""
    import hashlib

    content = b"wheel content"
    sha256 = hashlib.sha256(content).hexdigest()
    blocked_url = (
        "https://files.pythonhosted.org/packages/aa/bb/blocked_pkg-1.0-py3-none-any.whl"
    )
    kept_url = (
        "https://files.pythonhosted.org/packages/cc/dd/kept_pkg-1.0-py3-none-any.whl"
    )

    blocked_artifact = tmp_path / "web" / convert_url_to_path(blocked_url)
    blocked_artifact.parent.mkdir(parents=True)
    blocked_artifact.write_bytes(content)

    kept_artifact = tmp_path / "web" / convert_url_to_path(kept_url)
    kept_artifact.parent.mkdir(parents=True)
    kept_artifact.write_bytes(content)

    jsonpath = tmp_path / "web" / "json"
    jsonpath.mkdir(parents=True)
    (jsonpath / "blocked-pkg").write_text(
        _pkg_json(
            "blocked_pkg-1.0-py3-none-any.whl",
            blocked_url,
            sha256,
            len(content),
            name="blocked-pkg",
        )
    )
    (jsonpath / "kept-pkg").write_text(
        _pkg_json(
            "kept_pkg-1.0-py3-none-any.whl",
            kept_url,
            sha256,
            len(content),
            name="kept-pkg",
        )
    )

    cfg = _verify_mirror_config(tmp_path)

    class DeleteArgs:
        dry_run = False
        delete = True
        json_update = False
        workers = 1

    try:
        mock_config("""\
[plugins]
enabled =
    blocklist_project

[blocklist]
packages =
    blocked-pkg
""")
        assert await metadata_verify(cfg, DeleteArgs()) == 0  # type: ignore[arg-type]
        assert not blocked_artifact.exists()
        assert kept_artifact.exists()
    finally:
        mock_config("")


@pytest.mark.asyncio
@pytest.mark.parametrize("verifiers", ["0", "-1"])
async def test_metadata_verify_rejects_no_verifiers(
    tmp_path: Path, verifiers: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Without any verifiers, every file would look unowned."""
    import hashlib

    url = "https://files.pythonhosted.org/packages/aa/bb/mypackage-1.0.whl"
    artifact = tmp_path / "web" / convert_url_to_path(url)
    artifact.parent.mkdir(parents=True)
    content = b"wheel content"
    artifact.write_bytes(content)

    jsonpath = tmp_path / "web" / "json"
    jsonpath.mkdir()
    (jsonpath / "mypackage").write_text(
        _pkg_json(artifact.name, url, hashlib.sha256(content).hexdigest(), len(content))
    )
    args = VerifyArgs()
    args.dry_run = False
    args.delete = True
    config = _verify_mirror_config(tmp_path, verifiers=verifiers)

    result = await metadata_verify(config, args)  # type: ignore[arg-type]

    assert artifact.exists()
    assert result == 2
    assert "verifiers" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("broken", ["truncated", "no info"])
async def test_metadata_verify_delete_keeps_files_with_unreadable_metadata(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, broken: str, dry_run: bool
) -> None:
    """metadata_verify --delete deletes nothing if it can't tell what is unowned."""
    import hashlib

    content = b"wheel content"
    sha256 = hashlib.sha256(content).hexdigest()
    jsonpath = tmp_path / "web" / "json"
    jsonpath.mkdir(parents=True)
    artifacts = []
    for name in ("broken", "good"):
        url = f"https://files.pythonhosted.org/packages/aa/bb/{name}-1.0.whl"
        artifact = tmp_path / "web" / convert_url_to_path(url)
        artifact.parent.mkdir(parents=True, exist_ok=True)
        artifact.write_bytes(content)
        artifacts.append(artifact)
        (jsonpath / name).write_text(
            _pkg_json(f"{name}-1.0.whl", url, sha256, len(content), name=name)
        )

    broken_json = jsonpath / "broken"
    metadata = json.loads(broken_json.read_text())
    if broken == "truncated":
        broken_json.write_text(broken_json.read_text()[:-20])
    else:
        del metadata["info"]
        broken_json.write_text(json.dumps(metadata))

    args = VerifyArgs()
    args.dry_run = dry_run
    args.delete = True

    with caplog.at_level(logging.INFO):
        assert await metadata_verify(_verify_mirror_config(tmp_path), args) == 1  # type: ignore[arg-type]

    assert all(artifact.exists() for artifact in artifacts)
    assert "cannot be read: broken." in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [False, True])
async def test_metadata_verify_only_temporary_json(
    tmp_path: Path, dry_run: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """An interrupted write alone is no evidence of which files are unowned."""
    jsonpath = tmp_path / "web" / "json"
    jsonpath.mkdir(parents=True)
    (jsonpath / ".mypackage.x1y2z3").write_text('{"info":')
    artifact = tmp_path / "web" / "packages" / "aa" / "bb" / "mypackage-1.0.whl"
    artifact.parent.mkdir(parents=True)
    artifact.write_bytes(b"wheel content")

    args = VerifyArgs()
    args.delete = True
    args.dry_run = dry_run
    result = await metadata_verify(_verify_mirror_config(tmp_path), args)  # type: ignore[arg-type]

    assert artifact.exists()
    assert result == 3
    assert "No JSON metadata files found" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [None, "unknown"])
async def test_metadata_verify_delete_removes_only_unowned_files(
    tmp_path: Path, size: Any
) -> None:
    """A file without a valid size is kept, a partial temporary JSON is ignored."""
    url = "https://files.pythonhosted.org/packages/aa/bb/mypackage-1.0.whl"
    artifact = tmp_path / "web" / convert_url_to_path(url)
    core_metadata = artifact.with_name(f"{artifact.name}.metadata")
    unowned = artifact.with_name("unowned-1.0.whl")
    artifact.parent.mkdir(parents=True)
    for path in (artifact, core_metadata, unowned):
        path.write_bytes(b"content")

    jsonpath = tmp_path / "web" / "json"
    jsonpath.mkdir(parents=True)
    package_json = _pkg_json(artifact.name, url, "abc", size)
    (jsonpath / "mypackage").write_text(package_json)
    # Left behind by FilesystemStorage.rewrite() when a write fails
    (jsonpath / ".mypackage.x1y2z3").write_text(package_json[:20])

    args = VerifyArgs()
    args.dry_run = False
    args.delete = True

    assert await metadata_verify(_verify_mirror_config(tmp_path), args) == 0  # type: ignore[arg-type]

    assert artifact.exists()
    assert core_metadata.exists()
    assert not unowned.exists()


@pytest.mark.asyncio
async def test_verify_filters_by_metadata_info_name_not_normalized_filename(
    tmp_path: Path,
) -> None:
    """Project filters match metadata info.name (like mirror), not the normalized
    JSON filename, so verify --delete never deletes files that mirror keeps."""
    import hashlib

    content = b"wheel content"
    sha256 = hashlib.sha256(content).hexdigest()
    underscore_url = (
        "https://files.pythonhosted.org/packages/aa/bb/foo_nightly-1.0-py3-none-any.whl"
    )
    hyphen_url = (
        "https://files.pythonhosted.org/packages/cc/dd/bar_nightly-1.0-py3-none-any.whl"
    )

    underscore_artifact = tmp_path / "web" / convert_url_to_path(underscore_url)
    underscore_artifact.parent.mkdir(parents=True)
    underscore_artifact.write_bytes(content)

    hyphen_artifact = tmp_path / "web" / convert_url_to_path(hyphen_url)
    hyphen_artifact.parent.mkdir(parents=True)
    hyphen_artifact.write_bytes(content)

    jsonpath = tmp_path / "web" / "json"
    jsonpath.mkdir(parents=True)
    # Normalized filename is "foo-nightly", but PyPI metadata info.name is "foo_nightly"
    (jsonpath / "foo-nightly").write_text(
        _pkg_json(
            "foo_nightly-1.0-py3-none-any.whl",
            underscore_url,
            sha256,
            len(content),
            name="foo_nightly",
        )
    )
    # Both normalized filename and metadata info.name are "bar-nightly"
    (jsonpath / "bar-nightly").write_text(
        _pkg_json(
            "bar_nightly-1.0-py3-none-any.whl",
            hyphen_url,
            sha256,
            len(content),
            name="bar-nightly",
        )
    )

    cfg = _verify_mirror_config(tmp_path)

    class DeleteArgs:
        dry_run = False
        delete = True
        json_update = False
        workers = 1

    try:
        mock_config("""\
[plugins]
enabled =
    regex_project

[filter_regex]
packages =
    .+-nightly$
""")
        assert await metadata_verify(cfg, DeleteArgs()) == 0  # type: ignore[arg-type]
        # mirror keeps foo_nightly because ".+-nightly$" does not match "foo_nightly"
        assert underscore_artifact.exists()
        # bar-nightly matches ".+-nightly$" and is excluded/removed
        assert not hyphen_artifact.exists()
    finally:
        mock_config("")


@pytest.mark.asyncio
@pytest.mark.parametrize("corrupt", [b'{"info"', b'{"info": "\xff\xfe"}'])
async def test_load_package_json_update_repairs_corrupt_json_with_project_filter(
    tmp_path: Path, corrupt: bytes
) -> None:
    """Reading the saved name for project filters must not stop --json-update from
    replacing saved JSON that is truncated or not valid UTF-8."""
    json_path = tmp_path / "web" / "json" / "foo"
    json_path.parent.mkdir(parents=True)
    json_path.write_bytes(corrupt)

    class UpdateArgs:
        dry_run = False
        json_update = True
        delete = False

    master = Master("https://unittest.org")
    try:
        mock_config("""\
[plugins]
enabled =
    blocklist_project

[blocklist]
packages =
    blocked-pkg
""")
        with mock.patch.object(
            master,
            "get_package_metadata",
            AsyncMock(return_value={"info": {"name": "foo"}, "releases": {}}),
        ):
            pkg = await load_package(
                master,
                _make_fs_storage(tmp_path),
                "foo",
                tmp_path,
                UpdateArgs(),  # type: ignore[arg-type]
            )
        assert pkg is not None
        assert pkg.name == "foo"
    finally:
        mock_config("")


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_on_error", [False, True])
async def test_load_package_logs_failed_json_update(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, stop_on_error: bool
) -> None:
    """A ValueError, such as an untrusted TLS certificate, must not be ignored."""
    json_path = tmp_path / "web" / "json" / "foo"
    json_path.parent.mkdir(parents=True)
    json_path.write_text('{"info": {"name": "foo"}, "releases": {}}')

    class UpdateArgs:
        dry_run = False
        json_update = True
        delete = False

    master = Master("https://unittest.org")
    with mock.patch.object(
        master, "get_package_metadata", AsyncMock(side_effect=ValueError("broken foo"))
    ):
        with pytest.raises(SystemExit) if stop_on_error else nullcontext():
            pkg = await load_package(
                master,
                _make_fs_storage(tmp_path),
                "foo",
                tmp_path,
                UpdateArgs(),  # type: ignore[arg-type]
                stop_on_error=stop_on_error,
            )
            assert pkg is not None  # from the saved JSON

    assert "Error syncing package: foo" in caplog.text
    assert "ValueError: broken foo" in caplog.text


if __name__ == "__main__":
    pytest.main(sys.argv)
