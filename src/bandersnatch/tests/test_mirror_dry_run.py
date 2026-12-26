import logging
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, call

import pytest

from bandersnatch.configuration import Singleton
from bandersnatch.errors import PackageNotFound
from bandersnatch.main import main
from bandersnatch.master import Master

if TYPE_CHECKING:
    from s3path import S3Path


@pytest.fixture(autouse=True)
def reset_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Singleton, "_instances", {})
    monkeypatch.setattr(
        Master, "get", lambda *a, **kw: pytest.fail("Unexpected upstream request")
    )


@pytest.mark.parametrize("force", [False, True])
def test_preview_mirror(
    tmp_path: Path,
    package_json: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    force: bool,
) -> None:
    root = tmp_path / "mirror"
    root.mkdir()
    (root / "generation").write_text("5")
    (root / "status").write_text("8")
    diff = tmp_path / "diff"
    diff.write_text("previous run")
    config = tmp_path / "bandersnatch.conf"
    config.write_text(
        f"[mirror]\ndirectory = {root}\ndiff-file = {diff}\n"
        "json = true\ncompare-method = stat\n[plugins]\nenabled =\n"
        "    allowlist_project\n    allowlist_release\n"
        "    regex_project_metadata\n    regex_release_file_metadata\n"
        "[allowlist]\npackages =\n    foo==0.1\n    filtered-meta\n"
        "[regex_project_metadata]\nany:info.name = Foo\n"
        "[regex_release_file_metadata]\nnone:release_file.filename = filtered-file\n"
    )
    releases = package_json["releases"]
    releases["0.1"][1]["core-metadata"] = {"sha256": "0" * 64}
    releases["9.0"] = [
        dict(
            releases["0.1"][1],
            filename="excluded.whl",
            url="https://example.org/packages/excluded.whl",
        )
    ]
    releases["0.1"].append(
        dict(
            releases["0.1"][1],
            filename="filtered-file.whl",
            url="https://example.org/packages/filtered-file.whl",
        )
    )
    # An outdated timestamp but matching content would be repaired by a real sync.
    current = root / "web/packages/any/f/foo/foo.zip"
    current.parent.mkdir(parents=True)
    current.touch()
    corrupt = root / "web/packages/2.7/f/foo/foo.whl"
    corrupt.parent.mkdir(parents=True)
    corrupt.write_bytes(b"corrupt")
    # A full preview must find foo even when only another project has local JSON.
    local_json = root / "web/json"
    local_json.mkdir()
    (local_json / "filtered-meta").write_text('{"info": {"name": "filtered-meta"}}')
    paths = list(root.rglob("*"))
    before = {p: p.stat().st_mtime_ns for p in paths}
    projects = {"foo": 9, "ignored": 10, "filtered-meta": 11}
    all_packages = AsyncMock(return_value=projects)
    changes = AsyncMock(return_value=projects)
    metadata = AsyncMock(
        side_effect=lambda name, serial: (
            package_json if name == "foo" else {"info": {"name": "filtered-meta"}}
        )
    )
    monkeypatch.setattr(Master, "all_packages", all_packages)
    monkeypatch.setattr(Master, "changed_packages", changes)
    monkeypatch.setattr(Master, "get_package_metadata", metadata)

    argv = ["bandersnatch", "-c", str(config), "mirror", "--dry-run"]
    if force:
        argv.append("--force-check")
    monkeypatch.setattr(sys, "argv", argv)
    caplog.set_level(logging.INFO)
    assert main() == 0
    if force:
        all_packages.assert_awaited_once_with()
        changes.assert_not_awaited()
    else:
        changes.assert_awaited_once_with(8)
        all_packages.assert_not_awaited()
    assert metadata.await_count == 2
    metadata.assert_has_awaits(
        [call("filtered-meta", serial=11), call("foo", serial=9)], any_order=True
    )
    # Each pending path is its own log record, so a redirected log is a manifest.
    messages = [r.getMessage() for r in caplog.records]
    corrupt_path = str(corrupt.relative_to(root))
    assert f"[DRY RUN]   {corrupt_path}" in messages
    assert f"[DRY RUN]   {corrupt_path}.metadata" in messages
    assert "[DRY RUN] foo: 2 files (12.06 KiB known)" in messages
    assert (
        "projects=1, files=2, known bytes=12345 (12.06 KiB), "
        "files with unknown size=1" in caplog.text
    )
    # A dry run reports what a real sync would do, not what it is doing.
    assert "would re-download" in caplog.text
    assert "will re-download" not in caplog.text
    assert "excluded.whl" not in caplog.text
    assert "filtered-file.whl" not in caplog.text
    assert {p: p.stat().st_mtime_ns for p in root.rglob("*")} == before
    assert corrupt.read_bytes() == b"corrupt"
    assert diff.read_text() == "previous run"


def test_preview_empty_mirror_and_missing_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "absent"
    config = tmp_path / "mirror.conf"
    config.write_text(f"[mirror]\ndirectory = {root}\ndelete_missing_packages = true\n")
    monkeypatch.setattr(Master, "all_packages", AsyncMock(return_value={"gone": 2}))
    monkeypatch.setattr(
        Master, "get_package_metadata", AsyncMock(side_effect=PackageNotFound("gone"))
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["bandersnatch", "-c", str(config), "mirror", "--dry-run", "--cleanup-todo"],
    )
    caplog.set_level(logging.INFO)
    assert main() == 0
    assert "projects=0, files=0" in caplog.text
    assert not root.exists()


@pytest.mark.parametrize(
    ("generation", "todo", "force", "expected"),
    [
        ("5", "34\nfrom-todo 33\n", False, "from-todo"),
        ("5", "34\nfrom-todo 33\n", True, "full"),
        ("5", "inconsistent\n", False, "incremental"),
        ("4", "34\nfrom-todo 33\n", False, "full"),
    ],
)
def test_preview_existing_state(
    tmp_path: Path,
    package_json: dict,
    monkeypatch: pytest.MonkeyPatch,
    generation: str,
    todo: str,
    force: bool,
    expected: str,
) -> None:
    config = tmp_path / "bandersnatch.conf"
    config.write_text(f"[mirror]\ndirectory = {tmp_path}\nrelease-files = false\n")
    state = {"generation": generation, "status": "32", "todo": todo}
    for name, value in state.items():
        (tmp_path / name).write_text(value)
    changes = AsyncMock(return_value={"incremental": 33})
    all_packages = AsyncMock(return_value={"full": 33})
    metadata = AsyncMock(return_value=package_json)
    monkeypatch.setattr(Master, "changed_packages", changes)
    monkeypatch.setattr(Master, "all_packages", all_packages)
    monkeypatch.setattr(Master, "get_package_metadata", metadata)
    argv = ["bandersnatch", "-c", str(config), "mirror", "--dry-run"]
    if force:
        argv.append("--force-check")
    monkeypatch.setattr(sys, "argv", argv)
    assert main() == 0
    metadata.assert_awaited_once_with(expected, serial=33)
    if expected == "incremental":
        changes.assert_awaited_once_with(32)
    elif expected == "full":
        all_packages.assert_awaited_once_with()
    else:
        changes.assert_not_awaited()
        all_packages.assert_not_awaited()
    assert {name: (tmp_path / name).read_text() for name in state} == state
    assert not (tmp_path / "web").exists()


def test_preview_incomplete_on_invalid_metadata(
    tmp_path: Path,
    package_json: dict,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = tmp_path / "bandersnatch.conf"
    config.write_text(f"[mirror]\ndirectory = {tmp_path / 'mirror'}\n")
    del package_json["releases"]["0.1"][1]["size"]
    monkeypatch.setattr(Master, "all_packages", AsyncMock(return_value={"foo": 9}))
    monkeypatch.setattr(
        Master, "get_package_metadata", AsyncMock(return_value=package_json)
    )
    monkeypatch.setattr(
        sys, "argv", ["bandersnatch", "-c", str(config), "mirror", "--dry-run"]
    )
    caplog.set_level(logging.INFO)
    assert main() == 1
    assert (
        "Incomplete download estimate: projects=1, files=1, known bytes=0"
        in caplog.text
    )
    assert not (tmp_path / "mirror").exists()


@pytest.mark.s3
def test_preview_s3_is_read_only(
    tmp_path: Path,
    package_json: dict,
    s3_mock: "S3Path",
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from botocore.client import BaseClient

    config = tmp_path / "bandersnatch.conf"
    config.write_text(
        f"[mirror]\ndirectory = {s3_mock}\nstorage-backend = s3\ncompare-method = stat\n"
        "[s3]\nregion_name = us-east-1\n"
    )
    (s3_mock / "generation").write_text("5")
    (s3_mock / "status").write_text("8")
    (s3_mock / "web/packages/any/f/foo/foo.zip").write_bytes(b"")
    (s3_mock / "web/packages/2.7/f/foo/foo.whl").write_bytes(b"corrupt")
    check = BaseClient._make_api_call

    def read_only(client: BaseClient, operation: str, params: dict) -> Any:
        if not operation.startswith(("Get", "Head", "List")):
            pytest.fail(f"S3 write attempted during preview: {operation}")
        return check(client, operation, params)

    monkeypatch.setattr(BaseClient, "_make_api_call", read_only)
    monkeypatch.setattr(Master, "all_packages", AsyncMock(return_value={"foo": 9}))
    monkeypatch.setattr(
        Master, "get_package_metadata", AsyncMock(return_value=package_json)
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["bandersnatch", "-c", str(config), "mirror", "--force-check", "--dry-run"],
    )
    caplog.set_level(logging.INFO)
    assert main() == 0
    assert "projects=1, files=1, known bytes=12345" in caplog.text
    assert (s3_mock / "status").read_text() == "8"


def test_preview_missing_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "missing.conf"
    monkeypatch.setattr(
        sys, "argv", ["bandersnatch", "-c", str(config), "mirror", "--dry-run"]
    )
    assert main() == 1
    assert not config.exists()


def test_preview_resolves_dependencies_without_writing(
    tmp_path: Path,
    package_json: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """mirror --dry-run resolves the allowlist's dependencies in memory, but
    writes neither the resolver cache nor resolver_output_file."""
    from bandersnatch import resolver

    resolver.clear_memo()
    calls = []

    class FakeUv:
        def resolve(
            self, requirements: Any, python_versions: Any, platforms: Any
        ) -> Any:
            calls.append([str(r) for r in requirements])
            return resolver.ResolutionResult(
                deps=[
                    resolver.ResolvedDep("foo", "0.1"),
                    resolver.ResolvedDep("bar", "1.0", ("foo",)),
                ]
            )

    monkeypatch.setattr(
        resolver,
        "find_uv",
        lambda path=None: (Path("/fake/uv"), resolver.MIN_UV_VERSION),
    )
    monkeypatch.setattr(resolver, "UvResolver", lambda *a, **kw: FakeUv())
    root = tmp_path / "mirror"
    root.mkdir()
    (root / "generation").write_text("5")
    (root / "status").write_text("8")
    output = tmp_path / "resolved.txt"
    config = tmp_path / "bandersnatch.conf"
    config.write_text(
        f"[mirror]\ndirectory = {root}\n[plugins]\nenabled =\n"
        "    allowlist_project\n    allowlist_release\n"
        "[allowlist]\npackages =\n    foo\nresolve_dependencies = true\n"
        f"resolver_output_file = {output}\n"
    )
    monkeypatch.setattr(Master, "changed_packages", AsyncMock(return_value={"foo": 9}))
    monkeypatch.setattr(
        Master, "all_packages", AsyncMock(return_value={"foo": 9, "bar": 3})
    )
    monkeypatch.setattr(
        Master, "get_package_metadata", AsyncMock(return_value=package_json)
    )
    monkeypatch.setattr(
        sys, "argv", ["bandersnatch", "-c", str(config), "mirror", "--dry-run"]
    )
    before = {p: p.stat().st_mtime_ns for p in root.rglob("*")}
    caplog.set_level(logging.INFO)
    try:
        assert main() == 0
    finally:
        resolver.clear_memo()

    assert calls == [["foo"]]
    assert "Resolved dependency 'bar' (1.0) added to allowlist" in caplog.text
    assert "Dry run: not writing the resolver cache" in caplog.text
    assert not (root / resolver.CACHE_FILENAME).exists()
    assert not output.exists()
    assert {p: p.stat().st_mtime_ns for p in root.rglob("*")} == before
    # The switch is off again after the dry run
    assert resolver._DRY_RUN is False
