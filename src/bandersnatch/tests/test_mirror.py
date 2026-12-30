import datetime
import errno
import json
import os.path
import sys
import time
import unittest.mock as mock
from collections.abc import Awaitable, Callable, Iterator, Mapping
from os import sep
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, NoReturn

import pytest
from freezegun import freeze_time
from packaging.requirements import Requirement
from pytest_mock import MockerFixture

from bandersnatch import utils
from bandersnatch.configuration import BandersnatchConfig, Singleton
from bandersnatch.errors import PackageNotFound
from bandersnatch.master import Master
from bandersnatch.mirror import (
    BandersnatchMirror,
    _is_file_name_too_long,
    fetch_and_store,
)
from bandersnatch.mirror import mirror as mirror_cmd
from bandersnatch.package import Package
from bandersnatch.simple import SimpleFormats
from bandersnatch.tests.test_simple_fixtures import SIXTYNINE_METADATA
from bandersnatch.utils import make_time_stamp

EXPECTED_REL_HREFS = (
    '<a href="../../packages/2.7/f/foo/foo.whl#sha256=e3b0c44298fc1c149afbf4c8996fb924'
    + '27ae41e4649b934ca495991b7852b855">foo.whl</a><br/>\n'
    '    <a href="../../packages/any/f/foo/foo.zip#sha256=e3b0c44298fc1c149afbf4c8996f'
    + 'b92427ae41e4649b934ca495991b7852b855">foo.zip</a><br/>'
)


class JsonDict(dict):
    """Class to fake the object returned from requests lib in master.get()"""

    def json(self) -> "JsonDict":
        return self

    def iter_content(*args: Any, **kwargs: Any) -> Iterator[bytes]:
        yield b"abcdefg69"


# master.get() returned data needs to have a .json() method and iter_content
FAKE_RELEASE_DATA = JsonDict({
    "info": {"name": "foo", "version": "0.1"},
    "last_serial": 654_321,
    "releases": {
        "0.1": [{
            "url": "https://pypi.example.com/packages/any/f/foo/foo.zip",
            "filename": "foo.zip",
            "digests": {
                "md5": "ebdad75ed9a852bbfd9be4c18bf76d00",
                "sha256": (
                    "746e6da7eda8b75af9acbdd29808473df08a00362981f0949023e387da1a4734"
                ),
            },
            "md5_digest": "ebdad75ed9a852bbfd9be4c18bf76d00",
            "packagetype": "sdist",
            "size": 1234,
            "upload_time_iso_8601": "2000-01-01T01:23:45.123456Z",
        }]
    },
})


def touch_files(paths: list[Path]) -> None:
    for path in paths:
        if not path.parent.exists():
            path.parent.mkdir(parents=True)
        with path.open("wb") as pfp:
            pfp.close()


@pytest.mark.parametrize("workers", [11, 0, -1])
@pytest.mark.asyncio
async def test_limit_workers(workers: int, tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        BandersnatchMirror(tmp_path, mock.Mock(), workers=workers)


@pytest.mark.asyncio
async def test_mirror_accepts_one_worker(tmp_path: Path) -> None:
    mirror = BandersnatchMirror(tmp_path, mock.Mock(), workers=1)
    assert mirror.workers == 1


@pytest.mark.asyncio
async def test_mirror_loads_serial(tmpdir: Path) -> None:
    with open(str(tmpdir / "generation"), "w") as generation:
        generation.write("5")
    with open(str(tmpdir / "status"), "w") as status:
        status.write("1234")
    m = BandersnatchMirror(tmpdir, mock.Mock())
    assert m.synced_serial == 1234


@pytest.mark.asyncio
async def test_mirror_recovers_from_inconsistent_serial(tmpdir: Path) -> None:
    with open(str(tmpdir / "generation"), "w") as generation:
        generation.write("")
    with open(str(tmpdir / "status"), "w") as status:
        status.write("1234")
    m = BandersnatchMirror(tmpdir, mock.Mock())
    assert m.synced_serial == 0


@pytest.mark.asyncio
async def test_mirror_generation_3_resets_status_files(tmpdir: Path) -> None:
    with open(str(tmpdir / "generation"), "w") as generation:
        generation.write("2")
    with open(str(tmpdir / "status"), "w") as status:
        status.write("1234")
    with open(str(tmpdir / "todo"), "w") as status:
        status.write("asdf")

    m = BandersnatchMirror(tmpdir, mock.Mock())
    assert m.synced_serial == 0
    assert not os.path.exists(str(tmpdir / "todo"))
    assert not os.path.exists(str(tmpdir / "status"))
    assert open(str(tmpdir / "generation")).read() == "5"


@pytest.mark.asyncio
async def test_mirror_generation_4_resets_status_files(tmpdir: Path) -> None:
    with open(str(tmpdir / "generation"), "w") as generation:
        generation.write("4")
    with open(str(tmpdir / "status"), "w") as status:
        status.write("1234")
    with open(str(tmpdir / "todo"), "w") as status:
        status.write("asdf")

    m = BandersnatchMirror(tmpdir, mock.Mock())
    assert m.synced_serial == 0
    assert not os.path.exists(str(tmpdir / "todo"))
    assert not os.path.exists(str(tmpdir / "status"))
    assert open(str(tmpdir / "generation")).read() == "5"


@pytest.mark.asyncio
async def test_mirror_filter_packages_match(tmpdir: Path) -> None:
    """
    Packages that exist in the blocklist should be removed from the list of
    packages to sync.
    """
    test_configuration = """\
[plugins]
enabled =
    blocklist_project
[blocklist]
packages =
    example1
"""
    Singleton._instances = {}
    test_conf = Path("test.conf")
    test_conf.write_text(test_configuration)
    BandersnatchConfig(config_file=test_conf)
    m = BandersnatchMirror(tmpdir, mock.Mock())
    m.packages_to_sync = {"example1": "", "example2": ""}
    m._filter_packages()
    assert "example1" not in m.packages_to_sync.keys()


@pytest.mark.asyncio
async def test_mirror_filter_packages_nomatch_package_with_spec(tmpdir: Path) -> None:
    """
    Package lines with a PEP440 spec on them should not be filtered from the
    list of packages.
    """
    test_configuration = """\
[plugins]
enable =
    blocklist_project
[blocklist]
packages =
    example3>2.0.0
"""
    Singleton._instances = {}
    test_conf = Path("test.conf")
    test_conf.write_text(test_configuration)
    BandersnatchConfig(config_file=test_conf)
    m = BandersnatchMirror(tmpdir, mock.Mock())
    m.packages_to_sync = {"example1": "", "example3": ""}
    m._filter_packages()
    assert "example3" in m.packages_to_sync.keys()


@pytest.mark.asyncio
async def test_mirror_removes_empty_todo_list(tmpdir: Path) -> None:
    with open(str(tmpdir / "generation"), "w") as generation:
        generation.write("3")
    with open(str(tmpdir / "status"), "w") as status:
        status.write("1234")
    with open(str(tmpdir / "todo"), "w") as status:
        status.write("")
    BandersnatchMirror(tmpdir, mock.Mock())
    assert not os.path.exists(str(tmpdir / "todo"))


@pytest.mark.asyncio
async def test_mirror_removes_broken_todo_list(tmpdir: Path) -> None:
    with open(str(tmpdir / "generation"), "w") as generation:
        generation.write("3")
    with open(str(tmpdir / "status"), "w") as status:
        status.write("1234")
    with open(str(tmpdir / "todo"), "w") as status:
        status.write("foo")
    BandersnatchMirror(tmpdir, mock.Mock())
    assert not os.path.exists(str(tmpdir / "todo"))


@pytest.mark.asyncio
async def test_mirror_removes_old_status_and_todo_inits_generation(
    tmpdir: Path,
) -> None:
    with open(str(tmpdir / "status"), "w") as status:
        status.write("1234")
    with open(str(tmpdir / "todo"), "w") as status:
        status.write("foo")
    BandersnatchMirror(tmpdir, mock.Mock())
    assert not os.path.exists(str(tmpdir / "todo"))
    assert not os.path.exists(str(tmpdir / "status"))
    assert open(str(tmpdir / "generation")).read().strip() == "5"


@pytest.mark.asyncio
async def test_mirror_with_same_homedir_needs_lock(
    mirror: BandersnatchMirror, tmpdir: Path
) -> None:
    try:
        BandersnatchMirror(mirror.homedir, mirror.master)
    except RuntimeError:
        pass
    BandersnatchMirror(mirror.homedir / "test", mirror.master)


@pytest.mark.asyncio
async def test_mirror_empty_master_gets_index(mirror: BandersnatchMirror) -> None:
    mirror.master.all_packages = mock.AsyncMock(return_value={})  # type: ignore
    await mirror.synchronize()

    assert """\
last-modified
local-stats
local-stats{0}days
packages
simple
simple{0}index.html
simple{0}index.v1_html
simple{0}index.v1_json""".format(sep) == utils.find(mirror.webdir)
    assert open("web{0}simple{0}index.html".format(sep)).read() == """\
<!DOCTYPE html>
<html>
  <head>
    <meta name="pypi:repository-version" content="1.0">
    <title>Simple Index</title>
  </head>
  <body>
  </body>
</html>"""
    assert open("status").read() == "0"


@pytest.mark.asyncio
async def test_mirror_empty_resume_from_todo_list(mirror: BandersnatchMirror) -> None:
    with open("todo", "w") as todo:
        todo.write("20\nfoobar 1")

    await mirror.synchronize()

    expected = """\
.lock
generation
status
web
web{0}last-modified
web{0}local-stats
web{0}local-stats{0}days
web{0}packages
web{0}packages{0}2.7
web{0}packages{0}2.7{0}f
web{0}packages{0}2.7{0}f{0}foo
web{0}packages{0}2.7{0}f{0}foo{0}foo.whl
web{0}packages{0}any
web{0}packages{0}any{0}f
web{0}packages{0}any{0}f{0}foo
web{0}packages{0}any{0}f{0}foo{0}foo.zip
web{0}simple
web{0}simple{0}foobar
web{0}simple{0}foobar{0}index.html
web{0}simple{0}foobar{0}index.v1_html
web{0}simple{0}foobar{0}index.v1_json
web{0}simple{0}index.html
web{0}simple{0}index.v1_html
web{0}simple{0}index.v1_json""".format(sep)
    # filelock >=3.29.5 keeps Unix lock files after release (filelock PR #577);
    # Windows still best-effort removes the lock file on release
    if sys.platform == "win32":  # pragma: no cover
        expected = expected.replace(".lock\n", "")
    assert expected == utils.find(mirror.homedir)

    assert open("web{0}simple{0}index.html".format(sep)).read() == """\
<!DOCTYPE html>
<html>
  <head>
    <meta name="pypi:repository-version" content="1.0">
    <title>Simple Index</title>
  </head>
  <body>
    <a href="foobar/">foobar</a><br/>
  </body>
</html>"""
    assert open("status").read() == "20"


@pytest.mark.asyncio
async def test_mirror_sync_package_skip_index(mirror: BandersnatchMirror) -> None:
    mirror.master.all_packages = mock.AsyncMock(return_value={"foo": 1})  # type: ignore
    mirror.json_save = True
    # Recall bootstrap so we have the json dirs
    mirror._bootstrap()
    await mirror.synchronize(sync_simple_index=False)

    assert """\
json{0}foo
last-modified
packages{0}2.7{0}f{0}foo{0}foo.whl
packages{0}any{0}f{0}foo{0}foo.zip
pypi{0}foo{0}json
simple{0}foo{0}index.html
simple{0}foo{0}index.v1_html
simple{0}foo{0}index.v1_json""".format(sep) == utils.find(mirror.webdir, dirs=False)
    assert open("status", "rb").read() == b"1"


@pytest.mark.asyncio
async def test_mirror_sync_package(mirror: BandersnatchMirror) -> None:
    mirror.master.all_packages = mock.AsyncMock(return_value={"foo": 1})  # type: ignore
    mirror.json_save = True
    # Recall bootstrap so we have the json dirs
    mirror._bootstrap()
    await mirror.synchronize()

    assert """\
json{0}foo
last-modified
packages{0}2.7{0}f{0}foo{0}foo.whl
packages{0}any{0}f{0}foo{0}foo.zip
pypi{0}foo{0}json
simple{0}foo{0}index.html
simple{0}foo{0}index.v1_html
simple{0}foo{0}index.v1_json
simple{0}index.html
simple{0}index.v1_html
simple{0}index.v1_json""".format(sep) == utils.find(mirror.webdir, dirs=False)
    assert open("web{0}simple{0}index.html".format(sep)).read() == """\
<!DOCTYPE html>
<html>
  <head>
    <meta name="pypi:repository-version" content="1.0">
    <title>Simple Index</title>
  </head>
  <body>
    <a href="foo/">foo</a><br/>
  </body>
</html>"""
    assert open("status", "rb").read() == b"1"


@pytest.mark.asyncio
async def test_mirror_sync_package_error_no_early_exit(
    mirror: BandersnatchMirror,
) -> None:
    mirror.master.all_packages = mock.AsyncMock(return_value={"foo": 1})  # type: ignore
    mirror.errors = True
    changed_packages = await mirror.synchronize()

    expected = """\
.lock
generation
todo
web{0}packages{0}2.7{0}f{0}foo{0}foo.whl
web{0}packages{0}any{0}f{0}foo{0}foo.zip
web{0}simple{0}foo{0}index.html
web{0}simple{0}foo{0}index.v1_html
web{0}simple{0}foo{0}index.v1_json
web{0}simple{0}index.html
web{0}simple{0}index.v1_html
web{0}simple{0}index.v1_json""".format(sep)
    # filelock >=3.29.5 keeps Unix lock files after release (filelock PR #577);
    # Windows still best-effort removes the lock file on release
    if sys.platform == "win32":  # pragma: no cover
        expected = expected.replace(".lock\n", "")
    assert expected == utils.find(mirror.homedir, dirs=False)
    assert open("web{0}simple{0}index.html".format(sep)).read() == """\
<!DOCTYPE html>
<html>
  <head>
    <meta name="pypi:repository-version" content="1.0">
    <title>Simple Index</title>
  </head>
  <body>
    <a href="foo/">foo</a><br/>
  </body>
</html>"""

    assert open("todo").read() == "1\n"

    # Check the returned dict is accurate
    expected_dict = {
        "foo": {
            "web{0}packages{0}2.7{0}f{0}foo{0}foo.whl".format(sep),
            "web{0}packages{0}any{0}f{0}foo{0}foo.zip".format(sep),
        }
    }
    assert changed_packages == expected_dict


# TODO: Fix - Raises SystemExit but pytest does not like asyncio tasks
@pytest.mark.asyncio
async def mirror_sync_package_error_early_exit(mirror: BandersnatchMirror) -> None:
    mirror.master.all_packages = mock.AsyncMock(return_value={"foo": 1})  # type: ignore

    with Path("web/simple/index.html").open("wb") as index:
        index.write(b"old index")
    mirror.errors = True
    mirror.stop_on_error = True
    with pytest.raises(SystemExit):
        await mirror.synchronize()

    expected = """\
generation
todo
web{0}packages{0}any{0}f{0}foo{0}foo.zip
web{0}simple{0}foo{0}index.html
web{0}simple{0}index.html""".format(sep)
    # filelock 3.25.1+ deletes lock file on release on all platforms
    assert expected == utils.find(mirror.homedir, dirs=False)
    assert open("web{0}simple{0}index.html".format(sep)).read() == "old index"
    assert open("todo").read() == "1\n"


@pytest.mark.asyncio
async def test_mirror_sync_package_with_hash(
    mirror_hash_index: BandersnatchMirror,
) -> None:
    mirror_hash_index.master.all_packages = mock.AsyncMock(  # type: ignore
        return_value={"foo": 1}
    )
    await mirror_hash_index.synchronize()

    assert """\
last-modified
packages{0}2.7{0}f{0}foo{0}foo.whl
packages{0}any{0}f{0}foo{0}foo.zip
simple{0}f{0}foo{0}index.html
simple{0}f{0}foo{0}index.v1_html
simple{0}f{0}foo{0}index.v1_json
simple{0}index.html
simple{0}index.v1_html
simple{0}index.v1_json""".format(sep) == utils.find(
        mirror_hash_index.webdir, dirs=False
    )
    assert open("web{0}simple{0}index.html".format(sep)).read() == """\
<!DOCTYPE html>
<html>
  <head>
    <meta name="pypi:repository-version" content="1.0">
    <title>Simple Index</title>
  </head>
  <body>
    <a href="foo/">foo</a><br/>
  </body>
</html>"""
    assert open("status").read() == "1"


@pytest.mark.asyncio
async def test_mirror_sync_package_download_mirror(
    mirror: BandersnatchMirror,
) -> None:
    mirror.master.all_packages = mock.AsyncMock(return_value={"foo": 1})  # type: ignore
    mirror.json_save = True
    # Recall bootstrap so we have the json dirs
    mirror._bootstrap()
    # This download mirror URL works, forcing not to fallback
    mirror.download_mirror = "https://pypi-mirror.example.com/pypi"
    mirror.download_mirror_no_fallback = True
    await mirror.synchronize()

    assert """\
json{0}foo
last-modified
packages{0}2.7{0}f{0}foo{0}foo.whl
packages{0}any{0}f{0}foo{0}foo.zip
pypi{0}foo{0}json
simple{0}foo{0}index.html
simple{0}foo{0}index.v1_html
simple{0}foo{0}index.v1_json
simple{0}index.html
simple{0}index.v1_html
simple{0}index.v1_json""".format(sep) == utils.find(mirror.webdir, dirs=False)
    assert open("web{0}simple{0}index.html".format(sep)).read() == """\
<!DOCTYPE html>
<html>
  <head>
    <meta name="pypi:repository-version" content="1.0">
    <title>Simple Index</title>
  </head>
  <body>
    <a href="foo/">foo</a><br/>
  </body>
</html>"""
    assert open("status", "rb").read() == b"1"


@pytest.mark.parametrize("no_fallback", [False, True])
@pytest.mark.parametrize(
    "download_mirror",
    ["https://pypi-mirror.example.com", "https://pypi-mirror.example.com/"],
)
def test_populate_download_urls_download_mirror(
    mirror: BandersnatchMirror, download_mirror: str, no_fallback: bool
) -> None:
    mirror.download_mirror = download_mirror
    mirror.download_mirror_no_fallback = no_fallback
    path = "/packages/any/f/foo/foo.zip"
    release_url = f"https://files.pythonhosted.org{path}"

    expected = [f"https://pypi-mirror.example.com{path}"]
    if not no_fallback:
        expected.append(release_url)
    assert mirror.populate_download_urls({"url": release_url}) == (path, expected)


@pytest.mark.asyncio
async def test_mirror_sync_package_download_mirror_fallback(
    mirror: BandersnatchMirror,
) -> None:
    mirror.master.all_packages = mock.AsyncMock(return_value={"foo": 1})  # type: ignore
    mirror.json_save = True
    # Recall bootstrap so we have the json dirs
    mirror._bootstrap()
    # This download mirror URL does not work, should fallback to normal logic
    mirror.download_mirror = "https://not-working.example.com/pypi"
    await mirror.synchronize()

    assert """\
json{0}foo
last-modified
packages{0}2.7{0}f{0}foo{0}foo.whl
packages{0}any{0}f{0}foo{0}foo.zip
pypi{0}foo{0}json
simple{0}foo{0}index.html
simple{0}foo{0}index.v1_html
simple{0}foo{0}index.v1_json
simple{0}index.html
simple{0}index.v1_html
simple{0}index.v1_json""".format(sep) == utils.find(mirror.webdir, dirs=False)
    assert open("web{0}simple{0}index.html".format(sep)).read() == """\
<!DOCTYPE html>
<html>
  <head>
    <meta name="pypi:repository-version" content="1.0">
    <title>Simple Index</title>
  </head>
  <body>
    <a href="foo/">foo</a><br/>
  </body>
</html>"""


@pytest.mark.asyncio
async def test_mirror_sync_package_download_mirror_fails(
    mirror: BandersnatchMirror,
) -> None:
    mirror.master.all_packages = mock.AsyncMock(return_value={"foo": 1})  # type: ignore
    mirror.json_save = True
    # Recall bootstrap so we have the json dirs
    mirror._bootstrap()
    # This download mirror URL does not work, forcing not to fallback
    mirror.download_mirror = "https://not-working.example.com"
    mirror.download_mirror_no_fallback = True

    with mock.patch("bandersnatch.mirror.logger.exception") as mock_log:
        await mirror.synchronize()
        # 3 calls are:
        # * Tried and failed to get /packages/any/f/foo/foo.zip
        # * Tried and failed to get /packages/2.7/f/foo/foo.whl
        # * Declared error on syncing package foo@1
        assert mock_log.call_count == 3


@pytest.mark.asyncio
async def test_mirror_serial_current_no_sync_of_packages_and_index_page(
    mirror: BandersnatchMirror,
) -> None:
    mirror.master.changed_packages = mock.AsyncMock(return_value={})  # type: ignore
    mirror.synced_serial = 1
    await mirror.synchronize()

    assert """\
last-modified""" == utils.find(mirror.webdir, dirs=False)


@pytest.mark.asyncio
async def test_mirror_json_metadata(
    mirror: BandersnatchMirror, package_json: dict[str, Any]
) -> None:
    package = Package("foo", serial=11)
    mirror.json_file(package.name).parent.mkdir(parents=True)
    mirror.json_pypi_symlink(package.name).parent.mkdir(parents=True)
    assert mirror.save_json_metadata(package_json, package.name)
    assert mirror.json_pypi_symlink(package.name).is_file()
    assert (
        mirror.json_pypi_symlink(package.name).read_text()
        == mirror.json_file(package.name).read_text()
    )


@pytest.mark.asyncio
async def test_metadata_404_keeps_package_on_non_deleting_mirror(
    mirror: BandersnatchMirror,
) -> None:
    paths = [Path("web/packages/2.4/f/foo/foo.zip"), Path("web/simple/foo/index.html")]
    touch_files(paths)

    mirror.packages_to_sync = {"foo": 10}
    await mirror.sync_packages()
    for path in paths:
        assert path.exists()


@pytest.mark.asyncio
async def test_find_package_indexes_in_dir_threaded(mirror: BandersnatchMirror) -> None:
    directories = (
        "web/simple/peerme",
        "web/simple/click",
        "web/simple/zebra",
        "web/simple/implicit",
        "web/simple/pyaib",
        "web/simple/setuptools",
        "web_hash/simple/p/peerme",
        "web_hash/simple/c/click",
        "web_hash/simple/z/zebra",
        "web_hash/simple/i/implicit",
        "web_hash/simple/p/pyaib",
        "web_hash/simple/s/setuptools",
    )
    with TemporaryDirectory() as td:
        # Create local mirror first so we '_bootstrap'
        mirror_base = Path(td)
        local_mirror = BandersnatchMirror(
            mirror_base, mirror.master, stop_on_error=True
        )
        # Create fake file system objects
        for directory in directories:
            (mirror_base / directory).mkdir(parents=True, exist_ok=True)
            (mirror_base / directory / "index.html").touch()
        with (mirror_base / "web/simple/index.html").open("w") as index:
            index.write("<html></html>")
        with (mirror_base / "web_hash/simple/index.html").open("w") as index:
            index.write("<html></html>")

        packages = [
            pkg
            for subdir in local_mirror.simple_api.get_simple_dirs(
                mirror_base / "web/simple"
            )
            for pkg in local_mirror.simple_api.find_packages_in_dir(subdir)
        ]
        local_mirror.simple_api.hash_index = True
        packages_hash = [
            pkg
            for subdir in local_mirror.simple_api.get_simple_dirs(
                mirror_base / "web_hash/simple"
            )
            for pkg in local_mirror.simple_api.find_packages_in_dir(subdir)
        ]

        assert packages == packages_hash
        assert "index.html" not in packages  # This should never be in the list
        assert len(packages) == 6  # We expect 6 packages with 6 dirs created
        assert packages[0] == "click"  # Check sorted - click should be first


@pytest.mark.asyncio
async def test_validate_todo(mirror: BandersnatchMirror) -> None:
    valid_todo = "69\ncooper 69\ndan 1\n"
    invalid_todo = "cooper l33t\ndan n00b\n"

    with TemporaryDirectory() as td:
        test_mirror = BandersnatchMirror(Path(td), mirror.master)
        for todo_data in (valid_todo, invalid_todo):
            with test_mirror.todolist.open("w") as tdfp:
                tdfp.write(todo_data)

            test_mirror._validate_todo()
            if todo_data == valid_todo:
                assert test_mirror.todolist.exists()
            else:
                assert not test_mirror.todolist.exists()


@pytest.mark.asyncio
async def test_package_sync_with_release_no_files_syncs_simple_page(
    mirror: BandersnatchMirror,
) -> None:
    mirror.packages_to_sync = {"foo": 1}
    await mirror.sync_packages()

    # Cross-check that simple directory hashing is disabled.
    assert not os.path.exists("web/simple/f/foo/index.html")
    assert open("web/simple/foo/index.html").read() == """\
<!DOCTYPE html>
<html>
  <head>
    <meta name="pypi:repository-version" content="1.0">
    <title>Links for foo</title>
  </head>
  <body>
    <h1>Links for foo</h1>
    {}
  </body>
</html>
<!--SERIAL 654321-->\
""".format(EXPECTED_REL_HREFS)


@pytest.mark.asyncio
async def test_package_sync_with_release_no_files_syncs_simple_page_with_hash(
    mirror_hash_index: BandersnatchMirror,
) -> None:
    mirror_hash_index.packages_to_sync = {"foo": 1}
    await mirror_hash_index.sync_packages()

    assert not os.path.exists("web/simple/foo/index.html")
    assert open("web/simple/f/foo/index.html").read() == """\
<!DOCTYPE html>
<html>
  <head>
    <meta name="pypi:repository-version" content="1.0">
    <title>Links for foo</title>
  </head>
  <body>
    <h1>Links for foo</h1>
    {}
  </body>
</html>
<!--SERIAL 654321-->\
""".format(EXPECTED_REL_HREFS)


@pytest.mark.asyncio
async def test_package_sync_with_canonical_simple_page(
    mirror: BandersnatchMirror,
) -> None:
    mirror.packages_to_sync = {"Foo": 1}
    await mirror.sync_packages()

    # Cross-check that simple directory hashing is disabled.
    assert not os.path.exists("web/simple/f/foo/index.html")
    assert open("web/simple/foo/index.html").read() == """\
<!DOCTYPE html>
<html>
  <head>
    <meta name="pypi:repository-version" content="1.0">
    <title>Links for Foo</title>
  </head>
  <body>
    <h1>Links for Foo</h1>
    {}
  </body>
</html>
<!--SERIAL 654321-->\
""".format(EXPECTED_REL_HREFS)


@pytest.mark.asyncio
async def test_package_sync_with_canonical_simple_page_with_hash(
    mirror_hash_index: BandersnatchMirror,
) -> None:
    mirror_hash_index.packages_to_sync = {"Foo": 1}
    await mirror_hash_index.sync_packages()

    assert not os.path.exists("web/simple/foo/index.html")
    assert open("web/simple/f/foo/index.html").read() == """\
<!DOCTYPE html>
<html>
  <head>
    <meta name="pypi:repository-version" content="1.0">
    <title>Links for Foo</title>
  </head>
  <body>
    <h1>Links for Foo</h1>
    {}
  </body>
</html>
<!--SERIAL 654321-->\
""".format(EXPECTED_REL_HREFS)


@pytest.mark.asyncio
async def test_package_sync_with_normalized_simple_page(
    mirror: BandersnatchMirror,
) -> None:
    mirror.packages_to_sync = {"Foo.bar-thing_other": 1}
    await mirror.sync_packages()

    # PEP 503 normalization
    assert open("web/simple/foo-bar-thing-other/index.html").read() == """\
<!DOCTYPE html>
<html>
  <head>
    <meta name="pypi:repository-version" content="1.0">
    <title>Links for Foo.bar-thing_other</title>
  </head>
  <body>
    <h1>Links for Foo.bar-thing_other</h1>
    {}
  </body>
</html>
<!--SERIAL 654321-->\
""".format(EXPECTED_REL_HREFS)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "root_uri",
    ["https://files.pythonhosted.org", "https://files.pythonhosted.org/"],
)
async def test_package_sync_simple_page_root_uri(
    mirror: BandersnatchMirror, root_uri: str
) -> None:
    mirror.packages_to_sync = {"foo": 1}
    mirror.simple_api.root_uri = root_uri
    await mirror.sync_packages()
    mirror.simple_api.root_uri = None

    expected_root_uri_hrefs = (
        '<a href="https://files.pythonhosted.org/packages/2.7/f/foo/foo.whl#sha256=e3b'
        + '0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855">foo.whl</a>'
        + '<br/>\n    <a href="https://files.pythonhosted.org/packages/any/f/foo/foo.'
        + "zip#sha256=e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        + '">foo.zip</a><br/>'
    )

    assert open("web/simple/foo/index.html").read() == """\
<!DOCTYPE html>
<html>
  <head>
    <meta name="pypi:repository-version" content="1.0">
    <title>Links for foo</title>
  </head>
  <body>
    <h1>Links for foo</h1>
    {}
  </body>
</html>
<!--SERIAL 654321-->\
""".format(expected_root_uri_hrefs)


@pytest.mark.asyncio
async def test_package_sync_simple_page_with_files(mirror: BandersnatchMirror) -> None:
    mirror.packages_to_sync = {"foo": 1}
    await mirror.sync_packages()
    assert not mirror.errors

    assert open("web/simple/foo/index.html").read() == """\
<!DOCTYPE html>
<html>
  <head>
    <meta name="pypi:repository-version" content="1.0">
    <title>Links for foo</title>
  </head>
  <body>
    <h1>Links for foo</h1>
    {}
  </body>
</html>
<!--SERIAL 654321-->\
""".format(EXPECTED_REL_HREFS)


@pytest.mark.asyncio
async def test_package_sync_simple_page_with_existing_dir(
    mirror: BandersnatchMirror,
) -> None:
    mirror.packages_to_sync = {"foo": 1}
    package = Package("foo", serial=1)
    os.makedirs(mirror.simple_directory(package))
    await mirror.sync_packages()
    assert not mirror.errors

    # Cross-check that simple directory hashing is disabled.
    assert not os.path.exists("web/simple/f/foo/index.html")
    assert open("web/simple/foo/index.html").read() == """\
<!DOCTYPE html>
<html>
  <head>
    <meta name="pypi:repository-version" content="1.0">
    <title>Links for foo</title>
  </head>
  <body>
    <h1>Links for foo</h1>
    {}
  </body>
</html>
<!--SERIAL 654321-->\
""".format(EXPECTED_REL_HREFS)


@pytest.mark.asyncio
async def test_package_sync_simple_page_with_existing_dir_with_hash(
    mirror_hash_index: BandersnatchMirror,
) -> None:
    mirror_hash_index.packages_to_sync = {"foo": 1}
    package = Package("foo", serial=1)
    os.makedirs(mirror_hash_index.simple_directory(package))
    await mirror_hash_index.sync_packages()

    assert not os.path.exists("web/simple/foo/index.html")
    assert open("web/simple/f/foo/index.html").read() == """\
<!DOCTYPE html>
<html>
  <head>
    <meta name="pypi:repository-version" content="1.0">
    <title>Links for foo</title>
  </head>
  <body>
    <h1>Links for foo</h1>
    {}
  </body>
</html>
<!--SERIAL 654321-->\
""".format(EXPECTED_REL_HREFS)


@pytest.mark.asyncio
async def test_package_sync_with_error_keeps_it_on_todo_list(
    mirror: BandersnatchMirror,
) -> None:
    # Make packages_to_sync to generate an error
    mirror.packages_to_sync = {"foo"}  # type: ignore
    await mirror.sync_packages()
    assert mirror.errors
    assert "foo" in mirror.packages_to_sync


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [TypeError("broken foo"), ValueError("broken foo")])
async def test_package_sync_logs_type_and_value_errors(
    mirror: BandersnatchMirror, caplog: pytest.LogCaptureFixture, error: Exception
) -> None:
    """The package stays on the todo list, so the log has to say why."""
    mirror.master.get_package_metadata = mock.AsyncMock(  # type: ignore
        side_effect=error
    )
    mirror.packages_to_sync = {"foo": 1}
    await mirror.sync_packages()
    assert mirror.errors
    assert mirror.packages_to_sync == {"foo": 1}
    assert "Error syncing package: foo@1" in caplog.text
    assert f"{type(error).__name__}: broken foo" in caplog.text


@pytest.mark.parametrize("error", [TypeError("broken foo"), ValueError("broken foo")])
def test_stop_on_error_stops_on_type_and_value_errors(
    mirror: BandersnatchMirror, error: Exception
) -> None:
    mirror.stop_on_error = True
    with pytest.raises(SystemExit):
        mirror.on_error(error, package=Package("foo", serial=1))  # type: ignore


@pytest.mark.asyncio
async def test_package_sync_downloads_release_file(mirror: BandersnatchMirror) -> None:
    mirror.packages_to_sync = {"foo": 0}
    await mirror.sync_packages()
    assert not mirror.errors

    assert open("web/packages/any/f/foo/foo.zip").read() == ""


# sha256 of b"" - all FakeReader downloads in these tests have no content
EMPTY_SHA256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"


@pytest.mark.asyncio
async def test_package_sync_downloads_core_metadata_file(
    mirror: BandersnatchMirror, package_json: dict[str, Any]
) -> None:
    from datetime import UTC, datetime

    package_json["releases"]["0.1"][0]["core-metadata"] = {"sha256": EMPTY_SHA256}
    package_json["releases"]["0.1"][1]["core-metadata"] = False
    mirror.packages_to_sync = {"foo": 0}
    await mirror.sync_packages()
    assert not mirror.errors

    assert open("web/packages/any/f/foo/foo.zip.metadata").read() == ""
    assert not os.path.exists("web/packages/2.7/f/foo/foo.whl.metadata")
    metadata_rel_path = f"web{sep}packages{sep}any{sep}f{sep}foo{sep}foo.zip.metadata"
    assert metadata_rel_path in mirror.altered_packages["foo"]

    # Simple pages advertise core metadata via PEP 714 + legacy PEP 658 keys
    expected_tags = (
        f' data-core-metadata="sha256={EMPTY_SHA256}"'
        + f' data-dist-info-metadata="sha256={EMPTY_SHA256}"'
    )
    assert expected_tags in open("web/simple/foo/index.html").read()
    simple_json = json.loads(open("web/simple/foo/index.v1_json").read())
    simple_files = {f["filename"]: f for f in simple_json["files"]}
    assert simple_files["foo.zip"]["core-metadata"] == {"sha256": EMPTY_SHA256}
    assert simple_files["foo.whl"]["core-metadata"] is False

    # A second download should find the metadata file current and do nothing
    assert (
        await mirror.download_metadata_file(
            "https://pypi.example.com/packages/any/f/foo/foo.zip.metadata",
            EMPTY_SHA256,
            datetime(2000, 2, 2, 1, 23, 45, 123456, tzinfo=UTC),
        )
        is None
    )


@pytest.mark.asyncio
async def test_package_sync_core_metadata_checksum_mismatch(
    mirror: BandersnatchMirror, package_json: dict[str, Any]
) -> None:
    package_json["releases"]["0.1"][0]["core-metadata"] = {"sha256": "69" * 32}
    mirror.packages_to_sync = {"foo": 0}
    await mirror.sync_packages()

    assert mirror.errors
    assert "foo" in mirror.packages_to_sync
    assert not os.path.exists("web/packages/any/f/foo/foo.zip.metadata")


@pytest.mark.asyncio
async def test_package_sync_core_metadata_disabled(
    tmpdir: Path,
    master: Master,
    package_json: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmpdir)
    mirror = BandersnatchMirror(tmpdir, master, core_metadata_save=False)
    package_json["releases"]["0.1"][0]["core-metadata"] = {"sha256": EMPTY_SHA256}
    mirror.packages_to_sync = {"foo": 0}
    await mirror.sync_packages()
    assert not mirror.errors

    assert os.path.exists("web/packages/any/f/foo/foo.zip")
    assert not os.path.exists("web/packages/any/f/foo/foo.zip.metadata")
    assert "core-metadata" not in open("web/simple/foo/index.html").read()
    assert "core-metadata" not in open("web/simple/foo/index.v1_json").read()


@pytest.mark.asyncio
async def test_package_sync_skips_release_file(mirror: BandersnatchMirror) -> None:
    mirror.release_files_save = False
    mirror.packages_to_sync = {"foo": 0}
    await mirror.sync_packages()
    assert not mirror.errors

    assert not os.path.exists("web/packages/any/f/foo/foo.zip")


@pytest.mark.asyncio
async def test_package_download_rejects_non_package_directory_links(
    mirror: BandersnatchMirror,
) -> None:
    mirror.packages_to_sync = {"foo"}  # type: ignore
    await mirror.sync_packages()
    assert mirror.errors
    assert "foo" in mirror.packages_to_sync
    assert not os.path.exists("web/foo/bar/foo/foo.zip")


@pytest.mark.asyncio
async def test_sync_keeps_superfluous_files_on_nondeleting_mirror(
    mirror: BandersnatchMirror,
) -> None:
    test_files = [Path("web/packages/2.4/f/foo/foo.zip")]
    touch_files(test_files)

    mirror.packages_to_sync = {"foo": 1}
    await mirror.sync_packages()
    assert not mirror.errors

    assert test_files[0].exists()


@pytest.mark.asyncio
async def test_package_sync_replaces_mismatching_local_files(
    mirror: BandersnatchMirror,
) -> None:
    test_files = [Path("web/packages/any/f/foo/foo.zip")]
    touch_files(test_files)
    with test_files[0].open("wb") as f:
        f.write(b"this is not the release content")

    mirror.packages_to_sync = {"foo": 1}
    await mirror.sync_packages()
    assert not mirror.errors

    assert test_files[0].open("r").read() == ""


@pytest.mark.asyncio
async def test_package_sync_handles_non_pep_503_in_packages_to_sync(
    master: Master,
) -> None:
    with TemporaryDirectory() as td:
        mirror = BandersnatchMirror(Path(td), master, stop_on_error=True)
        mirror.packages_to_sync = {"Foo": 1}
        await mirror.sync_packages()
        assert not mirror.errors


@pytest.mark.asyncio
async def test_package_sync_does_not_touch_existing_local_file(
    mirror: BandersnatchMirror,
) -> None:
    pkg_file_path_str = "web/packages/any/f/foo/foo.zip"
    pkg_file_path = Path(pkg_file_path_str)
    touch_files([pkg_file_path])
    with pkg_file_path.open("w") as f:
        f.write("")
    # Here mtime is used to store upload time
    # 949454625.123456 => 2000-02-02T01:23:45.123456Z in conftest.py
    mtime = 949454625.123456
    os.utime(pkg_file_path, (mtime, mtime))
    old_stat = pkg_file_path.stat()

    mirror.packages_to_sync = {"foo": 1}
    await mirror.sync_packages()
    assert not mirror.errors

    # Use Pathlib + create a new object to ensure no caching
    # Only compare the relevant stat fields
    assert old_stat.st_mtime == Path(pkg_file_path_str).stat().st_mtime
    assert old_stat.st_ctime == Path(pkg_file_path_str).stat().st_ctime


@pytest.mark.asyncio
async def test_download_file_stat_mode_refreshes_stale_upload_time(
    tmpdir: Path,
    master: Master,
    monkeypatch: pytest.MonkeyPatch,
    mocker: MockerFixture,
) -> None:
    """With compare-method=stat, stale mtime is updated when content still matches."""
    from datetime import UTC, datetime

    monkeypatch.chdir(tmpdir)
    mirror = BandersnatchMirror(tmpdir, master, compare_method="stat")
    pkg_file_path = Path("web/packages/any/f/foo/foo.zip")
    touch_files([pkg_file_path])
    with pkg_file_path.open("wb") as f:
        f.write(b"")

    stale_mtime = datetime(2020, 1, 1, tzinfo=UTC).timestamp()
    os.utime(pkg_file_path, (stale_mtime, stale_mtime))

    fetch_mock = mocker.patch(
        "bandersnatch.mirror.fetch_and_store",
        new_callable=mock.AsyncMock,
    )
    expected_upload_time = datetime(2000, 2, 2, 1, 23, 45, 123456, tzinfo=UTC)
    empty_sha256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"

    result = await mirror.download_file(
        "https://pypi.example.com/packages/any/f/foo/foo.zip",
        "0",
        expected_upload_time,
        empty_sha256,
    )

    assert result is None
    fetch_mock.assert_not_called()
    assert pkg_file_path.stat().st_mtime == pytest.approx(
        expected_upload_time.timestamp()
    )


def _package_with_long_file_name() -> Package:
    package = Package("foo", serial=1)
    package._metadata = {
        "info": {"name": "foo", "version": "0.1"},
        "last_serial": 1,
        "releases": {
            "0.1": [{
                "url": (
                    "https://pypi.example.com/packages/any/f/foo/" + "x" * 300 + ".zip"
                ),
                "filename": "x" * 300 + ".zip",
                "digests": {
                    "sha256": (
                        "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
                    )
                },
                "size": "0",
                "upload_time_iso_8601": "2000-01-01T01:23:45.123456Z",
            }]
        },
    }
    return package


def test_is_file_name_too_long() -> None:
    assert _is_file_name_too_long(OSError(errno.ENAMETOOLONG, "File name too long"))
    windows_error = OSError("The filename or extension is too long")
    # winerror only exists on Windows: set it explicitly so this test covers
    # the Windows branch on every platform (setattr is required - winerror is
    # a data descriptor that shadows plain __dict__ assignment on Windows)
    setattr(windows_error, "winerror", 206)  # noqa: B010
    assert _is_file_name_too_long(windows_error)
    assert not _is_file_name_too_long(OSError(errno.EACCES, "Permission denied"))
    assert not _is_file_name_too_long(ValueError("not an OS error"))


def _package_with_upload_time(upload_time: Any) -> Package:
    release_file: dict[str, Any] = {
        "url": "https://pypi.example.com/packages/any/f/foo/foo-0.1.tar.gz",
        "filename": "foo-0.1.tar.gz",
        "digests": {
            "sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        },
        "size": "0",
    }
    if upload_time is not ...:
        release_file["upload_time_iso_8601"] = upload_time
    package = Package("foo", serial=1)
    package._metadata = {
        "info": {"name": "foo", "version": "0.1"},
        "last_serial": 1,
        "releases": {"0.1": [release_file]},
    }
    return package


@pytest.mark.asyncio
@pytest.mark.parametrize("upload_time", [..., None], ids=["missing", "null"])
async def test_sync_release_files_tolerates_a_missing_upload_time(
    mirror: BandersnatchMirror,
    mocker: MockerFixture,
    upload_time: Any,
) -> None:
    """An index that leaves upload_time_iso_8601 out, or sets it to null, must
    not take the package down: the file is downloaded and stamped with the
    epoch, which is how verify already read a missing value."""
    download = mocker.patch.object(
        BandersnatchMirror, "download_file", return_value=None, autospec=True
    )

    await mirror.sync_release_files(_package_with_upload_time(upload_time))

    assert download.call_args.args[3] == datetime.datetime(
        1970, 1, 1, tzinfo=datetime.timezone.utc
    )


@pytest.mark.asyncio
async def test_sync_release_files_skips_file_name_too_long(
    mirror: BandersnatchMirror,
    mocker: MockerFixture,
    caplog: pytest.LogCaptureFixture,
) -> None:
    mocker.patch.object(
        BandersnatchMirror,
        "download_file",
        side_effect=OSError(errno.ENAMETOOLONG, "File name too long"),
        autospec=True,
    )
    await mirror.sync_release_files(_package_with_long_file_name())

    assert mirror.altered_packages["foo"] == set()
    assert "file name too long" in caplog.text
    assert "Traceback" not in caplog.text


@pytest.mark.asyncio
async def test_skipped_long_file_name_excluded_from_simple_index(
    mirror: BandersnatchMirror,
    mocker: MockerFixture,
) -> None:
    package = _package_with_long_file_name()
    mocker.patch.object(
        BandersnatchMirror,
        "download_file",
        side_effect=OSError(errno.ENAMETOOLONG, "File name too long"),
        autospec=True,
    )
    await mirror.sync_release_files(package)

    assert package.releases == {}
    mirror.sync_simple_pages(package)
    index = Path(mirror.simple_directory(package)) / "index.html"
    assert "x" * 300 not in index.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_sync_release_files_reraises_other_os_errors(
    mirror: BandersnatchMirror,
    mocker: MockerFixture,
) -> None:
    mocker.patch.object(
        BandersnatchMirror,
        "download_file",
        side_effect=OSError(errno.EACCES, "Permission denied"),
        autospec=True,
    )
    with pytest.raises(OSError, match="Permission denied"):
        await mirror.sync_release_files(_package_with_long_file_name())


@pytest.mark.asyncio
async def test_gen_html_file_tags(mirror: BandersnatchMirror) -> None:
    fake_no_release: dict[str, str] = {}

    # only requires_python
    fake_release_1 = {"requires_python": ">=3.6"}

    # only data_yanked
    fake_release_2 = {"yanked": True, "yanked_reason": "Broken release"}

    # requires_python and data_yanked
    fake_release_3 = {
        "requires_python": ">=3.6",
        "yanked": True,
        "yanked_reason": "Broken release",
    }

    # requires_python + PEP 658/714 core metadata hashes
    fake_release_4 = {
        "requires_python": ">=3.6",
        "core-metadata": {"sha256": "69" * 32},
    }

    # core metadata without a usable checksum is not advertised
    fake_release_5 = {"core-metadata": False}
    fake_release_6 = {"core-metadata": True}

    assert mirror.simple_api.gen_html_file_tags(fake_no_release) == ""
    assert (
        mirror.simple_api.gen_html_file_tags(fake_release_1)
        == ' data-requires-python="&gt;=3.6"'
    )
    assert (
        mirror.simple_api.gen_html_file_tags(fake_release_2)
        == ' data-yanked="Broken release"'
    )
    assert (
        mirror.simple_api.gen_html_file_tags(fake_release_3)
        == ' data-requires-python="&gt;=3.6" data-yanked="Broken release"'
    )
    assert (
        mirror.simple_api.gen_html_file_tags(fake_release_4)
        == ' data-requires-python="&gt;=3.6"'
        + f' data-core-metadata="sha256={"69" * 32}"'
        + f' data-dist-info-metadata="sha256={"69" * 32}"'
    )
    assert mirror.simple_api.gen_html_file_tags(fake_release_5) == ""
    assert mirror.simple_api.gen_html_file_tags(fake_release_6) == ""


@pytest.mark.asyncio
async def test_sync_incorrect_download_with_current_serial_fails(
    mirror: BandersnatchMirror,
) -> None:
    # ???
    mirror.packages_to_sync = {"foo": 2}
    await mirror.sync_packages()

    assert not Path("web/packages/any/f/foo/foo.zip").exists()
    assert mirror.errors


@pytest.mark.asyncio
async def test_sync_incorrect_download_with_old_serials_retries(
    mirror: BandersnatchMirror,
) -> None:
    mirror.packages_to_sync = {"foo": 2}
    await mirror.sync_packages()

    assert not Path("web/packages/any/f/foo/foo.zip").exists()
    assert mirror.errors


@pytest.mark.asyncio
async def test_survives_exceptions_from_record_finished_package(
    mirror: BandersnatchMirror,
) -> None:
    def record_finished_package(name: str) -> NoReturn:
        import errno

        raise OSError(errno.EBADF, "Some transient error?")

    mirror.packages_to_sync = {"Foo": 1}
    mirror.record_finished_package = record_finished_package  # type: ignore

    await mirror.sync_packages()

    assert Path("web/simple/foo/index.html").open().read() == """\
<!DOCTYPE html>
<html>
  <head>
    <meta name="pypi:repository-version" content="1.0">
    <title>Links for Foo</title>
  </head>
  <body>
    <h1>Links for Foo</h1>
    {}
  </body>
</html>
<!--SERIAL 654321-->\
""".format(EXPECTED_REL_HREFS)
    assert mirror.errors


@freeze_time("2018-10-28")
@pytest.mark.asyncio
async def test_keep_index_versions_stores_one_prior_version(
    mirror: BandersnatchMirror,
) -> None:
    mirror.packages_to_sync = {"foo": 1}
    mirror.keep_index_versions = 1
    await mirror.sync_packages()
    assert not mirror.errors

    simple_path = Path("web/simple/foo")
    versions_path = simple_path / "versions"
    version_files = sorted(list(versions_path.iterdir()))
    assert len(version_files) == 3  # html, v1_html, v1_json
    assert version_files[0].name == f"index_1_{make_time_stamp()}.html"
    assert version_files[2].name == f"index_1_{make_time_stamp()}.v1_json"
    link_path = simple_path / "index.html"
    assert link_path.is_symlink()
    assert link_path.resolve().name == version_files[0].name


@pytest.mark.asyncio
async def test_keep_index_versions_stores_different_prior_versions(
    mirror: BandersnatchMirror,
) -> None:
    simple_path = Path("web/simple/foo")
    versions_path = simple_path / "versions"
    mirror.packages_to_sync = {"foo": 1}
    mirror.keep_index_versions = 2

    with freeze_time("2018-10-27"):
        await mirror.sync_packages()
        assert not mirror.errors

    mirror.packages_to_sync = {"foo": 1}
    with freeze_time("2018-10-28"):
        await mirror.sync_packages()
        assert not mirror.errors

    version_files = sorted(os.listdir(versions_path))
    assert len(version_files) == 6
    assert version_files[0].startswith("index_1_2018-10-27")
    assert version_files[3].startswith("index_1_2018-10-28")
    html_link_path = simple_path / "index.html"
    json_link_path = simple_path / "index.html"
    assert html_link_path.is_symlink()
    assert json_link_path.is_symlink()
    assert html_link_path.resolve().name == version_files[3]


@pytest.mark.asyncio
async def test_keep_index_versions_orders_serials_numerically(
    mirror: BandersnatchMirror,
) -> None:
    simple_path = Path("web/simple/foo/")
    versions_path = simple_path / "versions"
    versions_path.mkdir(parents=True)
    (versions_path / "index_9_2018-10-26T000000Z.html").touch()
    (versions_path / "index_10_2018-10-27T000000Z.html").touch()

    mirror.keep_index_versions = 2
    with freeze_time("2018-10-28"):
        mirror.packages_to_sync = {"foo": 1}
        await mirror.sync_packages()

    html_files = sorted(
        f.name
        for f in versions_path.iterdir()
        if f.name.endswith(".html") and not f.name.endswith(".v1_html")
    )
    assert "index_9_2018-10-26T000000Z.html" not in html_files
    assert "index_10_2018-10-27T000000Z.html" in html_files


@pytest.mark.asyncio
async def test_keep_index_versions_removes_old_versions(
    mirror: BandersnatchMirror,
) -> None:
    simple_path = Path("web/simple/foo/")
    versions_path = simple_path / "versions"
    versions_path.mkdir(parents=True)
    (versions_path / "index_1_2018-10-26T000000Z.html").touch()
    (versions_path / "index_1_2018-10-27T000000Z.html").touch()

    mirror.keep_index_versions = 2
    with freeze_time("2018-10-28"):
        mirror.packages_to_sync = {"foo": 1}
        await mirror.sync_packages()

    version_files = sorted(f for f in versions_path.iterdir())
    assert len(version_files) == 4  # Old + new html + v1_html/json
    assert version_files[0].name.startswith("index_1_2018-10-27")
    assert version_files[1].name.startswith("index_1_2018-10-28")
    link_path = simple_path / "index.html"
    assert link_path.is_symlink()
    assert os.path.basename(os.readlink(str(link_path))) == version_files[1].name


@pytest.mark.asyncio
async def test_cleanup_non_pep_503_paths(mirror: BandersnatchMirror) -> None:
    raw_package_name = "CatDogPython69"
    package = Package(raw_package_name)
    await mirror.cleanup_non_pep_503_paths(package)

    # Create a non normalized directory
    touch_files([mirror.webdir / "simple" / raw_package_name / "index.html"])

    # On case insensitive filesystems (macOS APFS / Windows NTFS) the raw
    # dir IS the live PEP 503 dir, so cleanup correctly leaves it alone
    case_insensitive_fs = (mirror.webdir / "simple" / package.name).exists()
    expected_removals = 0 if case_insensitive_fs else 1

    mirror.cleanup = True
    with (
        mock.patch("bandersnatch.mirror.Path.unlink") as mocked_unlink,
        mock.patch("bandersnatch.mirror.Path.rmdir") as mocked_rmdir,
    ):
        await mirror.cleanup_non_pep_503_paths(package)
        assert mocked_unlink.call_count == expected_removals
        assert mocked_rmdir.call_count == expected_removals


@pytest.mark.asyncio
async def test_cleanup_non_pep_503_paths_case_insensitive_fs(
    mirror: BandersnatchMirror,
) -> None:
    """On case insensitive filesystems the deprecated mixed case dir is the
    live PEP 503 dir - simulate that with a symlink on case sensitive
    filesystems (macOS/Windows collide naturally) and see we keep it"""
    raw_package_name = "CatDogPython69"
    package = Package(raw_package_name)
    simple_index = mirror.simple_directory(package) / "index.html"
    touch_files([simple_index])
    deprecated_dir = mirror.webdir / "simple" / raw_package_name
    if not deprecated_dir.exists():
        deprecated_dir.symlink_to(mirror.simple_directory(package))

    mirror.cleanup = True
    await mirror.cleanup_non_pep_503_paths(package)
    assert simple_index.exists()


@pytest.mark.asyncio
async def test_determine_packages_to_sync(mirror: BandersnatchMirror) -> None:
    mirror.synced_serial = 24
    mirror.packages_to_sync = {"black": 69, "foobar": 47, "barfoo": 68}
    target_serial = mirror.find_target_serial()
    assert target_serial == 69


@pytest.mark.asyncio
async def test_write_simple_pages(mirror: BandersnatchMirror) -> None:
    html_content = SimpleFormats(html="html", json="")
    json_content = SimpleFormats(html="", json="json")
    package = Package("69")
    package._metadata = SIXTYNINE_METADATA
    with TemporaryDirectory() as td:
        td_path = Path(td)
        package_simple_dir = td_path / "web" / "simple" / package.name
        package_simple_dir.mkdir(parents=True)
        mirror.homedir = mirror.storage_backend.PATH_BACKEND(str(td_path))
        # Run function for each format separately only
        mirror.write_simple_pages(package, html_content)
        mirror.write_simple_pages(package, json_content)
    # Expect .html, .v1_html and .v1_json ...
    assert 3 == len(mirror.diff_file_list)


# Used to patch the `BandersnatchMirror.synchronize` method with a mock that returns a fixed value.
# This is to test behaviors in the `bandersnatch.mirror.mirror` function without any actual mirroring.

type AlteredPackages = Mapping[str, set[str]]


def make_mock_synchronize(
    retval: AlteredPackages,
) -> Callable[..., Awaitable[AlteredPackages]]:

    async def mock_synchronize(
        self: Any,
        specific_packages: list[str] | None = None,
        sync_simple_index: bool = True,
    ) -> AlteredPackages:
        return retval

    return mock_synchronize


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "status"),
    [(None, 0), (PackageNotFound("foo"), 1), (OSError("disk is full"), 1)],
)
async def test_sync_subcommand_exit_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception | None,
    status: int,
) -> None:
    config = BandersnatchConfig(load_defaults=True)
    config.read_dict({"mirror": {"directory": (tmp_path / "mirror").as_posix()}})
    monkeypatch.setattr(
        "bandersnatch.package.Package.update_metadata",
        mock.AsyncMock(side_effect=error),
    )
    monkeypatch.setattr(BandersnatchMirror, "process_package", mock.AsyncMock())

    assert await mirror_cmd(config, ["foo"], sync_simple_index=False) == status


# This is a test to check that a diff file is NOT created when 'diff-file' isn't set in
# configuration. We can't exhaustively assert a negative - the specific behavior being
# checked here is a diff file being created at "./mirrored-files" when not configured.
@pytest.mark.asyncio
async def test_mirror_subcommand_only_creates_diff_file_if_configured(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Setup: create a configuration for the 'mirror' subcommand
    # Mirror section only contains required options and omits 'diff-file'
    config = BandersnatchConfig(load_defaults=True)
    config.read_dict({
        "mirror": {
            "master": "https://pypi.org",
            "directory": (tmp_path / "mirror").as_posix(),
            "timeout": 15,
            "stop-on-error": False,
            "workers": 1,
            "hash-index": False,
            "release-files": True,
            "json": False,
        },
        "plugins": {"enabled": ["allowlist_project"]},
        "allowlist": {"packages": ["black", "ruff", "autopep8"]},
    })

    # Setup: patch 'Mirror.synchronize' with a stub returning fixed data.
    # Normally it returns 'self.altered_packages', and those are what get written into
    # the diff file. Non-empty fixed content here means a diff-file should exist and
    # have content IF it is configured.
    mock_synchronize = make_mock_synchronize({
        "ruff": {"fake/file/path/1", "fake/file/path/2"},
        "black": {"fake/file/path/3"},
    })
    monkeypatch.setattr(BandersnatchMirror, "synchronize", mock_synchronize)

    # Setup: change the current working directory into tmp_path, because when failing
    # the test will try to write into './mirrored-files'
    monkeypatch.chdir(tmp_path)

    # Execute the 'mirror' subcommand. Because 'synchronize' is patched, this is pretty
    # much running the body of the 'mirror' function, including creating Master and
    # Mirror instances, but doesn't perform any actual package syncing at all.
    await mirror_cmd(config=config)

    # An 'info'-level message is always logged after 'synchronize' completes. It should
    # be consistent with the static data returned from our mock method.
    expected_message = "2 packages had changes"
    assert any(
        m == expected_message for m in caplog.messages
    ), f"Logged '{expected_message}'"

    # Because BandersnatchMirror's 'bootstrap' runs, this directory should exist;
    # this is just sanity checking that some disk IO happened...
    web_folder = tmp_path / "mirror" / "web"
    assert web_folder.is_dir(), f"The folder '{web_folder}' was created"

    # But there should not be a diff file in the current working directory
    absent_diff_file = Path.cwd() / "mirrored-files"
    assert (
        not absent_diff_file.exists()
    ), f"there shouldn't be a diff file at {absent_diff_file}"

    # sanity check - we used monkeypatch to change cwd,
    assert Path.cwd() == tmp_path


# This checks the path where the diff-file is created when:
# 1) `diff-file` points to an existing directory
# 2) `diff-append-epoch` is enabled
# One might expect any of:
# a) `.../{diff-file}/mirrored-files-{timestamp}`
# b) `.../{diff-file}-{timestamp}/mirrored-files`
# c) `.../{diff-file}-{timestamp}`
# The existing behavior is (c). Though this ignores the existing directory, changes to
# diff-file path handling behavior could break a user's existing automation/scripting.
@pytest.mark.asyncio
async def test_mirror_subcommand_diff_file_dir_with_epoch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    mirror_dir = tmp_path / "mirror"
    diff_files_dir = mirror_dir / "diff-files-dir"

    # Setup: make sure the 'diff-file' directory is already created
    diff_files_dir.mkdir(parents=True)

    # Setup: create configuration for 'mirror' subcommand that includes both
    # `diff-file` and `diff-append-epoch`
    config = BandersnatchConfig(load_defaults=True)
    config.read_dict({
        "mirror": {
            "master": "https://pypi.org",
            "directory": mirror_dir.as_posix(),
            "timeout": 15,
            "stop-on-error": False,
            "workers": 1,
            "hash-index": False,
            "release-files": True,
            "json": False,
            "diff-file": diff_files_dir.as_posix(),
            "diff-append-epoch": True,
        },
        "plugins": {"enabled": ["allowlist_project"]},
        "allowlist": {"packages": ["black", "ruff", "autopep8"]},
    })

    # Setup: mock the 'synchronize' method on BandersnatchMirror to return fixed output.
    # The output of the synchronize method is a mapping from package names to changed
    # files, so the paths returned here should end up in diff-file.
    mock_synchronize = make_mock_synchronize({
        "black": {"AB/C1/ABC123/black-123-py3-non-any.whl"},
        "ruff": {
            "98/7D/987DEF/ruff-123.tar.gz",
            "98/7D/987DEF/ruff-123-py3-none-any.whl",
        },
    })
    monkeypatch.setattr(BandersnatchMirror, "synchronize", mock_synchronize)

    # Setup: mock time.time so we can assert against the generated diff-file path
    fixed_time = time.time()
    monkeypatch.setattr(time, "time", lambda: fixed_time)

    # Execute: run the 'mirror' subcommand
    await mirror_cmd(config=config)

    # Expectation: current behavior appends timestamp before checking if the directory exists,
    # so the generated path will be `{diff-file}-{timestamp}`.
    expected_diff_file = diff_files_dir.with_name(
        f"{diff_files_dir.name}-{int(fixed_time)}"
    )
    assert expected_diff_file.is_file()
    lines = expected_diff_file.read_text().splitlines()
    assert len(lines) == 3


@pytest.mark.asyncio
async def test_fetch_and_store_success(tmp_path: Path) -> None:
    """fetch_and_store downloads content, verifies the sha256, writes the file,
    and calls stamp_file_metadata with the correct arguments."""
    import configparser
    import datetime
    import hashlib
    import unittest.mock as mock
    from collections.abc import AsyncGenerator

    from bandersnatch.mirror import fetch_and_store
    from bandersnatch_storage_plugins.filesystem import FilesystemStorage

    content = b"a release wheel payload"
    sha256 = hashlib.sha256(content).hexdigest()
    upload_time = datetime.datetime(2024, 1, 1, tzinfo=datetime.UTC)
    url = "https://example.com/packages/pkg-1.0.whl"
    dest = tmp_path / "web" / "packages" / "pkg-1.0.whl"

    cfg = configparser.ConfigParser()
    cfg.read_dict({
        "mirror": {
            "directory": str(tmp_path),
            "storage-backend": "filesystem",
            "workers": "1",
        }
    })
    storage = FilesystemStorage(config=cfg)

    # A one-shot content reader: first call returns payload, subsequent return b"".
    class _Content:
        def __init__(self) -> None:
            self._done = False

        async def read(self, _: int) -> bytes:
            if self._done:
                return b""
            self._done = True
            return content

    async def _fake_get(
        url: str, required_serial: object, **kw: object
    ) -> AsyncGenerator[mock.MagicMock, None]:
        response = mock.MagicMock()
        response.content = _Content()
        yield response

    fake_master = mock.MagicMock()
    fake_master.get = _fake_get

    with mock.patch.object(storage, "stamp_file_metadata") as stamp_mock:
        assert (
            await fetch_and_store(fake_master, storage, url, dest, sha256, upload_time)
            is None
        )
        assert await fetch_and_store(
            fake_master,
            storage,
            url,
            dest,
            sha256,
            upload_time,
            return_size=True,
        ) == len(content)

    assert dest.exists()
    assert dest.read_bytes() == content
    assert stamp_mock.call_count == 2
    stamp_mock.assert_called_with(dest, sha256, upload_time, "sha256")


@pytest.mark.asyncio
async def test_fetch_and_store_digest_mismatch(tmp_path: Path) -> None:
    """fetch_and_store raises ValueError when the downloaded content does not
    match the expected sha256, and stamp_file_metadata is never called."""
    import configparser
    import datetime
    import unittest.mock as mock
    from collections.abc import AsyncGenerator

    from bandersnatch.mirror import fetch_and_store
    from bandersnatch_storage_plugins.filesystem import FilesystemStorage

    content = b"the real bytes"
    wrong_sha = "deadbeef" * 8
    upload_time = datetime.datetime(2024, 1, 1, tzinfo=datetime.UTC)
    url = "https://example.com/packages/pkg-bad.whl"
    dest = tmp_path / "web" / "packages" / "pkg-bad.whl"

    cfg = configparser.ConfigParser()
    cfg.read_dict({
        "mirror": {
            "directory": str(tmp_path),
            "storage-backend": "filesystem",
            "workers": "1",
        }
    })
    storage = FilesystemStorage(config=cfg)

    class _Content:
        def __init__(self) -> None:
            self._done = False

        async def read(self, _: int) -> bytes:
            if self._done:
                return b""
            self._done = True
            return content

    async def _fake_get(
        url: str, required_serial: object, **kw: object
    ) -> AsyncGenerator[mock.MagicMock, None]:
        response = mock.MagicMock()
        response.content = _Content()
        yield response

    fake_master = mock.MagicMock()
    fake_master.get = _fake_get

    with mock.patch.object(storage, "stamp_file_metadata") as stamp_mock:
        with pytest.raises(ValueError, match="Inconsistent file"):
            await fetch_and_store(
                fake_master, storage, url, dest, wrong_sha, upload_time
            )

    stamp_mock.assert_not_called()


@pytest.mark.asyncio
async def test_fetch_and_store_accepts_string_path(tmp_path: Path) -> None:
    """fetch_and_store accepts a str path (PATH_TYPES), not only pathlib.Path."""
    import configparser
    import datetime
    import hashlib
    import unittest.mock as mock
    from collections.abc import AsyncGenerator

    from bandersnatch.mirror import fetch_and_store
    from bandersnatch_storage_plugins.filesystem import FilesystemStorage

    content = b"some wheel bytes"
    sha256 = hashlib.sha256(content).hexdigest()
    upload_time = datetime.datetime(2024, 1, 1, tzinfo=datetime.UTC)
    url = "https://example.com/packages/pkg-str.whl"
    dest_path = tmp_path / "web" / "packages" / "pkg-str.whl"
    dest_str = str(dest_path)  # pass as str, not Path

    cfg = configparser.ConfigParser()
    cfg.read_dict({
        "mirror": {
            "directory": str(tmp_path),
            "storage-backend": "filesystem",
            "workers": "1",
        }
    })
    storage = FilesystemStorage(config=cfg)

    class _Content:
        def __init__(self) -> None:
            self._done = False

        async def read(self, _: int) -> bytes:
            if self._done:
                return b""
            self._done = True
            return content

    async def _fake_get(
        url: str, required_serial: object, **kw: object
    ) -> AsyncGenerator[mock.MagicMock, None]:
        response = mock.MagicMock()
        response.content = _Content()
        yield response

    fake_master = mock.MagicMock()
    fake_master.get = _fake_get

    with mock.patch.object(storage, "stamp_file_metadata") as stamp_mock:
        await fetch_and_store(fake_master, storage, url, dest_str, sha256, upload_time)

    assert dest_path.exists()
    assert dest_path.read_bytes() == content
    stamp_mock.assert_called_once()


_MISSING_PACKAGE = "Oreo4"
_STALE_PACKAGE = "spanishconjugator"
_TODO_SERIAL = 17825673
_MISSING_SERIAL = 17825509
_STALE_SERIAL = 17825562


def _plant_mirror_files(mirror: BandersnatchMirror, name: str) -> dict[Path, bytes]:
    payload = {
        mirror.webdir / "packages" / name / f"{name}-1.0.tar.gz": b"release-blob",
        mirror.webdir / "simple" / name / "index.html": b"simple-api",
        mirror.webdir / "json" / name: b"json-blob",
    }
    for path, content in payload.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    return payload


def _assert_mirror_files_unchanged(payload: dict[Path, bytes]) -> None:
    for path, content in payload.items():
        assert path.is_file()
        assert path.read_bytes() == content


def _install_metadata_results(monkeypatch: pytest.MonkeyPatch) -> None:
    from bandersnatch.errors import PackageNotFound, StaleMetadata

    async def update_metadata(self: Package, master: Master, attempts: int = 3) -> None:
        if self.raw_name == _MISSING_PACKAGE:
            raise PackageNotFound(self.name)
        if self.raw_name == _STALE_PACKAGE:
            raise StaleMetadata(self.name, attempts)
        raise AssertionError(self.raw_name)

    monkeypatch.setattr(Package, "update_metadata", update_metadata)


def _prepare_todo(
    mirror: BandersnatchMirror,
    packages: dict[str, int],
    *,
    cleanup_todo: bool,
    need_wrapup: bool,
) -> str:
    mirror.cleanup_todo = cleanup_todo
    mirror.need_wrapup = need_wrapup
    mirror.workers = 1
    mirror.target_serial = _TODO_SERIAL
    mirror.packages_to_sync = dict(packages)
    text = "\n".join(
        [str(_TODO_SERIAL)] + [f"{name} {serial}" for name, serial in packages.items()]
    )
    text += "\n"
    mirror.todolist.write_text(text, encoding="utf-8")
    return text


@pytest.mark.asyncio
async def test_package_not_found_stays_on_todo_when_cleanup_disabled(
    mirror: BandersnatchMirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Default off: PackageNotFound and a stale serial both stay on the todo."""
    assert mirror.cleanup_todo is False
    _install_metadata_results(monkeypatch)
    packages = {_MISSING_PACKAGE: _MISSING_SERIAL, _STALE_PACKAGE: _STALE_SERIAL}
    original = _prepare_todo(mirror, packages, cleanup_todo=False, need_wrapup=True)
    files = _plant_mirror_files(mirror, _MISSING_PACKAGE)
    files.update(_plant_mirror_files(mirror, _STALE_PACKAGE))
    serial_before = mirror.synced_serial

    await mirror.sync_packages()

    assert mirror.errors
    assert mirror.packages_to_sync == packages
    assert mirror.todolist.read_text(encoding="utf-8") == original
    _assert_mirror_files_unchanged(files)

    mirror.finalize_sync()

    assert mirror.synced_serial == serial_before
    assert mirror.todolist.read_text(encoding="utf-8") == original
    _assert_mirror_files_unchanged(files)


@pytest.mark.asyncio
async def test_cleanup_todo_removes_only_package_not_found(
    mirror: BandersnatchMirror,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Enabled: drop the missing package, keep the stale serial, keep files."""
    import logging

    assert Package(_MISSING_PACKAGE).name == "oreo4"
    assert Package(_MISSING_PACKAGE).raw_name == _MISSING_PACKAGE
    caplog.set_level(logging.INFO, logger="bandersnatch.mirror")
    _install_metadata_results(monkeypatch)
    packages = {_MISSING_PACKAGE: _MISSING_SERIAL, _STALE_PACKAGE: _STALE_SERIAL}
    _prepare_todo(mirror, packages, cleanup_todo=True, need_wrapup=True)
    files = _plant_mirror_files(mirror, _MISSING_PACKAGE)
    files.update(_plant_mirror_files(mirror, _STALE_PACKAGE))
    serial_before = mirror.synced_serial

    await mirror.sync_packages()

    assert mirror.errors
    assert _MISSING_PACKAGE not in mirror.packages_to_sync
    assert Package(_MISSING_PACKAGE).name not in mirror.packages_to_sync
    assert mirror.packages_to_sync == {_STALE_PACKAGE: _STALE_SERIAL}
    assert mirror.todolist.read_text(encoding="utf-8") == (
        f"{_TODO_SERIAL}\n{_STALE_PACKAGE} {_STALE_SERIAL}"
    )
    assert f"Removing {_MISSING_PACKAGE} from the todo list" in caplog.text
    _assert_mirror_files_unchanged(files)

    mirror.finalize_sync()

    assert mirror.synced_serial == serial_before
    assert mirror.todolist.read_text(encoding="utf-8") == (
        f"{_TODO_SERIAL}\n{_STALE_PACKAGE} {_STALE_SERIAL}"
    )
    _assert_mirror_files_unchanged(files)


@pytest.mark.asyncio
async def test_cleanup_todo_leaves_mirror_files_when_package_is_only_missing(
    mirror: BandersnatchMirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A todo that is only PackageNotFound can finish, without deleting files."""
    import datetime

    _install_metadata_results(monkeypatch)
    _prepare_todo(
        mirror,
        {_MISSING_PACKAGE: _MISSING_SERIAL},
        cleanup_todo=True,
        need_wrapup=True,
    )
    files = _plant_mirror_files(mirror, _MISSING_PACKAGE)
    mirror.now = datetime.datetime.now(datetime.UTC)

    await mirror.sync_packages()

    assert not mirror.errors
    assert _MISSING_PACKAGE not in mirror.packages_to_sync
    assert mirror.todolist.read_text(encoding="utf-8") == f"{_TODO_SERIAL}\n"
    _assert_mirror_files_unchanged(files)

    mirror.finalize_sync()

    assert not mirror.todolist.exists()
    assert mirror.synced_serial == _TODO_SERIAL
    assert mirror.statusfile.read_text(encoding="ascii").strip() == str(_TODO_SERIAL)
    _assert_mirror_files_unchanged(files)


@pytest.mark.asyncio
async def test_package_not_found_without_cleanup_is_not_an_error(
    mirror: BandersnatchMirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Default off still does not treat PackageNotFound as a sync error."""
    import datetime

    _install_metadata_results(monkeypatch)
    original = _prepare_todo(
        mirror,
        {_MISSING_PACKAGE: _MISSING_SERIAL},
        cleanup_todo=False,
        need_wrapup=True,
    )
    files = _plant_mirror_files(mirror, _MISSING_PACKAGE)
    mirror.now = datetime.datetime.now(datetime.UTC)

    await mirror.sync_packages()

    assert not mirror.errors
    assert mirror.packages_to_sync == {_MISSING_PACKAGE: _MISSING_SERIAL}
    assert mirror.todolist.read_text(encoding="utf-8") == original
    _assert_mirror_files_unchanged(files)

    mirror.finalize_sync()

    assert not mirror.todolist.exists()
    assert mirror.synced_serial == _TODO_SERIAL
    _assert_mirror_files_unchanged(files)


@pytest.mark.asyncio
async def test_cleanup_todo_does_not_rewrite_todo_outside_mirror(
    mirror: BandersnatchMirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    """bandersnatch sync does not resume the mirror todo, so leave that file."""
    _install_metadata_results(monkeypatch)
    original = _prepare_todo(
        mirror,
        {_MISSING_PACKAGE: _MISSING_SERIAL, _STALE_PACKAGE: _STALE_SERIAL},
        cleanup_todo=True,
        need_wrapup=False,
    )
    files = _plant_mirror_files(mirror, _MISSING_PACKAGE)
    files.update(_plant_mirror_files(mirror, _STALE_PACKAGE))

    await mirror.sync_packages()
    mirror.finalize_sync()

    assert mirror.errors
    assert mirror.packages_to_sync == {
        _MISSING_PACKAGE: _MISSING_SERIAL,
        _STALE_PACKAGE: _STALE_SERIAL,
    }
    assert mirror.todolist.read_text(encoding="utf-8") == original
    _assert_mirror_files_unchanged(files)


@pytest.mark.asyncio
async def test_cleanup_todo_ignores_name_missing_from_packages(
    mirror: BandersnatchMirror,
) -> None:
    mirror.cleanup_todo = True
    mirror.need_wrapup = True
    mirror.packages_to_sync = {_STALE_PACKAGE: _STALE_SERIAL}
    mirror.target_serial = _TODO_SERIAL
    original = f"{_TODO_SERIAL}\n{_STALE_PACKAGE} {_STALE_SERIAL}\n"
    mirror.todolist.write_text(original, encoding="utf-8")

    await mirror.on_package_not_found(Package(_MISSING_PACKAGE, serial=_MISSING_SERIAL))

    assert mirror.packages_to_sync == {_STALE_PACKAGE: _STALE_SERIAL}
    assert mirror.todolist.read_text(encoding="utf-8") == original


@pytest.mark.asyncio
async def test_cleanup_todo_write_failure_does_not_abort_mirror(
    mirror: BandersnatchMirror,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failed todo rewrite is a package error, and later packages still run."""
    import logging

    from bandersnatch.errors import PackageNotFound, StaleMetadata

    seen: list[str] = []

    async def update_metadata(self: Package, master: Master, attempts: int = 3) -> None:
        seen.append(self.raw_name)
        if self.raw_name == _MISSING_PACKAGE:
            raise PackageNotFound(self.name)
        if self.raw_name == _STALE_PACKAGE:
            raise StaleMetadata(self.name, attempts)
        raise AssertionError(self.raw_name)

    def fail_missing_rewrite(name: str) -> None:
        if name == _MISSING_PACKAGE:
            raise OSError(13, "Permission denied")
        raise AssertionError(name)

    monkeypatch.setattr(Package, "update_metadata", update_metadata)
    monkeypatch.setattr(mirror, "record_finished_package", fail_missing_rewrite)
    caplog.set_level(logging.ERROR, logger="bandersnatch.mirror")
    packages = {_MISSING_PACKAGE: _MISSING_SERIAL, _STALE_PACKAGE: _STALE_SERIAL}
    original = _prepare_todo(mirror, packages, cleanup_todo=True, need_wrapup=True)
    files = _plant_mirror_files(mirror, _MISSING_PACKAGE)
    files.update(_plant_mirror_files(mirror, _STALE_PACKAGE))
    serial_before = mirror.synced_serial

    await mirror.sync_packages()

    assert seen == [_MISSING_PACKAGE, _STALE_PACKAGE]
    assert mirror.errors
    assert mirror.packages_to_sync == packages
    assert mirror.todolist.read_text(encoding="utf-8") == original
    assert (
        f"Error syncing package: {Package(_MISSING_PACKAGE).name}@{_MISSING_SERIAL}"
        in caplog.text
    )
    _assert_mirror_files_unchanged(files)

    mirror.finalize_sync()

    assert mirror.synced_serial == serial_before
    assert mirror.todolist.exists()
    assert mirror.todolist.read_text(encoding="utf-8") == original
    _assert_mirror_files_unchanged(files)


@pytest.mark.asyncio
async def test_cleanup_disabled_does_not_rewrite_when_record_would_fail(
    mirror: BandersnatchMirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Default off never calls the todo rewrite, so a failing hook is unused."""

    def fail_any_rewrite(name: str) -> None:
        raise OSError(13, "Permission denied")

    _install_metadata_results(monkeypatch)
    monkeypatch.setattr(mirror, "record_finished_package", fail_any_rewrite)
    packages = {_MISSING_PACKAGE: _MISSING_SERIAL}
    original = _prepare_todo(mirror, packages, cleanup_todo=False, need_wrapup=True)
    files = _plant_mirror_files(mirror, _MISSING_PACKAGE)
    serial_before = mirror.synced_serial

    await mirror.sync_packages()

    assert mirror.todolist.read_text(encoding="utf-8") == original
    mirror.finalize_sync()

    assert not mirror.errors
    assert mirror.packages_to_sync == packages
    assert mirror.synced_serial == _TODO_SERIAL
    assert serial_before != _TODO_SERIAL
    assert not mirror.todolist.exists()
    _assert_mirror_files_unchanged(files)


@pytest.mark.asyncio
async def test_cleanup_todo_storage_oserror_keeps_disk_todo(
    mirror: BandersnatchMirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real rewrite raises after dropping the name in memory.

    The worker still finishes the queue. The sync stays unsuccessful, and the
    todo file on disk is left unchanged.
    """
    from bandersnatch.errors import PackageNotFound, StaleMetadata

    seen: list[str] = []

    async def update_metadata(self: Package, master: Master, attempts: int = 3) -> None:
        seen.append(self.raw_name)
        if self.raw_name == _MISSING_PACKAGE:
            raise PackageNotFound(self.name)
        if self.raw_name == _STALE_PACKAGE:
            raise StaleMetadata(self.name, attempts)
        raise AssertionError(self.raw_name)

    from contextlib import AbstractContextManager
    from typing import IO

    backend = mirror.storage_backend
    real_update_safe = backend.update_safe

    def fail_todo_rewrite(
        filename: str | Path, **kw: Any
    ) -> AbstractContextManager[IO[Any]]:
        if Path(filename).name == "todo":
            raise OSError(13, "Permission denied")
        return real_update_safe(filename, **kw)

    monkeypatch.setattr(Package, "update_metadata", update_metadata)
    monkeypatch.setattr(backend, "update_safe", fail_todo_rewrite)
    packages = {_MISSING_PACKAGE: _MISSING_SERIAL, _STALE_PACKAGE: _STALE_SERIAL}
    original = _prepare_todo(mirror, packages, cleanup_todo=True, need_wrapup=True)
    files = _plant_mirror_files(mirror, _MISSING_PACKAGE)
    files.update(_plant_mirror_files(mirror, _STALE_PACKAGE))
    serial_before = mirror.synced_serial

    await mirror.sync_packages()
    mirror.finalize_sync()

    assert seen == [_MISSING_PACKAGE, _STALE_PACKAGE]
    assert mirror.errors
    assert _MISSING_PACKAGE not in mirror.packages_to_sync
    assert mirror.packages_to_sync == {_STALE_PACKAGE: _STALE_SERIAL}
    assert mirror.synced_serial == serial_before
    assert mirror.todolist.read_text(encoding="utf-8") == original
    _assert_mirror_files_unchanged(files)


@pytest.mark.asyncio
async def test_sync_release_files_uses_configured_digest(
    tmpdir: Path,
    master: Master,
    monkeypatch: pytest.MonkeyPatch,
    mocker: MockerFixture,
    package_json: dict[str, Any],
) -> None:
    """A non-sha256 digest must be used end to end when mirroring files.

    Otherwise the sha256 value is compared against a sha512 hash on every
    sync and all release files are needlessly deleted and re-downloaded.
    """
    import hashlib

    monkeypatch.chdir(tmpdir)
    empty_sha512 = hashlib.sha512(b"").hexdigest()
    for release_file in package_json["releases"]["0.1"]:
        release_file["digests"]["sha512"] = empty_sha512
        # The fake master serves an empty body for every URL.
        release_file["size"] = 0

    mirror = BandersnatchMirror(
        tmpdir, master, digest_name="sha512", compare_method="hash"
    )
    package = Package("foo")
    package._metadata = package_json

    fetch_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def spy_fetch(*args: Any, **kwargs: Any) -> None:
        fetch_calls.append((args, kwargs))
        await fetch_and_store(*args, **kwargs)

    mocker.patch("bandersnatch.mirror.fetch_and_store", spy_fetch)

    await mirror.sync_release_files(package)
    assert len(fetch_calls) == 2
    for args, kwargs in fetch_calls:
        assert args[4] == empty_sha512
        assert kwargs["digest_name"] == "sha512"

    fetch_calls.clear()
    await mirror.sync_release_files(package)
    assert fetch_calls == []


def _plant_metadata_release(
    mirror: BandersnatchMirror, raw_name: str, blob_rel: str
) -> dict[str, Path]:
    package = Package(raw_name)
    metadata_path = mirror.webdir / "json" / package.name
    blob_path = mirror.webdir / blob_rel
    sidecar = blob_path.with_name(f"{blob_path.name}.metadata")
    simple_dir = mirror.simple_directory(package)
    simple_index = simple_dir / "index.html"
    decoy = mirror.webdir / "packages" / "keep-me.bin"
    payload = {
        "info": {"name": raw_name},
        "releases": {
            "1.0": [{
                "filename": blob_path.name,
                "url": f"https://files.pythonhosted.org/{blob_rel}",
            }]
        },
    }
    for path in (metadata_path, blob_path, sidecar, simple_index, decoy):
        path.parent.mkdir(parents=True, exist_ok=True)
    metadata_path.write_text(json.dumps(payload), encoding="utf-8")
    blob_path.write_bytes(b"release-blob")
    sidecar.write_bytes(b"core-metadata")
    simple_index.write_bytes(b"simple-api")
    decoy.write_bytes(b"leave-this")
    return {
        "metadata": metadata_path,
        "blob": blob_path,
        "sidecar": sidecar,
        "simple": simple_index,
        "decoy": decoy,
    }


@pytest.mark.asyncio
async def test_delete_missing_packages_removes_blobs_and_simple_page(
    mirror: BandersnatchMirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Enabled: delete files named by local JSON, keep JSON, decoys, and todo."""
    _install_metadata_results(monkeypatch)
    packages = {_MISSING_PACKAGE: _MISSING_SERIAL, _STALE_PACKAGE: _STALE_SERIAL}
    original = _prepare_todo(mirror, packages, cleanup_todo=False, need_wrapup=True)
    mirror.delete_missing_packages = True
    planted = _plant_metadata_release(
        mirror, _MISSING_PACKAGE, "packages/ab/Oreo4-1.0.tar.gz"
    )
    stale_files = _plant_mirror_files(mirror, _STALE_PACKAGE)

    await mirror.sync_packages()

    assert not planted["blob"].exists()
    assert not planted["sidecar"].exists()
    assert not planted["simple"].exists()
    assert planted["metadata"].is_file()
    assert planted["decoy"].read_bytes() == b"leave-this"
    assert mirror.packages_to_sync == packages
    assert mirror.todolist.read_text(encoding="utf-8") == original
    _assert_mirror_files_unchanged(stale_files)


@pytest.mark.asyncio
async def test_delete_missing_packages_skips_unreadable_metadata(
    mirror: BandersnatchMirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_metadata_results(monkeypatch)
    _prepare_todo(
        mirror,
        {_MISSING_PACKAGE: _MISSING_SERIAL},
        cleanup_todo=False,
        need_wrapup=True,
    )
    mirror.delete_missing_packages = True
    files = _plant_mirror_files(mirror, _MISSING_PACKAGE)

    await mirror.sync_packages()

    _assert_mirror_files_unchanged(files)


@pytest.mark.asyncio
async def test_delete_missing_packages_ignores_urls_outside_the_mirror(
    mirror: BandersnatchMirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_metadata_results(monkeypatch)
    _prepare_todo(
        mirror,
        {_MISSING_PACKAGE: _MISSING_SERIAL},
        cleanup_todo=False,
        need_wrapup=True,
    )
    mirror.delete_missing_packages = True
    planted = _plant_metadata_release(
        mirror, _MISSING_PACKAGE, "packages/ab/Oreo4-1.0.tar.gz"
    )
    outside = mirror.homedir / "outside.bin"
    outside.write_bytes(b"outside")
    metadata = json.loads(planted["metadata"].read_text(encoding="utf-8"))
    metadata["releases"]["1.0"].append({
        "filename": "outside.bin",
        "url": "https://files.pythonhosted.org/packages/../../outside.bin",
    })
    planted["metadata"].write_text(json.dumps(metadata), encoding="utf-8")

    await mirror.sync_packages()

    assert outside.read_bytes() == b"outside"
    assert not planted["blob"].exists()
    assert planted["metadata"].is_file()


@pytest.mark.asyncio
async def test_delete_missing_packages_does_not_run_for_sync(
    mirror: BandersnatchMirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_metadata_results(monkeypatch)
    _prepare_todo(
        mirror,
        {_MISSING_PACKAGE: _MISSING_SERIAL},
        cleanup_todo=False,
        need_wrapup=False,
    )
    mirror.delete_missing_packages = True
    planted = _plant_metadata_release(
        mirror, _MISSING_PACKAGE, "packages/ab/Oreo4-1.0.tar.gz"
    )

    await mirror.sync_packages()

    assert planted["blob"].is_file()
    assert planted["simple"].is_file()


@pytest.mark.asyncio
async def test_delete_missing_packages_with_cleanup_todo(
    mirror: BandersnatchMirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_metadata_results(monkeypatch)
    _prepare_todo(
        mirror,
        {_MISSING_PACKAGE: _MISSING_SERIAL, _STALE_PACKAGE: _STALE_SERIAL},
        cleanup_todo=True,
        need_wrapup=True,
    )
    mirror.delete_missing_packages = True
    planted = _plant_metadata_release(
        mirror, _MISSING_PACKAGE, "packages/ab/Oreo4-1.0.tar.gz"
    )
    stale_files = _plant_mirror_files(mirror, _STALE_PACKAGE)

    await mirror.sync_packages()

    assert not planted["blob"].exists()
    assert not planted["simple"].exists()
    assert planted["metadata"].is_file()
    assert _MISSING_PACKAGE not in mirror.packages_to_sync
    assert mirror.packages_to_sync == {_STALE_PACKAGE: _STALE_SERIAL}
    _assert_mirror_files_unchanged(stale_files)


@pytest.mark.asyncio
async def test_delete_missing_packages_hash_index_keeps_sibling(
    mirror: BandersnatchMirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_metadata_results(monkeypatch)
    _prepare_todo(
        mirror,
        {_MISSING_PACKAGE: _MISSING_SERIAL},
        cleanup_todo=False,
        need_wrapup=True,
    )
    mirror.hash_index = True
    mirror.delete_missing_packages = True
    planted = _plant_metadata_release(
        mirror, _MISSING_PACKAGE, "packages/ab/Oreo4-1.0.tar.gz"
    )
    sibling = mirror.webdir / "simple" / "o" / "other" / "index.html"
    sibling.parent.mkdir(parents=True, exist_ok=True)
    sibling.write_bytes(b"sibling")

    await mirror.sync_packages()

    assert not planted["simple"].exists()
    assert sibling.read_bytes() == b"sibling"
    assert planted["metadata"].is_file()


def test_delete_missing_packages_skips_absent_and_malformed_metadata(
    mirror: BandersnatchMirror,
) -> None:
    """No JSON, identical names, and unusable JSON delete nothing."""
    same_name = Package("oreo4")
    assert same_name.name == same_name.raw_name
    assert mirror._simple_dirs_for_missing_package(same_name) == [
        mirror.simple_directory(same_name)
    ]
    mirror._delete_missing_package_files(same_name)

    metadata_path = mirror.json_file(same_name.name)
    metadata_path.parent.mkdir(parents=True, exist_ok=True)
    metadata_path.write_text("{", encoding="utf-8")
    mirror._delete_missing_package_files(same_name)
    assert metadata_path.is_file()

    metadata_path.write_text(json.dumps(["not-an-object"]), encoding="utf-8")
    mirror._delete_missing_package_files(same_name)
    metadata_path.write_text(json.dumps({"info": {"name": "oreo4"}}), encoding="utf-8")
    mirror._delete_missing_package_files(same_name)
    assert metadata_path.read_text(encoding="utf-8").startswith("{")


def test_delete_missing_packages_reads_raw_metadata_and_skips_bad_entries(
    mirror: BandersnatchMirror,
) -> None:
    """A differing raw name is the metadata key, and bad release entries are skipped."""
    package = Package("Oreo.4")
    assert package.name == "oreo-4"
    assert package.raw_name == "Oreo.4"
    canonical_json = mirror.json_file(package.name)
    canonical_json.mkdir(parents=True)
    metadata_path = mirror.json_file(package.raw_name)
    blob = mirror.webdir / "packages" / "ab" / "Oreo.4-1.0.tar.gz"
    sidecar = blob.with_name(f"{blob.name}.metadata")
    simple = mirror.simple_directory(package) / "index.html"
    raw_simple = mirror.webdir / "simple" / package.raw_name / "index.html"
    for path in (metadata_path, blob, sidecar, simple, raw_simple):
        path.parent.mkdir(parents=True, exist_ok=True)
    metadata_path.write_text(
        json.dumps({
            "releases": {
                "skip-not-a-list": "nope",
                "1.0": [
                    "not-a-dict",
                    {"filename": "missing-url"},
                    {"url": None},
                    {"url": "ftp://files.pythonhosted.org/packages/ab/x.tar.gz"},
                    {"url": "https://files.pythonhosted.org"},
                    {
                        "url": (
                            "https://files.pythonhosted.org/packages/ab/Oreo.4-1.0.tar.gz"
                        )
                    },
                ],
            }
        }),
        encoding="utf-8",
    )
    blob.write_bytes(b"release-blob")
    sidecar.write_bytes(b"core-metadata")
    simple.write_bytes(b"simple")
    raw_simple.write_bytes(b"raw-simple")

    mirror._delete_missing_package_files(package)

    assert not blob.exists()
    assert not sidecar.exists()
    assert not simple.exists()
    assert not raw_simple.exists()
    assert metadata_path.is_file()
    assert canonical_json.is_dir()


def test_release_blob_path_rejects_a_resolved_path_outside_the_mirror(
    mirror: BandersnatchMirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_resolve = Path.resolve

    def resolve(self: Path, *args: Any, **kwargs: Any) -> Path:
        if self.name == "secret.bin":
            return real_resolve(mirror.homedir / "secret.bin")
        return real_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve)
    assert (
        mirror._release_blob_path(
            "https://files.pythonhosted.org/packages/ab/secret.bin"
        )
        is None
    )


def test_delete_missing_packages_does_not_remove_directories(
    mirror: BandersnatchMirror,
) -> None:
    """A release URL that names a directory must not be removed recursively."""
    package = Package("oreo4")
    metadata_path = mirror.json_file(package.name)
    blob = mirror.webdir / "packages" / "ab" / "oreo4-1.0.tar.gz"
    sidecar = blob.with_name(f"{blob.name}.metadata")
    no_sidecar = mirror.webdir / "packages" / "ab" / "noside.tar.gz"
    missing_sidecar = mirror.webdir / "packages" / "ab" / "missing.tar.gz.metadata"
    prefix_keep = mirror.webdir / "packages" / "ab" / "keep.bin"
    packages_keep = mirror.webdir / "packages" / "keep.bin"
    root_keep = mirror.webdir / "keep.bin"
    other_simple = mirror.webdir / "simple" / "other" / "index.html"
    simple = mirror.simple_directory(package) / "index.html"
    for path in (
        metadata_path,
        blob,
        sidecar,
        no_sidecar,
        missing_sidecar,
        prefix_keep,
        packages_keep,
        root_keep,
        other_simple,
        simple,
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
    metadata_path.write_text(
        json.dumps({
            "releases": {
                "1.0": [
                    {"url": "https://files.pythonhosted.org/"},
                    {"url": "https://files.pythonhosted.org/packages/"},
                    {"url": "https://files.pythonhosted.org/packages"},
                    {"url": "https://files.pythonhosted.org/packages/ab"},
                    {"url": "https://files.pythonhosted.org/simple/oreo4/index.html"},
                    {
                        "url": (
                            "https://files.pythonhosted.org/packages/ab/"
                            "oreo4-1.0.tar.gz"
                        )
                    },
                    {"url": "https://files.pythonhosted.org/packages/ab/noside.tar.gz"},
                    {
                        "url": (
                            "https://files.pythonhosted.org/packages/ab/"
                            "missing.tar.gz"
                        )
                    },
                ]
            }
        }),
        encoding="utf-8",
    )
    blob.write_bytes(b"release-blob")
    sidecar.write_bytes(b"core-metadata")
    no_sidecar.write_bytes(b"no-sidecar")
    missing_sidecar.write_bytes(b"orphan-sidecar")
    prefix_keep.write_bytes(b"prefix")
    packages_keep.write_bytes(b"packages")
    root_keep.write_bytes(b"root")
    other_simple.write_bytes(b"other-simple")
    simple.write_bytes(b"simple")

    mirror._delete_missing_package_files(package)

    assert not blob.exists()
    assert not sidecar.exists()
    assert not no_sidecar.exists()
    assert not missing_sidecar.exists()
    assert prefix_keep.is_file()
    assert packages_keep.is_file()
    assert root_keep.is_file()
    assert other_simple.is_file()
    assert (mirror.webdir / "packages").is_dir()
    assert (mirror.webdir / "packages" / "ab").is_dir()
    assert not simple.exists()
    assert metadata_path.is_file()
    for url in (
        "https://files.pythonhosted.org/",
        "https://files.pythonhosted.org/packages/",
        "https://files.pythonhosted.org/packages",
        "https://files.pythonhosted.org/simple/oreo4/index.html",
    ):
        assert mirror._release_blob_path(url) is None


def _package_file_url(*parts: str) -> str:
    return "https://files.example.test/packages/" + "/".join(parts)


def test_file_url_to_local_path_stays_inside_the_mirror(
    mirror: BandersnatchMirror,
) -> None:
    """A normal release file URL stays strictly inside the mirror."""
    web_root = mirror.webdir.resolve()
    mirror_root = mirror.homedir.resolve()
    packages_root = (web_root / "packages").resolve()
    for url, name in (
        (_package_file_url("ab", "pkg-1.0.whl"), "pkg-1.0.whl"),
        (_package_file_url("ab", "pkg-1.0.whl.metadata"), "pkg-1.0.whl.metadata"),
    ):
        path = mirror._file_url_to_local_path(url)
        resolved = path.resolve()
        assert resolved.is_relative_to(mirror_root)
        assert resolved.is_relative_to(packages_root)
        assert resolved != packages_root
        assert resolved != mirror_root
        assert resolved.name == name
        assert path == mirror.webdir / "packages" / "ab" / name


def test_file_url_to_local_path_rejects_paths_outside_the_mirror(
    mirror: BandersnatchMirror,
) -> None:
    """Release file URLs that leave the mirror, or name a directory, are refused."""
    kept = mirror.webdir / "simple" / "keep.html"
    kept.parent.mkdir(parents=True, exist_ok=True)
    kept.write_bytes(b"keep")
    parent = ".."
    encoded_parent = "%2e%2e"
    refused = [
        "https://files.example.test/simple/pkg/index.html",
        "https://files.example.test/packages",
        _package_file_url("ab", "pkg-1.0.whl") + "/",
        _package_file_url(parent, parent),
        _package_file_url(parent, "simple", "keep.html"),
        _package_file_url("."),
        _package_file_url(
            encoded_parent, encoded_parent, encoded_parent, "neighbor.bin"
        ),
    ]
    for url in refused:
        with pytest.raises(RuntimeError, match="invalid download URL"):
            mirror._file_url_to_local_path(url)
        assert utils.local_release_file_path(mirror.webdir, url) is None
    assert kept.read_bytes() == b"keep"
    assert mirror.homedir.is_dir()
    assert (mirror.webdir / "packages").is_dir()


if __name__ == "__main__":
    pytest.main(sys.argv)


async def _sync_wanted(
    mirror: BandersnatchMirror, *wanted: str, blocked: str = ""
) -> list[str]:
    """Run an incremental sync with nothing changed upstream, and return the
    packages it synced."""
    plugin = mock.Mock(wanted_requirements=[Requirement(w) for w in wanted])
    plugin.filter.side_effect = lambda metadata: metadata["info"]["name"] != blocked
    mirror.filters = mock.Mock()
    mirror.filters.filter_project_plugins.return_value = [plugin]
    for kind in ("release", "metadata", "release_file"):
        getattr(mirror.filters, f"filter_{kind}_plugins").return_value = []
    mirror.master.changed_packages = mock.AsyncMock(return_value={})  # type: ignore
    mirror.master.all_packages = mock.AsyncMock(  # type: ignore
        return_value={"H11": 4, "idna": 3}
    )
    synced = []

    async def process_package(package: Package) -> None:
        synced.append(package.name)
        mirror.record_finished_package(package.raw_name)

    with (
        mock.patch.object(mirror, "process_package", process_package),
        mock.patch.object(Package, "update_metadata", mock.AsyncMock()),
    ):
        await mirror.synchronize()
    return synced


@pytest.mark.asyncio
async def test_incremental_sync_adds_new_wanted_packages(
    mirror: BandersnatchMirror,
) -> None:
    """Dependencies new on the resolved allowlist are synced even if they
    didn't change upstream since the last sync."""
    mirror.synced_serial = 5
    assert await _sync_wanted(mirror, "h11", "idna==3.9") == ["h11", "idna"]
    assert mirror.synced_serial == 5
    # Nothing new
    assert await _sync_wanted(mirror, "h11", "idna==3.9") == []
    # A new package, and another version of a known one
    assert await _sync_wanted(mirror, "h11", "idna==3.10", "six") == ["idna", "six"]
    # Off and on again: updates may have been missed in between
    assert await _sync_wanted(mirror) == []
    assert not mirror.wanted_file.exists()
    assert await _sync_wanted(mirror, "h11") == ["h11"]


@pytest.mark.asyncio
async def test_wanted_packages_are_queued_at_their_serial(
    mirror: BandersnatchMirror,
) -> None:
    """So that metadata older than that is retried as stale."""
    mirror.synced_serial = 5
    with mock.patch.object(mirror, "sync_packages", mock.AsyncMock()):
        await _sync_wanted(mirror, "h11", "gone")
    assert mirror.packages_to_sync == {"h11": 4, "gone": 0}
    assert mirror.target_serial == 5


@pytest.mark.asyncio
async def test_unblocked_wanted_package_is_synced(mirror: BandersnatchMirror) -> None:
    mirror.synced_serial = 5
    assert await _sync_wanted(mirror, "h11", "idna", blocked="idna") == ["h11"]
    assert await _sync_wanted(mirror, "h11", "idna", blocked="idna") == []
    # The full index is only fetched when there is something new to sync
    mirror.master.all_packages.assert_not_awaited()  # type: ignore
    assert await _sync_wanted(mirror, "h11", "idna") == ["idna"]


@pytest.mark.asyncio
async def test_failed_sync_retries_wanted_packages(mirror: BandersnatchMirror) -> None:
    mirror.synced_serial = 5
    mirror.errors = True
    assert await _sync_wanted(mirror, "h11") == ["h11"]
    assert not mirror.wanted_file.exists()
    mirror.errors = False
    assert await _sync_wanted(mirror, "h11") == ["h11"]
    assert await _sync_wanted(mirror, "h11") == []


@pytest.mark.asyncio
async def test_resumed_sync_adds_wanted_packages(mirror: BandersnatchMirror) -> None:
    mirror.todolist.write_text("7\nfoo 7")
    assert await _sync_wanted(mirror, "h11", "foo") == ["foo", "h11"]
    assert mirror.synced_serial == 7


@pytest.mark.asyncio
@pytest.mark.parametrize("content", ["not json", "[]"])
async def test_unreadable_wanted_file_is_ignored(
    mirror: BandersnatchMirror, content: str
) -> None:
    mirror.synced_serial = 5
    mirror.wanted_file.write_text(content)
    assert await _sync_wanted(mirror, "h11") == ["h11"]
