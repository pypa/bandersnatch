import asyncio
import configparser
import logging
import sys
import tempfile
import unittest.mock as mock
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

import bandersnatch.mirror
import bandersnatch.storage
from bandersnatch.configuration import Singleton
from bandersnatch.main import main
from bandersnatch.simple import InvalidDigestFormat, SimpleFormat

if TYPE_CHECKING:
    from pytest_mock import MockerFixture
    from s3path import S3Path

    from bandersnatch.mirror import BandersnatchMirror


async def empty_dict(*args: Any, **kwargs: Any) -> dict:
    return {}


@pytest.fixture
def reset_config_singleton(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reset the singleton BandersnatchConfig instance"""
    monkeypatch.setattr(Singleton, "_instances", {})


# Use the above fixture for every test function in the current module
pytestmark = pytest.mark.usefixtures("reset_config_singleton")


def test_main_help(capfd: pytest.CaptureFixture[str]) -> None:
    sys.argv = ["bandersnatch", "--help"]
    with pytest.raises(SystemExit):
        main(asyncio.new_event_loop())
    out, err = capfd.readouterr()
    assert out.startswith("usage: bandersnatch")
    assert "" == err


@pytest.mark.parametrize("config_exists", [True, False])
def test_main_requires_command(
    capfd: pytest.CaptureFixture[str], tmp_path: Path, config_exists: bool
) -> None:
    config_path = tmp_path / "bandersnatch.conf"
    if config_exists:
        config_path.write_text("[mirror]\n")
    sys.argv = ["bandersnatch", "--debug", "-c", str(config_path)]
    with pytest.raises(SystemExit) as excinfo:
        main(asyncio.new_event_loop())
    assert excinfo.value.code == 2
    assert "the following arguments are required" in capfd.readouterr().err
    assert config_path.exists() == config_exists


def test_main_create_config(caplog: pytest.LogCaptureFixture, tmpdir: Path) -> None:
    sys.argv = ["bandersnatch", "-c", str(tmpdir / "bandersnatch.conf"), "mirror"]
    assert main(asyncio.new_event_loop()) == 1
    assert "creating default config" in caplog.text
    conf_path = Path(tmpdir) / "bandersnatch.conf"
    assert conf_path.exists()


def test_main_cant_create_config(
    caplog: pytest.LogCaptureFixture, tmpdir: Path
) -> None:
    sys.argv = [
        "bandersnatch",
        "-c",
        str(tmpdir / "foo" / "bandersnatch.conf"),
        "mirror",
    ]
    assert main(asyncio.new_event_loop()) == 1
    assert "creating default config" in caplog.text
    assert "Could not create config file" in caplog.text
    conf_path = Path(tmpdir) / "bandersnatch.conf"
    assert not conf_path.exists()


def test_main_reads_config_values(mirror_mock: mock.MagicMock, tmpdir: Path) -> None:
    base_config_path = Path(bandersnatch.__file__).parent / "unittest.conf"
    diff_file = Path(tmpdir) / "srv/pypi/mirrored-files"
    config_lines = [
        (
            f"diff-file = {diff_file.as_posix()}\n"
            if line.startswith("diff-file")
            else line
        )
        for line in base_config_path.read_text().splitlines()
    ]
    config_path = tmpdir / "unittest.conf"
    config_path.write_text("\n".join(config_lines), encoding="utf-8")
    sys.argv = ["bandersnatch", "-c", str(config_path), "mirror"]
    assert config_path.exists()
    main(asyncio.new_event_loop())
    (homedir, master), kwargs = mirror_mock.call_args_list[0]

    assert Path("/srv/pypi") == homedir
    assert isinstance(master, bandersnatch.master.Master)
    assert {
        "stop_on_error": False,
        "hash_index": False,
        "workers": 3,
        "root_uri": "",
        "json_save": False,
        "digest_name": "sha256",
        "keep_index_versions": 0,
        "release_files_save": True,
        "core_metadata_save": True,
        "storage_backend": "filesystem",
        "diff_append_epoch": False,
        "diff_full_path": diff_file,
        "cleanup": False,
        "cleanup_todo": False,
        "delete_missing_packages": False,
        "compare_method": "hash",
        "download_mirror": "",
        "download_mirror_no_fallback": False,
        "simple_format": SimpleFormat.ALL,
        "preview": None,
    } == kwargs


def _write_mirror_config(tmpdir: Path, cleanup_todo: str | None = None) -> Path:
    base_config_path = Path(bandersnatch.__file__).parent / "unittest.conf"
    diff_file = Path(tmpdir) / "srv/pypi/mirrored-files"
    config_lines: list[str] = []
    for line in base_config_path.read_text().splitlines():
        if line.startswith("diff-file"):
            line = f"diff-file = {diff_file.as_posix()}"
        config_lines.append(line)
        if cleanup_todo is not None and line.startswith("stop-on-error"):
            config_lines.append(f"cleanup_todo = {cleanup_todo}")
    config_path = tmpdir / "unittest.conf"
    config_path.write_text("\n".join(config_lines) + "\n", encoding="utf-8")
    return config_path


def test_main_cleanup_todo_cli_overrides_config(
    mirror_mock: mock.MagicMock, tmpdir: Path
) -> None:
    config_path = _write_mirror_config(tmpdir, "false")
    sys.argv = ["bandersnatch", "-c", str(config_path), "mirror", "--cleanup-todo"]
    main(asyncio.new_event_loop())
    _, kwargs = mirror_mock.call_args_list[0]
    assert kwargs["cleanup_todo"] is True


def test_main_cleanup_todo_from_config(
    mirror_mock: mock.MagicMock, tmpdir: Path
) -> None:
    config_path = _write_mirror_config(tmpdir, "true")
    sys.argv = ["bandersnatch", "-c", str(config_path), "mirror"]
    main(asyncio.new_event_loop())
    _, kwargs = mirror_mock.call_args_list[0]
    assert kwargs["cleanup_todo"] is True


def test_main_reads_custom_config_values(
    mirror_mock: "BandersnatchMirror", logging_mock: mock.MagicMock, customconfig: Path
) -> None:
    conffile = str(customconfig / "bandersnatch.conf")
    sys.argv = ["bandersnatch", "-c", conffile, "mirror"]
    main(asyncio.new_event_loop())
    log_config, _kwargs = logging_mock.call_args_list[0]
    assert log_config == ((customconfig / "bandersnatch-log.conf"),)


def test_main_throws_exception_on_unsupported_digest_name(
    customconfig: Path,
) -> None:
    conffile = str(customconfig / "bandersnatch.conf")
    parser = configparser.ConfigParser()
    parser.read(conffile)
    parser["mirror"]["digest_name"] = "foobar"
    del parser["mirror"]["log-config"]
    with open(conffile, "w") as fp:
        parser.write(fp)
    sys.argv = ["bandersnatch", "-c", conffile, "mirror"]

    with pytest.raises(InvalidDigestFormat) as e:
        main(asyncio.new_event_loop())

    assert "foobar is not a valid" in str(e.value)


@pytest.fixture
def customconfig(tmpdir: Path) -> Path:
    default_path = Path(bandersnatch.__file__).parent / "unittest.conf"
    with default_path.open("r") as dfp:
        config = dfp.read()
    config = config.replace("/srv/pypi", str(tmpdir / "pypi"))
    with open(str(tmpdir / "bandersnatch.conf"), "w") as f:
        f.write(config)
    config = config.replace("; log-config", "log-config")
    config = config.replace(
        "/etc/bandersnatch-log.conf", str(tmpdir / "bandersnatch-log.conf")
    )
    with open(str(tmpdir / "bandersnatch.conf"), "w") as f:
        f.write(config)
    return tmpdir


def _write_force_check_config(tmpdir: Path) -> Path:
    """Write a config based on unittest.conf with the mirror directory pointed
    at *tmpdir* so the status file lives somewhere writable for the test."""
    base_config_path = Path(bandersnatch.__file__).parent / "unittest.conf"
    config_lines = [
        (
            f"directory = {Path(tmpdir).as_posix()}"
            if line.startswith("directory =")
            else line
        )
        for line in base_config_path.read_text().splitlines()
    ]
    config_path = Path(tmpdir) / "unittest.conf"
    config_path.write_text("\n".join(config_lines), encoding="utf-8")
    return config_path


def test_main_force_check_resets_status_in_place(
    mocker: "MockerFixture", caplog: pytest.LogCaptureFixture, tmpdir: Path
) -> None:
    """`mirror --force-check` should reset the serial to 0 *via the storage
    backend* (so non-local backends like S3 work), not shutil.move() the file to
    a local /tmp path. Regression test for #2278."""
    mirror_coro = mocker.patch(
        "bandersnatch.mirror.mirror", new_callable=mock.AsyncMock, return_value=0
    )
    config_path = _write_force_check_config(tmpdir)
    status_file = Path(tmpdir) / "status"
    status_file.write_text("12345", encoding="ascii")
    # Keep the old move destination separate from the mirror and other tests.
    scratch = Path(tmpdir) / "scratch"
    scratch.mkdir()
    mocker.patch.object(tempfile, "tempdir", str(scratch))
    tmp_status_file = scratch / "status"

    sys.argv = ["bandersnatch", "-c", str(config_path), "mirror", "--force-check"]
    caplog.set_level(logging.DEBUG, logger="bandersnatch.main")
    main(asyncio.new_event_loop())

    # Status file stays in place and is reset to 0, rather than being moved away.
    assert status_file.exists()
    assert status_file.read_text(encoding="ascii") == "0"
    assert not tmp_status_file.exists()
    assert "was reset to serial 0 (from 12345)" in caplog.text
    mirror_coro.assert_awaited_once()


def test_main_force_check_no_status_file(
    mocker: "MockerFixture", caplog: pytest.LogCaptureFixture, tmpdir: Path
) -> None:
    """With no existing status file, force-check should log and proceed to a
    full sync without error."""
    mirror_coro = mocker.patch(
        "bandersnatch.mirror.mirror", new_callable=mock.AsyncMock, return_value=0
    )
    config_path = _write_force_check_config(tmpdir)
    status_file = Path(tmpdir) / "status"
    assert not status_file.exists()

    sys.argv = ["bandersnatch", "-c", str(config_path), "mirror", "--force-check"]
    main(asyncio.new_event_loop())

    assert not status_file.exists()
    assert "Full sync will occur" in caplog.text
    mirror_coro.assert_awaited_once()


def test_main_force_check_cannot_remove_todo(
    mocker: "MockerFixture", caplog: pytest.LogCaptureFixture, tmpdir: Path
) -> None:
    """A todo list that can't be deleted is logged, and the sync goes on."""
    mirror_coro = mocker.patch(
        "bandersnatch.mirror.mirror", new_callable=mock.AsyncMock, return_value=0
    )
    mocker.patch(
        "bandersnatch_storage_plugins.filesystem.FilesystemStorage.delete_file",
        side_effect=PermissionError("locked"),
    )
    config_path = _write_force_check_config(tmpdir)
    (Path(tmpdir) / "todo").write_text("34\nfrom-todo 33", encoding="ascii")

    sys.argv = ["bandersnatch", "-c", str(config_path), "mirror", "--force-check"]
    main(asyncio.new_event_loop())

    assert "Could not remove todo list" in caplog.text
    mirror_coro.assert_awaited_once()


@pytest.mark.parametrize("force_check", [False, True], ids=["resumed", "forced"])
@pytest.mark.parametrize(
    "storage", ["filesystem", pytest.param("s3", marks=pytest.mark.s3)]
)
def test_mirror_with_unfinished_todo(
    tmp_path: Path,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    mocker: "MockerFixture",
    package_json: dict[str, Any],
    storage: str,
    force_check: bool,
) -> None:
    root = tmp_path / "mirror"
    if storage == "s3":
        root = request.getfixturevalue("s3_mock")
    else:
        root.mkdir()
    request.getfixturevalue("reset_storage_plugins")
    config_path = tmp_path / "bandersnatch.conf"
    config_path.write_text(
        f"[mirror]\ndirectory = {root}\nstorage-backend = {storage}\n"
        "release-files = false\n[s3]\nregion_name = us-east-1\n"
    )
    (root / "generation").write_text("5")
    (root / "status").write_text("32")
    (root / "todo").write_text("34\nfrom-todo 33")
    mocker.patch(
        "bandersnatch.master.Master.all_packages",
        return_value={"foo": 40, "from-todo": 33},
    )
    metadata = mocker.patch(
        "bandersnatch.master.Master.get_package_metadata", return_value=package_json
    )
    argv = ["bandersnatch", "-c", str(config_path), "mirror"]
    if force_check:
        argv.append("--force-check")
    monkeypatch.setattr(sys, "argv", argv)

    assert main() == 0

    synced = {call.args[0] for call in metadata.await_args_list}
    assert synced == ({"foo", "from-todo"} if force_check else {"from-todo"})
    assert (root / "status").read_text() == ("40" if force_check else "34")
    assert not (root / "todo").exists()


@pytest.mark.s3
@pytest.mark.parametrize("force_check", [False, True], ids=["incremental", "forced"])
def test_mirror_uses_s3_serial(
    tmp_path: Path,
    s3_mock: "S3Path",
    reset_storage_plugins: None,
    monkeypatch: pytest.MonkeyPatch,
    mocker: "MockerFixture",
    force_check: bool,
) -> None:
    config_path = tmp_path / "bandersnatch.conf"
    config_path.write_text(
        f"[mirror]\ndirectory = {s3_mock}\nstorage-backend = s3\n"
        "[s3]\nregion_name = us-east-1\n"
    )
    (s3_mock / "generation").write_text("5")
    (s3_mock / "status").write_text("12345")
    all_packages = mocker.patch(
        "bandersnatch.master.Master.all_packages", return_value={}
    )
    changes = mocker.patch(
        "bandersnatch.master.Master.changed_packages", return_value={}
    )
    argv = ["bandersnatch", "-c", str(config_path), "mirror"]
    if force_check:
        argv.append("--force-check")
    monkeypatch.setattr(sys, "argv", argv)

    assert main() == 0

    if force_check:
        all_packages.assert_awaited_once_with()
        changes.assert_not_awaited()
    else:
        changes.assert_awaited_once_with(12345)
        all_packages.assert_not_awaited()
