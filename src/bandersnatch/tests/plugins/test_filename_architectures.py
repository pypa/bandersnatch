import pytest

from bandersnatch.tests.mock_config import mock_config
from bandersnatch_filter_plugins import filename_name


@pytest.fixture(autouse=True)
def reset_platform_filter() -> None:
    filename_name.ExcludePlatformFilter._patterns = []
    filename_name.ExcludePlatformFilter._packagetypes = []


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
