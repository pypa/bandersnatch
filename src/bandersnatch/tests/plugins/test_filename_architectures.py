import pytest

from bandersnatch.tests.mock_config import mock_config
from bandersnatch_filter_plugins import filename_name


@pytest.fixture(autouse=True)
def reset_platform_filter() -> None:
    filename_name.ExcludePlatformFilter._patterns = []
    filename_name.ExcludePlatformFilter._python_patterns = []
    filename_name.ExcludePlatformFilter._packagetypes = []
    filename_name.ExcludePlatformFilter._architectures_excluded = []


_ARCHITECTURE_CONFIG = """\
[plugins]
enabled =
    exclude_platform

[blocklist]
platforms =
    aarch64
    win32
"""


def test_exclude_platform_architecture_tags() -> None:
    """
    Excluding a bare architecture tag drops the files for that architecture
    only, keeping the other architectures, pure wheels and source distributions.
    """
    mock_config(_ARCHITECTURE_CONFIG)

    plugin = filename_name.ExcludePlatformFilter()

    def is_excluded(packagetype: str, filename: str) -> bool:
        metadata = {"release_file": {"packagetype": packagetype, "filename": filename}}
        return not plugin.filter(metadata)

    # aarch64 wheels are excluded whatever the tag family is
    assert is_excluded(
        "bdist_wheel", "foobar-1.0-cp312-cp312-manylinux2014_aarch64.whl"
    )
    assert is_excluded(
        "bdist_wheel", "foobar-1.0-cp312-cp312-musllinux_1_2_aarch64.whl"
    )
    assert is_excluded(
        "bdist_wheel", "foobar-1.0-cp311-cp311-manylinux_2_17_aarch64.whl"
    )

    # win32 files are excluded
    assert is_excluded("bdist_wheel", "foobar-1.0-cp312-cp312-win32.whl")
    assert is_excluded("bdist_egg", "foobar-1.0-py3.12-win32.egg")

    # other architectures, pure wheels and source distributions are kept
    assert not is_excluded(
        "bdist_wheel", "foobar-1.0-cp312-cp312-manylinux_2_17_x86_64.whl"
    )
    assert not is_excluded("bdist_wheel", "foobar-1.0-py3-none-any.whl")
    assert not is_excluded("sdist", "foobar-1.0-aarch64.tar.gz")


def _plugin_for(platforms: str) -> filename_name.ExcludePlatformFilter:
    mock_config(
        "[plugins]\nenabled =\n    exclude_platform\n"
        f"[blocklist]\nplatforms =\n    {platforms}\n"
    )
    return filename_name.ExcludePlatformFilter()


def _excluded(
    plugin: filename_name.ExcludePlatformFilter, filename: str, packagetype: str
) -> bool:
    metadata = {"release_file": {"packagetype": packagetype, "filename": filename}}
    return not plugin.filter(metadata)


@pytest.mark.parametrize(
    ("platforms", "filename", "packagetype", "excluded"),
    [
        # `windows` is unchanged: a pure wheel whose project name starts with
        # "win32" (a loguru dependency) is kept, real win32 files are not.
        ("windows", "win32_setctime-1.2.0-py3-none-any.whl", "bdist_wheel", False),
        ("windows", "foobar-1.0-cp312-cp312-win32.whl", "bdist_wheel", True),
        ("win32", "win32_setctime-1.2.0-py3-none-any.whl", "bdist_wheel", False),
        ("win32", "foobar-1.0.win32.exe", "bdist_wininst", True),
        ("win32", "foobar-1.0-cp312-cp312-win_amd64.whl", "bdist_wheel", False),
        # Whole architectures only: ppc64 does not match ppc64le
        (
            "ppc64",
            "foo-1.0-cp312-cp312-manylinux2014_ppc64le.whl",
            "bdist_wheel",
            False,
        ),
        ("ppc64", "foo-1.0-cp312-cp312-manylinux2014_ppc64.whl", "bdist_wheel", True),
        (
            "ppc64le",
            "foo-1.0-cp312-cp312-manylinux2014_ppc64le.whl",
            "bdist_wheel",
            True,
        ),
        # The project name is never matched
        ("aarch64", "aarch64_tools-1.0-py3-none-any.whl", "bdist_wheel", False),
        ("aarch64", "aarch64_tools-1.0-py3.12.egg", "bdist_egg", False),
        # Architectures match on every OS that uses that name
        ("x86_64", "foo-1.0-cp312-cp312-macosx_10_9_x86_64.whl", "bdist_wheel", True),
        ("x86_64", "foo-1.0-cp312-cp312-win_amd64.whl", "bdist_wheel", False),
        ("arm64", "foo-1.0-cp312-cp312-macosx_11_0_arm64.whl", "bdist_wheel", True),
        ("arm64", "foo-1.0-cp312-cp312-win_arm64.whl", "bdist_wheel", True),
        (
            "arm64",
            "foo-1.0-cp312-cp312-manylinux_2_17_aarch64.whl",
            "bdist_wheel",
            False,
        ),
        ("amd64", "foo-1.0-cp312-cp312-win_amd64.whl", "bdist_wheel", True),
        (
            "universal2",
            "foo-1.0-cp312-cp312-macosx_10_9_universal2.whl",
            "bdist_wheel",
            True,
        ),
        # Compressed tag sets match if any platform tag does
        (
            "x86_64",
            "foo-1.0-cp312-cp312-manylinux_2_17_x86_64.manylinux2014_x86_64.whl",
            "bdist_wheel",
            True,
        ),
        # Non-wheel binaries match on a whole delimited token
        ("x86_64", "foo-1.0.linux-x86_64.tar.gz", "bdist_dumb", True),
        ("i686", "foo-1.0-py3.12-linux-i686.egg", "bdist_egg", True),
    ],
)
def test_exclude_platform_architecture_matching(
    platforms: str, filename: str, packagetype: str, excluded: bool
) -> None:
    assert _excluded(_plugin_for(platforms), filename, packagetype) is excluded
