import logging
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

import bandersnatch.filter
from bandersnatch.master import Master
from bandersnatch.mirror import BandersnatchMirror
from bandersnatch.package import Package
from bandersnatch.tests.mock_config import mock_config
from bandersnatch_filter_plugins.metadata_filter import (
    RegexProjectMetadataFilter,
    RegexReleaseFileMetadataFilter,
    SizeProjectMetadataFilter,
    VersionRangeReleaseFileMetadataFilter,
    VersionsCountProjectMetadataFilter,
)


def test__size__plugin__loads__and__initializes() -> None:
    mock_config("""\
[plugins]
enabled =
    size_project_metadata

[size_project_metadata]
max_package_size = 1G
""")

    plugins = bandersnatch.filter.LoadedFilters().filter_metadata_plugins()
    names = [plugin.name for plugin in plugins]
    assert names == ["size_project_metadata"]
    assert len(plugins) == 1
    assert isinstance(plugins[0], SizeProjectMetadataFilter)
    plugin = next(p for p in plugins if isinstance(p, SizeProjectMetadataFilter))
    assert plugin.initialized


def test__filter__size__only(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    mock_config("""\
[plugins]
enabled =
    size_project_metadata

[size_project_metadata]
max_package_size = 2K
""")

    mirror = BandersnatchMirror(tmp_path, Master(url="https://foo.bar.com"))
    filters = mirror.filters.filter_metadata_plugins()

    # The limit is inclusive.
    pkg = Package("foo", 1)
    pkg._metadata = {
        "info": {"name": "foo"},
        "releases": {"1.2.0": [{"size": 1024}], "1.2.1": [{"size": 1024}]},
    }
    with caplog.at_level(logging.DEBUG, logger="bandersnatch"):
        caplog.clear()
        assert pkg.filter_metadata(filters) is True
        assert caplog.messages == []

        # Every file is under the limit, but the sum is over.
        pkg._metadata["releases"]["1.2.1"][0]["size"] = 1025
        assert pkg.filter_metadata(filters) is False

    assert caplog.messages == [
        "Skipping project foo because its total release file size is 2049 bytes, "
        "above the size_project_metadata limit of 2048 bytes"
    ]


def test__filter__size__or__allowlist() -> None:
    mock_config("""\
[plugins]
enabled =
    size_project_metadata

[size_project_metadata]
max_package_size = 2K

[allowlist]
packages =
    foo
""")

    mirror = BandersnatchMirror(Path("."), Master(url="https://foo.bar.com"))

    # Test that under-sized, allowlisted project is allowed
    pkg = Package("foo", 1)
    pkg._metadata = {
        "info": {"name": "foo"},
        "releases": {"1.2.0": [{"size": 1024}], "1.2.1": {}},
    }
    assert pkg.filter_metadata(mirror.filters.filter_metadata_plugins()) is True

    # Test that over-sized, allowlisted project is allowed
    pkg = Package("foo", 1)
    pkg._metadata = {
        "info": {"name": "foo"},
        "releases": {"1.2.0": [{"size": 1024}], "1.2.1": [{"size": 1025}]},
    }
    assert pkg.filter_metadata(mirror.filters.filter_metadata_plugins()) is True

    # Test that under-sized, non-allowlisted project is allowed
    pkg = Package("bar", 1)
    pkg._metadata = {
        "info": {"name": "bar"},
        "releases": {"1.2.0": [{"size": 1024}], "1.2.1": {}},
    }
    assert pkg.filter_metadata(mirror.filters.filter_metadata_plugins()) is True

    # Test that over-sized, non-allowlisted project is blocked
    pkg = Package("bar", 1)
    pkg._metadata = {
        "info": {"name": "bar"},
        "releases": {"1.2.0": [{"size": 1024}], "1.2.1": [{"size": 1025}]},
    }
    assert pkg.filter_metadata(mirror.filters.filter_metadata_plugins()) is False


def test__versions_count__plugin__loads__and__initializes() -> None:
    mock_config("""\
[plugins]
enabled =
    versions_count_project_metadata

[versions_count_project_metadata]
min_versions = 3
max_versions = 10
""")

    plugins = bandersnatch.filter.LoadedFilters().filter_metadata_plugins()
    names = [plugin.name for plugin in plugins]
    assert "versions_count_project_metadata" in names
    plugin = next(
        p for p in plugins if isinstance(p, VersionsCountProjectMetadataFilter)
    )
    assert plugin.initialized
    assert plugin.min_versions == 3
    assert plugin.max_versions == 10


def test__filter__versions_count() -> None:
    mock_config("""\
[plugins]
enabled =
    versions_count_project_metadata

[versions_count_project_metadata]
min_versions = 3
max_versions = 5
""")

    mirror = BandersnatchMirror(Path("."), Master(url="https://foo.bar.com"))

    # Test under min (2 versions)
    pkg = Package("foo", 1)
    pkg._metadata = {
        "info": {"name": "foo"},
        "releases": {"1.0": [], "2.0": []},
    }
    assert pkg.filter_metadata(mirror.filters.filter_metadata_plugins()) is False

    # Test at min (3 versions)
    pkg = Package("foo", 1)
    pkg._metadata = {
        "info": {"name": "foo"},
        "releases": {"1.0": [], "2.0": [], "3.0": []},
    }
    assert pkg.filter_metadata(mirror.filters.filter_metadata_plugins()) is True

    # Test between min and max (4 versions)
    pkg = Package("foo", 1)
    pkg._metadata = {
        "info": {"name": "foo"},
        "releases": {"1.0": [], "2.0": [], "3.0": [], "4.0": []},
    }
    assert pkg.filter_metadata(mirror.filters.filter_metadata_plugins()) is True

    # Test at max (5 versions)
    pkg = Package("foo", 1)
    pkg._metadata = {
        "info": {"name": "foo"},
        "releases": {"1.0": [], "2.0": [], "3.0": [], "4.0": [], "5.0": []},
    }
    assert pkg.filter_metadata(mirror.filters.filter_metadata_plugins()) is True

    # Test above max (6 versions)
    pkg = Package("foo", 1)
    pkg._metadata = {
        "info": {"name": "foo"},
        "releases": {"1.0": [], "2.0": [], "3.0": [], "4.0": [], "5.0": [], "6.0": []},
    }
    assert pkg.filter_metadata(mirror.filters.filter_metadata_plugins()) is False


def test__filter__versions_count__allowlist() -> None:
    mock_config("""\
[plugins]
enabled =
    versions_count_project_metadata

[versions_count_project_metadata]
min_versions = 3
max_versions = 5

[allowlist]
packages =
    foo
""")

    mirror = BandersnatchMirror(Path("."), Master(url="https://foo.bar.com"))

    # Test that under-sized version count, allowlisted is allowed (bypass)
    pkg = Package("foo", 1)
    pkg._metadata = {
        "info": {"name": "foo"},
        "releases": {"1.0": []},
    }
    assert pkg.filter_metadata(mirror.filters.filter_metadata_plugins()) is True

    # Test that over-sized version count, allowlisted is allowed (bypass)
    pkg = Package("foo", 1)
    pkg._metadata = {
        "info": {"name": "foo"},
        "releases": {"1.0": [], "2.0": [], "3.0": [], "4.0": [], "5.0": [], "6.0": []},
    }
    assert pkg.filter_metadata(mirror.filters.filter_metadata_plugins()) is True

    # Test that non-allowlisted packages still get filtered correctly
    pkg = Package("bar", 1)
    pkg._metadata = {
        "info": {"name": "bar"},
        "releases": {"1.0": []},
    }
    assert pkg.filter_metadata(mirror.filters.filter_metadata_plugins()) is False


def test__versions_count__plugin__non_integer_config_warns(
    caplog: pytest.LogCaptureFixture,
) -> None:
    mock_config("""\
[plugins]
enabled =
    versions_count_project_metadata

[versions_count_project_metadata]
min_versions = not_a_number
max_versions = 5
""")

    plugins = bandersnatch.filter.LoadedFilters().filter_metadata_plugins()
    plugin = next(
        p for p in plugins if isinstance(p, VersionsCountProjectMetadataFilter)
    )
    assert plugin.initialized
    assert any(
        "min_versions/max_versions must be integers" in record.message
        for record in caplog.records
    )
    # Plugin should be deactivated on invalid configuration.
    assert plugin.filter({"info": {"name": "foo"}, "releases": {"1.0": []}}) is True


def test__versions_count__plugin__invalid_limits_warns(
    caplog: pytest.LogCaptureFixture,
) -> None:
    mock_config("""\
[plugins]
enabled =
    versions_count_project_metadata

[versions_count_project_metadata]
min_versions = 10
max_versions = 5
""")

    plugins = bandersnatch.filter.LoadedFilters().filter_metadata_plugins()
    plugin = next(
        p for p in plugins if isinstance(p, VersionsCountProjectMetadataFilter)
    )
    assert plugin.initialized
    assert any(
        "min_versions is greater than max_versions" in record.message
        for record in caplog.records
    )
    # Plugin should be deactivated on invalid configuration.
    assert plugin.filter({"info": {"name": "foo"}, "releases": {"1.0": []}}) is True


@pytest.fixture
def reset_regex_metadata_filters() -> Iterator[None]:
    classes = (RegexProjectMetadataFilter, RegexReleaseFileMetadataFilter)
    for cls in classes:
        cls.patterns = {}
        cls.initialized = False
    yield
    for cls in classes:
        cls.patterns = {}
        cls.initialized = False


def _release_files(*filenames: str) -> Package:
    pkg = Package("foo", 1)
    pkg._metadata = {
        "info": {"name": "foo"},
        "releases": {"1.0": [{"filename": name} for name in filenames]},
    }
    return pkg


def _filter_release_filenames(pkg: Package, *, search: bool) -> list[str]:
    plugins = bandersnatch.filter.LoadedFilters().filter_release_file_plugins()
    assert len(plugins) == 1
    plugin = plugins[0]
    assert isinstance(plugin, RegexReleaseFileMetadataFilter)
    assert plugin.search is search
    assert "search" not in plugin.patterns
    pkg.filter_all_releases_files(plugins)
    return [item["filename"] for item in pkg.releases.get("1.0", [])]


def test__regex_release_file__search__matches_within_filename(
    reset_regex_metadata_filters: None,
) -> None:
    mock_config("""\
[plugins]
enabled =
    regex_release_file_metadata

[regex_release_file_metadata]
search = true
none:release_file.filename =
    macosx_
""")

    plugins = bandersnatch.filter.LoadedFilters().filter_release_file_plugins()
    plugin = plugins[0]
    assert isinstance(plugin, RegexReleaseFileMetadataFilter)
    assert plugin.search is True
    assert "search" not in plugin.patterns
    pkg = _release_files(
        "foo-1.0-macosx_x86_64.whl",
        "foo-1.0.tar.gz",
        "macosx_10_15_x86_64.whl",
    )
    pkg.filter_all_releases_files(plugins)
    assert [item["filename"] for item in pkg.releases["1.0"]] == ["foo-1.0.tar.gz"]


def test__regex_release_file__defaults_to_match(
    reset_regex_metadata_filters: None,
) -> None:
    mock_config("""\
[plugins]
enabled =
    regex_release_file_metadata

[regex_release_file_metadata]
none:release_file.filename =
    macosx_
""")

    plugins = bandersnatch.filter.LoadedFilters().filter_release_file_plugins()
    plugin = plugins[0]
    assert isinstance(plugin, RegexReleaseFileMetadataFilter)
    assert plugin.search is False
    pkg = _release_files(
        "foo-1.0-macosx_x86_64.whl",
        "foo-1.0.tar.gz",
        "macosx_10_15_x86_64.whl",
    )
    pkg.filter_all_releases_files(plugins)
    assert [item["filename"] for item in pkg.releases["1.0"]] == [
        "foo-1.0-macosx_x86_64.whl",
        "foo-1.0.tar.gz",
    ]


def test__regex_release_file__search_false_matches_from_start(
    reset_regex_metadata_filters: None,
) -> None:
    mock_config("""\
[plugins]
enabled =
    regex_release_file_metadata

[regex_release_file_metadata]
search = false
none:release_file.filename =
    macosx_
""")

    plugins = bandersnatch.filter.LoadedFilters().filter_release_file_plugins()
    plugin = plugins[0]
    assert isinstance(plugin, RegexReleaseFileMetadataFilter)
    assert plugin.search is False
    pkg = _release_files("foo-1.0-macosx_x86_64.whl", "macosx_10_15_x86_64.whl")
    pkg.filter_all_releases_files(plugins)
    assert [item["filename"] for item in pkg.releases["1.0"]] == [
        "foo-1.0-macosx_x86_64.whl",
    ]


def test__regex_release_file__search__keeps_caret_anchor(
    reset_regex_metadata_filters: None,
) -> None:
    mock_config("""\
[plugins]
enabled =
    regex_release_file_metadata

[regex_release_file_metadata]
search = true
none:release_file.filename =
    ^macosx_
""")

    pkg = _release_files(
        "foo-1.0-macosx_x86_64.whl",
        "foo-1.0.tar.gz",
        "macosx_10_15_x86_64.whl",
    )
    assert _filter_release_filenames(pkg, search=True) == [
        "foo-1.0-macosx_x86_64.whl",
        "foo-1.0.tar.gz",
    ]


def test__regex_release_file__search__all_mode_matches_within_filename(
    reset_regex_metadata_filters: None,
) -> None:
    mock_config("""\
[plugins]
enabled =
    regex_release_file_metadata

[regex_release_file_metadata]
search = true
all:release_file.filename =
    macosx_
""")

    pkg = _release_files("foo-1.0-macosx_x86_64.whl")
    assert _filter_release_filenames(pkg, search=True) == ["foo-1.0-macosx_x86_64.whl"]


def test__regex_release_file__invalid_search_keeps_match(
    reset_regex_metadata_filters: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    mock_config("""\
[plugins]
enabled =
    regex_release_file_metadata

[regex_release_file_metadata]
search = not-a-boolean
none:release_file.filename =
    macosx_
""")

    plugins = bandersnatch.filter.LoadedFilters().filter_release_file_plugins()
    plugin = plugins[0]
    assert isinstance(plugin, RegexReleaseFileMetadataFilter)
    assert plugin.search is False
    assert plugin.initialized
    assert "search" not in plugin.patterns
    assert "none:release_file.filename" in plugin.patterns
    expected_warning = (
        "Invalid search value for regex_release_file_metadata; "
        "search must be a boolean, so re.match will be used."
    )
    assert any(
        record.levelname == "WARNING" and record.message == expected_warning
        for record in caplog.records
    )
    pkg = _release_files("foo-1.0-macosx_x86_64.whl", "macosx_10_15_x86_64.whl")
    pkg.filter_all_releases_files(plugins)
    assert [item["filename"] for item in pkg.releases["1.0"]] == [
        "foo-1.0-macosx_x86_64.whl",
    ]


def test__regex_project__search__matches_within_name(
    reset_regex_metadata_filters: None,
) -> None:
    mock_config("""\
[plugins]
enabled =
    regex_project_metadata

[regex_project_metadata]
search = true
none:info.name =
    -nightly$
""")

    plugins = bandersnatch.filter.LoadedFilters().filter_metadata_plugins()
    plugin = plugins[0]
    assert isinstance(plugin, RegexProjectMetadataFilter)
    assert plugin.search is True
    assert "search" not in plugin.patterns

    blocked = Package("foo-nightly", 1)
    blocked._metadata = {"info": {"name": "foo-nightly"}, "releases": {}}
    assert blocked.filter_metadata(plugins) is False

    kept = Package("foo", 1)
    kept._metadata = {"info": {"name": "foo"}, "releases": {}}
    assert kept.filter_metadata(plugins) is True


def test__regex_release_file__search_alone_is_not_a_pattern(
    reset_regex_metadata_filters: None,
) -> None:
    mock_config("""\
[plugins]
enabled =
    regex_release_file_metadata

[regex_release_file_metadata]
search = true
""")

    plugins = bandersnatch.filter.LoadedFilters().filter_release_file_plugins()
    plugin = plugins[0]
    assert isinstance(plugin, RegexReleaseFileMetadataFilter)
    assert plugin.search is True
    assert plugin.patterns == {}
    pkg = _release_files("foo-1.0-macosx_x86_64.whl")
    pkg.filter_all_releases_files(plugins)
    assert [item["filename"] for item in pkg.releases["1.0"]] == [
        "foo-1.0-macosx_x86_64.whl",
    ]


def test__regex_release_file__leading_dot_star_ignores_search(
    reset_regex_metadata_filters: None,
) -> None:
    # .*macosx_.* and .*-freebsd.* match the same with re.match and re.search.
    macosx = re.compile(r".*macosx_.*")
    freebsd = re.compile(r".*-freebsd.*")
    assert macosx.match("foo-1.0-macosx_x86_64.whl")
    assert macosx.search("foo-1.0-macosx_x86_64.whl")
    assert macosx.match("macosx_10_15_x86_64.whl")
    assert not macosx.match("foo-1.0.tar.gz")
    assert not macosx.search("foo-1.0.tar.gz")
    assert freebsd.match("foo-1.0-freebsd.whl")
    assert freebsd.search("foo-1.0-freebsd.whl")
    assert not freebsd.match("freebsd-1.0.whl")
    assert not freebsd.search("freebsd-1.0.whl")
    patterns = """\
none:match-null:release_file.filename =
    .*macosx_.*
    .*-freebsd.*
"""
    filenames = (
        "foo-1.0-macosx_x86_64.whl",
        "macosx_10_15_x86_64.whl",
        "foo-1.0-freebsd.whl",
        "freebsd-1.0.whl",
        "foo-1.0.tar.gz",
    )
    kept = ["freebsd-1.0.whl", "foo-1.0.tar.gz"]
    cases = (
        ("", False),
        ("search = false\n", False),
        ("search = true\n", True),
        ("search = not-a-boolean\n", False),
    )
    for search_line, search in cases:
        RegexReleaseFileMetadataFilter.patterns = {}
        RegexReleaseFileMetadataFilter.initialized = False
        mock_config(
            "[plugins]\n"
            "enabled =\n"
            "    regex_release_file_metadata\n"
            "\n"
            "[regex_release_file_metadata]\n"
            f"{search_line}{patterns}"
        )
        pkg = _release_files(*filenames)
        assert _filter_release_filenames(pkg, search=search) == kept


@pytest.mark.parametrize(
    ("tag", "keywords", "kept"),
    [
        ("none:", None, True),
        ("none:match-null:", None, True),
        ("none:not-null:", None, False),
        ("none:match-null:", "deprecated", False),
        ("none:not-null:", "stable", True),
    ],
)
def test__regex_project__none_mode_honors_null_tags(
    reset_regex_metadata_filters: None, tag: str, keywords: str | None, kept: bool
) -> None:
    mock_config(f"""\
[plugins]
enabled =
    regex_project_metadata

[regex_project_metadata]
{tag}info.keywords =
    deprecated
""")

    plugins = bandersnatch.filter.LoadedFilters().filter_metadata_plugins()
    pkg = Package("foo", 1)
    pkg._metadata = {"info": {"name": "foo", "keywords": keywords}, "releases": {}}
    assert pkg.filter_metadata(plugins) is kept


@pytest.mark.parametrize(
    ("rule", "kept"),
    [
        ("any:last_serial = 12", True),
        ("any:last_serial = 9", False),
        ("none:info.yanked = true", True),
        ("none:info.yanked = false", False),
        ('any:info.project_urls = .*"Código"', True),
    ],
)
def test__regex_project__matches_non_string_values(
    reset_regex_metadata_filters: None, rule: str, kept: bool
) -> None:
    mock_config(f"""\
[plugins]
enabled =
    regex_project_metadata

[regex_project_metadata]
{rule}
""")

    plugins = bandersnatch.filter.LoadedFilters().filter_metadata_plugins()
    pkg = Package("foo", 1)
    pkg._metadata = {
        "info": {"yanked": False, "project_urls": {"Código": "https://example.com"}},
        "last_serial": 123,
        "releases": {},
    }
    assert pkg.filter_metadata(plugins) is kept


@pytest.mark.parametrize(
    "rule",
    ["none:release_file.yanked = true", r"any:release_file.size = \d{1,3}$"],
)
def test__regex_release_file__matches_non_string_values(
    reset_regex_metadata_filters: None, rule: str
) -> None:
    mock_config(f"""\
[plugins]
enabled =
    regex_release_file_metadata

[regex_release_file_metadata]
{rule}
""")
    plugins = bandersnatch.filter.LoadedFilters().filter_release_file_plugins()
    pkg = _release_files("foo-1.0.tar.gz", "foo-1.0.zip")
    old, new = pkg.releases["1.0"]
    old.update(yanked=True, size=5000)
    new.update(yanked=False, size=500)

    pkg.filter_all_releases_files(plugins)

    assert pkg.releases["1.0"] == [new]


def _circular() -> list[Any]:
    value: list[Any] = []
    value.append(value)
    return value


@pytest.mark.parametrize(
    ("value", "text"),
    [
        ("foo", "foo"),
        (b"foo", "foo"),
        (True, "true"),
        (5000, "5000"),
        ({"Código": 1}, '{"Código": 1}'),
        (b"\xff", None),
        ({1, 2}, None),
        (_circular(), None),
    ],
)
def test__regex__value_as_text(
    value: Any, text: str | None, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.DEBUG, logger="bandersnatch"):
        assert RegexProjectMetadataFilter._value_as_text(value) == text
    assert ("Not matching" in caplog.text) is (text is None)


@pytest.fixture
def reset_version_range_filter() -> Iterator[None]:
    cls = VersionRangeReleaseFileMetadataFilter
    cls.specifiers = {}
    cls.initialized = False
    yield
    cls.specifiers = {}
    cls.initialized = False


@pytest.mark.parametrize(
    ("tag", "requires_python", "kept"),
    [
        ("any", ">=3.8", True),
        ("any", "<3", False),
        ("any", None, True),
        ("not-null", None, False),
        ("any", "", True),
        ("not-null", "", False),
        # Invalid, but in old releases on PyPI. pip ignores them too.
        ("any", ">=3.6.*", True),
        ("any", ">=2.7,!=3.0*", True),
    ],
)
def test__version_range_release_file__requires_python(
    reset_version_range_filter: None,
    caplog: pytest.LogCaptureFixture,
    tag: str,
    requires_python: str | None,
    kept: bool,
) -> None:
    mock_config(f"""\
[plugins]
enabled =
    version_range_release_file_metadata

[version_range_release_file_metadata]
{tag}:release_file.requires_python = 3.12
""")
    plugins = bandersnatch.filter.LoadedFilters().filter_release_file_plugins()
    pkg = _release_files("foo-1.0.tar.gz", "foo-1.0.zip")
    old, new = pkg.releases["1.0"]
    old["requires_python"] = requires_python
    new["requires_python"] = ">=3.9"

    pkg.filter_all_releases_files(plugins)

    assert pkg.releases["1.0"] == ([old, new] if kept else [new])
    ignored = [m for m in caplog.messages if m.startswith("Ignoring invalid")]
    if requires_python in (">=3.6.*", ">=2.7,!=3.0*"):
        assert ignored == [
            f"Ignoring invalid {tag}:release_file.requires_python="
            f"'{requires_python}' for foo-1.0.tar.gz"
        ]
    else:
        assert ignored == []
