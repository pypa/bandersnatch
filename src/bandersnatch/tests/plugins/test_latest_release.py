from pathlib import Path

import pytest

import bandersnatch.filter
from bandersnatch.master import Master
from bandersnatch.mirror import BandersnatchMirror
from bandersnatch.package import Package
from bandersnatch.tests.mock_config import mock_config
from bandersnatch_filter_plugins import latest_name

_KEEP_2_CONFIG = """\
[plugins]
enabled =
    latest_release

[latest_release]
keep = 2
"""

_KEEP_3_CONFIG = """\
[plugins]
enabled =
    latest_release

[latest_release]
keep = 3
"""

_KEEP_INVALID_CONFIG = _KEEP_2_CONFIG + "keep_invalid_versions = true\n"

_NO_KEEP_CONFIG = """\
[plugins]
enabled =
    latest_release
"""


# TestLatestReleaseFilter (keep=2)


def test_latest_release_plugin_compiles_patterns() -> None:
    mock_config(_KEEP_2_CONFIG)

    plugins = bandersnatch.filter.LoadedFilters().filter_release_plugins()

    assert any(type(plugin) is latest_name.LatestReleaseFilter for plugin in plugins)
    plugin = next(
        plugin
        for plugin in plugins
        if isinstance(plugin, latest_name.LatestReleaseFilter)
    )
    assert plugin.keep == 2


def test_latest_releases_keep_latest() -> None:
    mock_config(_KEEP_2_CONFIG)

    mirror = BandersnatchMirror(Path("."), Master(url="https://foo.bar.com"))
    pkg = Package("foo", 1)
    pkg._metadata = {
        "info": {"name": "foo", "version": "2.0.0"},
        "releases": {
            "1.0.0": {},
            "1.1.0": {},
            "1.1.1": {},
            "1.1.2": {},
            "1.1.3": {},
            "2.0.0": {},
        },
    }

    pkg.filter_all_releases(mirror.filters.filter_release_plugins())

    assert pkg.releases == {"1.1.3": {}, "2.0.0": {}}


def test_latest_releases_keep_latest_time() -> None:
    mock_config(_KEEP_2_CONFIG + "\nsort_by = time")

    mirror = BandersnatchMirror(Path("."), Master(url="https://foo.bar.com"))
    pkg = Package("foo", 1)
    pkg._metadata = {
        "info": {"name": "foo", "version": "2.0.0"},
        "releases": {
            "1.0.0": [{"upload_time_iso_8601": "2013-10-01T15:24:37.255645Z"}],
            "1.1.0": [{"upload_time_iso_8601": "2014-10-01T15:24:37.255645Z"}],
            "1.1.1": [{"upload_time_iso_8601": "2015-10-01T15:24:37.255645Z"}],
            "1.1.1d": [{"upload_time_iso_8601": "2020-10-01T15:24:37.255645Z"}],
            "1.1.2": [{"upload_time_iso_8601": "2016-10-01T15:24:37.255645Z"}],
            "1.1.3": [{"upload_time_iso_8601": "2017-10-01T15:24:37.255645Z"}],
            "2.0.0": [{"upload_time_iso_8601": "2018-10-01T15:24:37.255645Z"}],
        },
    }

    pkg.filter_all_releases(mirror.filters.filter_release_plugins())

    assert pkg.releases == {
        "1.1.1d": [{"upload_time_iso_8601": "2020-10-01T15:24:37.255645Z"}],
        "2.0.0": [{"upload_time_iso_8601": "2018-10-01T15:24:37.255645Z"}],
    }


def test_latest_releases_time_tolerates_a_missing_upload_time() -> None:
    mock_config(_KEEP_2_CONFIG + "\nsort_by = time")

    mirror = BandersnatchMirror(Path("."), Master(url="https://foo.bar.com"))
    pkg = Package("foo", 1)
    pkg._metadata = {
        "info": {"name": "foo", "version": "2.0.0"},
        "releases": {
            "1.0.0": [{"filename": "foo-1.0.0.tar.gz"}],
            "2.0.0": [{"upload_time_iso_8601": "2018-10-01T15:24:37.255645Z"}],
        },
    }

    pkg.filter_all_releases(mirror.filters.filter_release_plugins())

    assert pkg.releases == {
        "1.0.0": [{"filename": "foo-1.0.0.tar.gz"}],
        "2.0.0": [{"upload_time_iso_8601": "2018-10-01T15:24:37.255645Z"}],
    }


@pytest.mark.parametrize("keep", [1, 2])
def test_latest_releases_time_ignores_empty_releases(keep: int) -> None:
    mock_config(
        _KEEP_2_CONFIG.replace("keep = 2", f"keep = {keep}") + "\nsort_by = time"
    )

    mirror = BandersnatchMirror(Path("."), Master(url="https://foo.bar.com"))
    pkg = Package("foo", 1)
    pkg._metadata = {
        "info": {"name": "foo", "version": "2.0.0"},
        "releases": {
            "0.1.0": [],
            "1.0.0": [{"upload_time_iso_8601": "2013-10-01T15:24:37.255645Z"}],
            "2.0.0": [{"upload_time_iso_8601": "2018-10-01T15:24:37.255645Z"}],
            "3.0.0": [],
        },
    }

    pkg.filter_all_releases(mirror.filters.filter_release_plugins())

    expected = {"2.0.0": [{"upload_time_iso_8601": "2018-10-01T15:24:37.255645Z"}]}
    if keep == 2:
        expected["1.0.0"] = [{"upload_time_iso_8601": "2013-10-01T15:24:37.255645Z"}]
    assert pkg.releases == expected


@pytest.mark.parametrize("versions", [("1", "2"), ("2", "1")])
def test_blocking_current_release_does_not_promote_an_older_one(
    versions: tuple[str, ...],
) -> None:
    mock_config("""\
[plugins]
enabled =
    latest_release
    blocklist_release
[latest_release]
keep = 1
[blocklist]
packages = foo==2
""")
    pkg = Package.from_metadata({
        "info": {"name": "foo", "version": "2"},
        "releases": {version: [{}] for version in versions},
    })
    pkg.filter_all_releases(
        bandersnatch.filter.LoadedFilters().filter_release_plugins()
    )
    assert not pkg.releases


def test_latest_releases_keep_stable() -> None:
    mock_config(_KEEP_2_CONFIG)

    mirror = BandersnatchMirror(Path("."), Master(url="https://foo.bar.com"))
    pkg = Package("foo", 1)
    pkg._metadata = {
        "info": {"name": "foo", "version": "2.0.0"},
        "releases": {
            "1.0.0": {},
            "1.1.0": {},
            "1.1.1": {},
            "1.1.2": {},
            "1.1.3": {},
            "2.0.0": {},  # <= stable version, keep it
            "2.0.1b1": {},
            "2.0.1b2": {},  # <= most recent, keep it
        },
    }

    pkg.filter_all_releases(mirror.filters.filter_release_plugins())

    assert pkg.releases == {"2.0.1b2": {}, "2.0.0": {}}


def test_latest_releases_skip_invalid_versions() -> None:
    mock_config(_KEEP_2_CONFIG)

    mirror = BandersnatchMirror(Path("."), Master(url="https://foo.bar.com"))
    pkg = Package("foo", 1)
    pkg._metadata = {
        "info": {"name": "foo", "version": "2.0.0"},
        "releases": {
            "1.0.0": {},
            "2.0.1rc2-git": {},
            "1.1.0": {},
            "2013d": {},
            "1.1.1": {},
            "2.0.0": {},
        },
    }

    pkg.filter_all_releases(mirror.filters.filter_release_plugins())

    assert pkg.releases == {"1.1.1": {}, "2.0.0": {}}


def test_latest_releases_keep_invalid_versions_when_enabled() -> None:
    mock_config(_KEEP_INVALID_CONFIG)

    mirror = BandersnatchMirror(Path("."), Master(url="https://foo.bar.com"))
    pkg = Package("foo", 1)
    pkg._metadata = {
        "info": {"name": "foo", "version": "2.0.0"},
        "releases": {"1.0.0": {}, "2013d": {}, "2.0.0": {}},
    }

    pkg.filter_all_releases(mirror.filters.filter_release_plugins())

    assert pkg.releases == {"1.0.0": {}, "2013d": {}, "2.0.0": {}}


def test_latest_releases_keep_invalid_versions_ignored_for_time_sort(
    caplog: pytest.LogCaptureFixture,
) -> None:
    mock_config(_KEEP_INVALID_CONFIG + "sort_by = time\n")

    mirror = BandersnatchMirror(Path("."), Master(url="https://foo.bar.com"))
    pkg = Package("foo", 1)
    pkg._metadata = {
        "info": {"name": "foo", "version": "2.0.0"},
        "releases": {
            "1.0.0": [{"upload_time_iso_8601": "2013-10-01T15:24:37Z"}],
            "2013d": [{"upload_time_iso_8601": "2014-10-01T15:24:37Z"}],
            "2.0.0": [{"upload_time_iso_8601": "2018-10-01T15:24:37Z"}],
        },
    }

    pkg.filter_all_releases(mirror.filters.filter_release_plugins())

    assert pkg.releases == {
        "2013d": pkg._metadata["releases"]["2013d"],
        "2.0.0": pkg._metadata["releases"]["2.0.0"],
    }
    assert "keep_invalid_versions=true is ignored when sort_by=time" in caplog.text


def test_latest_releases_invalid_keep_option_defaults_off() -> None:
    mock_config(_KEEP_2_CONFIG + "keep_invalid_versions = maybe\n")

    mirror = BandersnatchMirror(Path("."), Master(url="https://foo.bar.com"))
    pkg = Package("foo", 1)
    pkg._metadata = {
        "info": {"name": "foo", "version": "2.0.0"},
        "releases": {"1.0.0": {}, "2013d": {}, "2.0.0": {}},
    }

    pkg.filter_all_releases(mirror.filters.filter_release_plugins())

    assert pkg.releases == {"1.0.0": {}, "2.0.0": {}}


def test_latest_releases_keep_invalid_current_version() -> None:
    mock_config(_KEEP_2_CONFIG)

    mirror = BandersnatchMirror(Path("."), Master(url="https://foo.bar.com"))
    pkg = Package("foo", 1)
    pkg._metadata = {
        "info": {"name": "foo", "version": "2013g"},
        "releases": {
            "2013d": {},
            "2013e": {},
            "2013g": {},
        },
    }

    pkg.filter_all_releases(mirror.filters.filter_release_plugins())

    assert pkg.releases == {"2013g": {}}


def test_latest_releases_skip_invalid_when_count_equals_keep() -> None:
    mock_config(_KEEP_2_CONFIG)

    mirror = BandersnatchMirror(Path("."), Master(url="https://foo.bar.com"))
    pkg = Package("foo", 1)
    pkg._metadata = {
        "info": {"name": "foo", "version": "2.0.0"},
        "releases": {
            "2.0.0": {},
            "2013d": {},
        },
    }

    pkg.filter_all_releases(mirror.filters.filter_release_plugins())

    assert pkg.releases == {"2.0.0": {}}


def test_latest_releases_skip_invalid_when_fewer_than_keep() -> None:
    mock_config(_KEEP_3_CONFIG)

    mirror = BandersnatchMirror(Path("."), Master(url="https://foo.bar.com"))
    pkg = Package("foo", 1)
    pkg._metadata = {
        "info": {"name": "foo", "version": "2.0.0"},
        "releases": {
            "2.0.0": {},
            "2013d": {},
        },
    }

    pkg.filter_all_releases(mirror.filters.filter_release_plugins())

    assert pkg.releases == {"2.0.0": {}}


def test_latest_releases_keep_invalid_current_when_fewer_than_keep() -> None:
    mock_config(_KEEP_3_CONFIG)

    mirror = BandersnatchMirror(Path("."), Master(url="https://foo.bar.com"))
    pkg = Package("foo", 1)
    pkg._metadata = {
        "info": {"name": "foo", "version": "2013e"},
        "releases": {
            "2013d": {},
            "2013e": {},
        },
    }

    pkg.filter_all_releases(mirror.filters.filter_release_plugins())

    assert pkg.releases == {"2013e": {}}


def test_latest_releases_keep_invalid_current_with_valid_when_fewer_than_keep() -> None:
    mock_config(_KEEP_3_CONFIG)

    mirror = BandersnatchMirror(Path("."), Master(url="https://foo.bar.com"))
    pkg = Package("foo", 1)
    pkg._metadata = {
        "info": {"name": "foo", "version": "2013d"},
        "releases": {
            "2.0.0": {},
            "2013d": {},
        },
    }

    pkg.filter_all_releases(mirror.filters.filter_release_plugins())

    assert pkg.releases == {"2.0.0": {}, "2013d": {}}


def test_latest_releases_keep_valid_when_fewer_than_keep() -> None:
    mock_config(_KEEP_3_CONFIG)

    mirror = BandersnatchMirror(Path("."), Master(url="https://foo.bar.com"))
    pkg = Package("foo", 1)
    pkg._metadata = {
        "info": {"name": "foo", "version": "2.0.0"},
        "releases": {
            "1.0.0": {},
            "2.0.0": {},
        },
    }

    pkg.filter_all_releases(mirror.filters.filter_release_plugins())

    assert pkg.releases == {"1.0.0": {}, "2.0.0": {}}


def test_latest_releases_time_keeps_short_list() -> None:
    mock_config(_KEEP_3_CONFIG + "\nsort_by = time")

    mirror = BandersnatchMirror(Path("."), Master(url="https://foo.bar.com"))
    pkg = Package("foo", 1)
    pkg._metadata = {
        "info": {"name": "foo", "version": "2.0.0"},
        "releases": {
            "2013d": [{"upload_time_iso_8601": "2013-10-01T15:24:37.255645Z"}],
            "2.0.0": [{"upload_time_iso_8601": "2018-10-01T15:24:37.255645Z"}],
        },
    }

    pkg.filter_all_releases(mirror.filters.filter_release_plugins())

    assert pkg.releases == {
        "2013d": [{"upload_time_iso_8601": "2013-10-01T15:24:37.255645Z"}],
        "2.0.0": [{"upload_time_iso_8601": "2018-10-01T15:24:37.255645Z"}],
    }


def test_latest_releases_ensure_reusable() -> None:
    """Tests the filter multiple times to ensure no state is preserved."""
    mock_config(_KEEP_2_CONFIG)

    mirror = BandersnatchMirror(Path("."), Master(url="https://foo.bar.com"))
    pkg1 = Package("foo", 1)
    pkg1._metadata = {
        "info": {"name": "foo", "version": "2.0.0"},
        "releases": {
            "0.1.1": {},
            "0.1.2": {},
            "0.1.3": {},
            "1.0.0": {},
            "1.1.0": {},
            "1.2.0": {},
            "2.0.0": {},
        },
    }
    pkg2 = Package("bar", 1)
    pkg2._metadata = {
        "info": {"name": "bar", "version": "0.3.0"},
        "releases": {
            "0.1.0": {},
            "0.1.1": {},
            "0.1.2": {},
            "0.1.3": {},
            "0.1.4": {},
            "0.1.5": {},
            "0.2.0": {},
            "0.3.0": {},
        },
    }

    pkg1.filter_all_releases(mirror.filters.filter_release_plugins())
    pkg2.filter_all_releases(mirror.filters.filter_release_plugins())

    assert pkg1.releases == {"1.2.0": {}, "2.0.0": {}}
    assert pkg2.releases == {"0.2.0": {}, "0.3.0": {}}


# TestLatestReleaseFilterUninitialized (no keep set)


def test_latest_release_uninitialized_compiles_patterns() -> None:
    mock_config(_NO_KEEP_CONFIG)

    plugins = bandersnatch.filter.LoadedFilters().filter_release_plugins()

    assert any(type(plugin) is latest_name.LatestReleaseFilter for plugin in plugins)
    plugin = next(
        plugin
        for plugin in plugins
        if isinstance(plugin, latest_name.LatestReleaseFilter)
    )
    assert plugin.keep == 0


def test_latest_releases_uninitialized() -> None:
    mock_config(_NO_KEEP_CONFIG)

    mirror = BandersnatchMirror(Path("."), Master(url="https://foo.bar.com"))
    pkg = Package("foo", 1)
    pkg._metadata = {
        "info": {"name": "foo", "version": "2.0.0"},
        "releases": {
            "1.0.0": {},
            "1.1.0": {},
            "1.1.1": {},
            "1.1.2": {},
            "1.1.3": {},
            "2.0.0": {},
        },
    }

    pkg.filter_all_releases(mirror.filters.filter_release_plugins())

    assert pkg.releases == {
        "1.0.0": {},
        "1.1.0": {},
        "1.1.1": {},
        "1.1.2": {},
        "1.1.3": {},
        "2.0.0": {},
    }
