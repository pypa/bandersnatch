import json
from argparse import Namespace
from pathlib import Path

import pytest

import bandersnatch.filter
from bandersnatch.master import Master
from bandersnatch.mirror import BandersnatchMirror
from bandersnatch.package import Package
from bandersnatch.tests.mock_config import mock_config
from bandersnatch.verify import metadata_verify
from bandersnatch_filter_plugins import filename_name


@pytest.fixture(autouse=True)
def reset_platform_filter() -> None:
    filename_name.ExcludePlatformFilter._patterns = []
    filename_name.ExcludePlatformFilter._python_patterns = []
    filename_name.ExcludePlatformFilter._packagetypes = []
    filename_name.ExcludePlatformFilter._architectures_excluded = []


_MULTI_PLATFORM_CONFIG = """\
[plugins]
enabled =
    exclude_platform

[blocklist]
platforms =
    windows
    freebsd
    macos
    linux_armv7l
    py3
    py3.5
    py3.7
    py3.9
"""


def test_plugin_compiles_patterns() -> None:
    mock_config(_MULTI_PLATFORM_CONFIG)

    plugins = bandersnatch.filter.LoadedFilters().filter_release_file_plugins()

    assert any(
        type(plugin) is filename_name.ExcludePlatformFilter for plugin in plugins
    )


def test_exclude_platform() -> None:
    """
    Tests the platform filter for what it will keep and excluded
    based on the config provided. It is expected to drop all windows,
    freebsd and macos packages while only dropping linux-armv7l from
    linux packages
    """
    mock_config(_MULTI_PLATFORM_CONFIG)

    mirror = BandersnatchMirror(Path("."), Master(url="https://foo.bar.com"))
    pkg = Package("foobar", 1)
    pkg._metadata = {
        "info": {"name": "foobar", "version": "1.0"},
        "releases": {
            "1.0": [
                {
                    "packagetype": "sdist",
                    "filename": "foobar-1.0-win32.tar.gz",
                    "flag": "KEEP",
                },
                {
                    "packagetype": "bdist_msi",
                    "filename": "foobar-1.0.msi",
                    "flag": "DROP",
                },
                {
                    "packagetype": "bdist_wininst",
                    "filename": "foobar-1.0.exe",
                    "flag": "DROP",
                },
                {
                    "packagetype": "bdist_dmg",
                    "filename": "foobar-1.0.dmg",
                    "flag": "DROP",
                },
                {
                    "packagetype": "bdist_wheel",
                    "filename": "foobar-1.0-win32.zip",
                    "flag": "DROP",
                },
                {
                    "packagetype": "bdist_wheel",
                    "filename": "foobar-1.0-linux.tar.gz",
                    "flag": "KEEP",
                },
                {
                    "packagetype": "bdist_wheel",
                    "filename": "foobar-1.0-manylinux1_i686.whl",
                    "flag": "KEEP",
                },
                {
                    "packagetype": "bdist_wheel",
                    "filename": "foobar-1.0-linux_armv7l.whl",
                    "flag": "DROP",
                },
                {
                    "packagetype": "bdist_wheel",
                    "filename": "foobar-1.0-macosx_10_14_x86_64.whl",
                    "flag": "DROP",
                },
                {
                    "packagetype": "bdist_egg",
                    "filename": "foobar-1.0-win_amd64.zip",
                    "flag": "DROP",
                },
                {
                    "packagetype": "unknown",
                    "filename": "foobar-1.0-unknown",
                    "flag": "KEEP",
                },
            ],
            "0.1": [
                {
                    "packagetype": "sdist",
                    "filename": "foobar-0.1-win32.msi",
                    "flag": "KEEP",
                },
                {
                    "packagetype": "bdist_wheel",
                    "filename": "foobar-0.1-win32.whl",
                    "flag": "DROP",
                },
                {
                    "packagetype": "bdist_wheel",
                    "filename": "foobar-0.1-py3-none-any.whl",
                    "flag": "DROP",
                },
            ],
            "0.2": [
                {
                    "packagetype": "bdist_egg",
                    "filename": "foobar-0.1-freebsd-6.0-RELEASE-i386.egg",
                    "flag": "DROP",
                },
            ],
            "0.3": [
                {
                    "packagetype": "bdist_wheel",
                    "filename": "foobar-0.3-cp35-cp35m-manylinux1_x86_64.whl",
                    "flag": "DROP",
                },
                {
                    "packagetype": "bdist_wheel",
                    "filename": "foobar-0.3-cp36-cp36m-manylinux1_x86_64.whl",
                    "flag": "KEEP",
                },
                {
                    "packagetype": "bdist_wheel",
                    "filename": "foobar-0.3-cp37-manylinux1_x86_64.whl",
                    "flag": "DROP",
                },
                {
                    "packagetype": "bdist_wheel",
                    "filename": "foobar-0.3-pp38-pypy38-manylinux1_x86_64.whl",
                    "flag": "KEEP",
                },
                {
                    "packagetype": "bdist_wheel",
                    "filename": "foobar-0.3-cp39-cp39m-manylinux1_x86_64.whl",
                    "flag": "DROP",
                },
            ],
        },
    }

    # count the files we should keep
    rv = pkg.releases.values()
    keep_count = sum(f["flag"] == "KEEP" for r in rv for f in r)

    pkg.filter_all_releases_files(mirror.filters.filter_release_file_plugins())

    # we should have the same keep count and no drop
    rv = pkg.releases.values()
    assert sum(f["flag"] == "KEEP" for r in rv for f in r) == keep_count
    assert sum(f["flag"] == "DROP" for r in rv for f in r) == 0

    # the release "0.2" should have been deleted since there is no more file in it
    assert len(pkg.releases.keys()) == 3


_LINUX_ONLY_PEP_600_CONFIG = """\
[plugins]
enabled =
    exclude_platform

[blocklist]
platforms =
    linux
"""


def test_exclude_linux_platform_tags() -> None:
    """
    When excluding linux, ensure PEP 600 manylinux tags are excluded too.
    """
    mock_config(_LINUX_ONLY_PEP_600_CONFIG)

    mirror = BandersnatchMirror(Path("."), Master(url="https://foo.bar.com"))
    pkg = Package("foobar", 1)
    pkg._metadata = {
        "info": {"name": "foobar", "version": "1.0"},
        "releases": {
            "1.0": [
                {
                    "packagetype": "bdist_wheel",
                    "filename": "foobar-1.0-py3-none-any.whl",
                    "flag": "KEEP",
                },
                {
                    "packagetype": "bdist_wheel",
                    "filename": "foobar-1.0-cp312-cp312-manylinux_2_17_x86_64.whl",
                    "flag": "DROP",
                },
                {
                    "packagetype": "bdist_wheel",
                    "filename": "foobar-1.0-cp312-cp312-manylinux2014_x86_64.whl",
                    "flag": "DROP",
                },
                {
                    "packagetype": "bdist_wheel",
                    "filename": "foobar-1.0-cp312-cp312-musllinux_1_1_x86_64.whl",
                    "flag": "DROP",
                },
                {
                    "packagetype": "bdist_wheel",
                    "filename": "manylinux_foo-1.0-py3-none-any.whl",
                    "flag": "KEEP",
                },
            ]
        },
    }

    # count the files we should keep
    rv = pkg.releases.values()
    keep_count = sum(f["flag"] == "KEEP" for r in rv for f in r)

    pkg.filter_all_releases_files(mirror.filters.filter_release_file_plugins())

    rv = pkg.releases.values()
    assert sum(f["flag"] == "KEEP" for r in rv for f in r) == keep_count
    assert sum(f["flag"] == "DROP" for r in rv for f in r) == 0


@pytest.mark.parametrize(
    ("platforms", "filename", "excluded"),
    [
        # Stable ABI wheels also run on every later CPython
        ("py3.7", "foobar-1.0-cp37-abi3-manylinux_2_28_x86_64.whl", False),
        ("py3.14", "foobar-1.0-cp314-abi3t-manylinux_2_28_x86_64.whl", False),
        ("py3.7", "foobar-1.0-cp37-cp37m-manylinux_2_17_x86_64.whl", True),
        # Platform and architecture exclusions still apply to them
        ("py3.7 windows", "foobar-1.0-cp37-abi3-win_amd64.whl", True),
        ("py3.7 aarch64", "foobar-1.0-cp37-abi3-manylinux_2_28_aarch64.whl", True),
        # Universal wheels run on Python 2 and 3
        ("py2", "foobar-1.0-py2.py3-none-any.whl", False),
        ("py3", "foobar-1.0-py2.py3-none-any.whl", False),
        ("py2 py3", "foobar-1.0-py2.py3-none-any.whl", True),
        ("py2", "foobar-1.0-py2-none-any.whl", True),
        ("py2", "foobar-1.0-py2.7.egg", True),
        # Python versions are not limited to a fixed list
        ("py3.15", "foobar-1.0-cp315-cp315-manylinux_2_28_x86_64.whl", True),
        ("py3.15", "foobar-1.0-cp315-cp315t-win_amd64.whl", True),
        ("py3.15", "foobar-1.0-cp315-abi3-win_amd64.whl", False),
        ("py3.15", "foobar-1.0-cp314-cp314-win_amd64.whl", False),
        ("py3.1", "foobar-1.0-cp315-cp315-win_amd64.whl", False),
    ],
)
def test_exclude_python_version_keeps_wheels_for_other_versions(
    platforms: str, filename: str, excluded: bool
) -> None:
    mock_config(
        "[plugins]\nenabled = exclude_platform\n"
        f"[blocklist]\nplatforms = {platforms}\n"
    )
    plugin = filename_name.ExcludePlatformFilter()
    release_file = {"packagetype": "bdist_wheel", "filename": filename}

    assert plugin.filter({"release_file": release_file}) is not excluded


def test_exclude_platform_ignores_comments(caplog: pytest.LogCaptureFixture) -> None:
    """The "in" of a comment used to match "linux" and drop all Linux wheels"""
    mock_config(
        "[plugins]\nenabled = exclude_platform\n[blocklist]\nplatforms =\n"
        "    windows  # nobody uses it in the office\n"
        "    # nor macos\n"
        "    py2.7 py3.6# end of life\n"
    )
    plugin = filename_name.ExcludePlatformFilter()

    kept = [
        tag
        for tag in (
            "cp314-cp314-manylinux_2_28_x86_64",
            "cp314-cp314-macosx_11_0_arm64",
            "cp314-cp314-win_amd64",
            "cp27-cp27m-manylinux1_x86_64",
            "cp36-cp36m-manylinux1_x86_64",
        )
        if plugin.filter({
            "release_file": {
                "packagetype": "bdist_wheel",
                "filename": f"foobar-1.0-{tag}.whl",
            }
        })
    ]

    assert kept == [
        "cp314-cp314-manylinux_2_28_x86_64",
        "cp314-cp314-macosx_11_0_arm64",
    ]
    assert "unknown platform" not in caplog.text


def test_exclude_platform_warns_about_unknown_platforms(
    caplog: pytest.LogCaptureFixture,
) -> None:
    mock_config(
        "[plugins]\nenabled = exclude_platform\n"
        "[blocklist]\nplatforms = macos, lin py310 Windows FreeBSD py3.10 arm64\n"
    )
    plugin = filename_name.ExcludePlatformFilter()

    assert [r.message for r in caplog.records if r.levelname == "WARNING"] == [
        f"Plugin exclude_platform: ignoring unknown platform {name!r}"
        for name in ("macos,", "lin", "py310")
    ]
    release_file = {
        "packagetype": "bdist_wheel",
        "filename": "foobar-1.0-cp314-cp314-manylinux_2_28_x86_64.whl",
    }
    assert plugin.filter({"release_file": release_file})


@pytest.mark.asyncio
@pytest.mark.parametrize(("sort_by", "expected"), [("version", "2.0"), ("time", "1.0")])
async def test_latest_release_after_platform_filter(
    tmp_path: Path, master: Master, package_json: dict, sort_by: str, expected: str
) -> None:
    """Dropping the only wheel of the current release must not use up keep=1."""
    template = package_json["releases"]["0.1"][0]

    def wheel(version: str, platform: str, day: int) -> dict:
        filename = f"foo-{version}-cp312-cp312-{platform}.whl"
        return {
            **template,
            "filename": filename,
            "url": f"{master.url}/packages/ab/cd/{filename}",
            "packagetype": "bdist_wheel",
            "upload_time_iso_8601": f"2024-01-{day:02d}T00:00:00Z",
        }

    package_json["info"]["version"] = "3.0"
    package_json["releases"] = {
        "1.0": [wheel("1.0", "manylinux_2_17_x86_64", 2)],
        "2.0": [wheel("2.0", "manylinux_2_17_x86_64", 1)],
        "3.0": [wheel("3.0", "win_amd64", 3)],
    }
    expected_file = package_json["releases"][expected][0]["filename"]
    mock_config("")
    await BandersnatchMirror(tmp_path, master).synchronize(["foo"])
    packages = tmp_path / "web" / "packages"
    assert len(list(packages.rglob("*.whl"))) == 3

    config = mock_config(f"""\
[mirror]
directory = {tmp_path}
master = {master.url}
[plugins]
enabled =
    exclude_platform
    latest_release
[blocklist]
platforms = windows
[latest_release]
keep = 1
sort_by = {sort_by}
""")
    await BandersnatchMirror(tmp_path, master, json_save=True).synchronize(["foo"])

    simple = tmp_path / "web" / "simple" / "foo"
    index = json.loads((simple / "index.v1_json").read_text())
    assert index["versions"] == [expected]
    assert [file["filename"] for file in index["files"]] == [expected_file]
    assert expected_file in (simple / "index.html").read_text()

    args = Namespace(delete=True, dry_run=False, json_update=False, workers=1)
    assert await metadata_verify(config, args) == 0
    assert [file.name for file in packages.rglob("*.whl")] == [expected_file]
