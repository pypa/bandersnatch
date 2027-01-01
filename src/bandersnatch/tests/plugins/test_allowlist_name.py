import codecs
from pathlib import Path

import pytest
from packaging.requirements import InvalidRequirement, Requirement

import bandersnatch.filter
import bandersnatch.storage
from bandersnatch.master import Master
from bandersnatch.mirror import BandersnatchMirror
from bandersnatch.package import Package
from bandersnatch.requirements import parse_package_lines
from bandersnatch.tests.mock_config import mock_config

# AllowList Project


def test__allowlist_project__loads__explicitly_enabled() -> None:
    mock_config(contents="""\
[mirror]
storage-backend = filesystem
workers = 2

[plugins]
enabled =
    allowlist_project
""")

    plugins = bandersnatch.filter.LoadedFilters().filter_project_plugins()
    names = [plugin.name for plugin in plugins]
    assert names == ["allowlist_project"]
    assert len(plugins) == 1


def test__allowlist_project__loads__default() -> None:
    mock_config("""\
[mirror]
storage-backend = filesystem
workers = 2

[plugins]
""")

    plugins = bandersnatch.filter.LoadedFilters().filter_project_plugins()
    names = [plugin.name for plugin in plugins]
    assert "allowlist_project" not in names


def test__allowlist_project__filter__matches__package() -> None:
    mock_config("""\
[mirror]
storage-backend = filesystem
workers = 2

[plugins]
enabled =
    allowlist_project

[allowlist]
packages =
    foo
""")

    mirror = BandersnatchMirror(Path("."), Master(url="https://foo.bar.com"))
    mirror.packages_to_sync = {"foo": ""}
    mirror._filter_packages()

    assert "foo" in mirror.packages_to_sync.keys()


def test__allowlist_project__filter__nomatch_package() -> None:
    mock_config("""\
[mirror]
storage-backend = filesystem
workers = 2

[plugins]
enabled =
    allowlist_project

[allowlist]
packages =
    foo
""")

    mirror = BandersnatchMirror(Path("."), Master(url="https://foo.bar.com"))
    mirror.packages_to_sync = {"foo": "", "foo2": ""}
    mirror._filter_packages()

    assert "foo" in mirror.packages_to_sync.keys()
    assert "foo2" not in mirror.packages_to_sync.keys()


def test__allowlist_project__filter__name_only() -> None:
    mock_config("""\
[mirror]
storage-backend = filesystem
workers = 2

[plugins]
enabled =
    allowlist_project

[allowlist]
packages =
    foo==1.2.3
""")

    mirror = BandersnatchMirror(Path("."), Master(url="https://foo.bar.com"))
    mirror.packages_to_sync = {"foo": "", "foo2": ""}
    mirror._filter_packages()

    assert "foo" in mirror.packages_to_sync.keys()
    assert "foo2" not in mirror.packages_to_sync.keys()


def test__allowlist_project__filter__varying__specifiers() -> None:
    mock_config("""\
[mirror]
storage-backend = filesystem
workers = 2

[plugins]
enabled =
    allowlist_project

[allowlist]
packages =
    foo==1.2.3
    bar~=3.0,<=1.5
""")
    mirror = BandersnatchMirror(Path("."), Master(url="https://foo.bar.com"))
    mirror.packages_to_sync = {
        "foo": "",
        "bar": "",
        "snu": "",
    }
    mirror._filter_packages()

    assert {"foo": "", "bar": ""} == mirror.packages_to_sync


def test__allowlist_project__filter__commented__out() -> None:
    mock_config("""\
[mirror]
storage-backend = filesystem
workers = 2

[plugins]
enabled =
    allowlist_project

[allowlist]
packages =
    foo==1.2.3   # inline comment
#    bar
""")
    mirror = BandersnatchMirror(Path("."), Master(url="https://foo.bar.com"))
    mirror.packages_to_sync = {
        "foo": "",
        "bar": "",
        "snu": "",
    }
    mirror._filter_packages()

    assert {"foo": ""} == mirror.packages_to_sync


# AllowList Release


def test__allowlist_release__loads__explicitly_enabled() -> None:
    mock_config("""\
[plugins]
enabled =
    allowlist_release
""")

    plugins = bandersnatch.filter.LoadedFilters().filter_release_plugins()
    names = [plugin.name for plugin in plugins]
    assert names == ["allowlist_release"]
    assert len(plugins) == 1


def test__allowlist_release__doesnt_load__explicitly__disabled() -> None:
    mock_config("""\
[mirror]
storage-backend = filesystem
workers = 2

[plugins]
enabled =
    allowlist_package
""")

    plugins = bandersnatch.filter.LoadedFilters().filter_release_plugins()
    names = [plugin.name for plugin in plugins]
    assert "allowlist_release" not in names


def test__allowlist_release__filter__matches__release() -> None:
    mock_config("""\
[mirror]
storage-backend = filesystem
workers = 2

[plugins]
enabled =
    allowlist_release
[allowlist]
packages =
    foo==1.2.0
""")

    mirror = BandersnatchMirror(Path("."), Master(url="https://foo.bar.com"))
    pkg = Package("foo", 1)
    pkg._metadata = {
        "info": {"name": "foo"},
        "releases": {"1.2.0": {}, "1.2.1": {}},
    }

    pkg.filter_all_releases(mirror.filters.filter_release_plugins())

    assert pkg.releases == {"1.2.0": {}}


def test__allowlist_release__filter__matches__release__commented__inline() -> None:
    mock_config("""\
[mirror]
storage-backend = filesystem
workers = 2

[plugins]
enabled =
    allowlist_release
[allowlist]
packages =
    foo==1.2.0      # some inline comment
""")

    mirror = BandersnatchMirror(Path("."), Master(url="https://foo.bar.com"))
    pkg = Package("foo", 1)
    pkg._metadata = {
        "info": {"name": "foo"},
        "releases": {"1.2.0": {}, "1.2.1": {}},
    }

    pkg.filter_all_releases(mirror.filters.filter_release_plugins())

    assert pkg.releases == {"1.2.0": {}}


def test__allowlist_release__dont__filter__prereleases() -> None:
    mock_config("""\
[mirror]
storage-backend = filesystem
workers = 2

[plugins]
enabled =
    allowlist_release
[allowlist]
packages =
    foo<=1.2.0
""")

    mirror = BandersnatchMirror(Path("."), Master(url="https://foo.bar.com"))
    pkg = Package("foo", 1)
    pkg._metadata = {
        "info": {"name": "foo"},
        "releases": {
            "1.1.0a2": {},
            "1.1.1beta1": {},
            "1.2.0": {},
            "1.2.1": {},
            "1.2.2alpha3": {},
            "1.2.3rc1": {},
        },
    }

    pkg.filter_all_releases(mirror.filters.filter_release_plugins())

    assert pkg.releases == {"1.1.0a2": {}, "1.1.1beta1": {}, "1.2.0": {}}


def test__allowlist_release__casing__no__affect() -> None:
    mock_config("""\
[mirror]
storage-backend = filesystem
workers = 2

[plugins]
enabled =
    allowlist_release
[allowlist]
packages =
    Foo<=1.2.0
""")

    mirror = BandersnatchMirror(Path("."), Master(url="https://foo.bar.com"))
    pkg = Package("foo", 1)
    pkg._metadata = {
        "info": {"name": "foo"},
        "releases": {"1.2.0": {}, "1.2.1": {}},
    }

    pkg.filter_all_releases(mirror.filters.filter_release_plugins())

    assert pkg.releases == {"1.2.0": {}}


# AllowList Requirements


def test__allowlist_requirements__loads__explicitly_enabled() -> None:
    mock_config("""\
[mirror]
storage-backend = filesystem
workers = 2

[plugins]
enabled =
    project_requirements_pinned
""")

    plugins = bandersnatch.filter.LoadedFilters().filter_release_plugins()
    names = [plugin.name for plugin in plugins]
    assert names == ["project_requirements_pinned"]
    assert len(plugins) == 1


def test__allowlist_requirements__doesnt_load__explicitly__disabled() -> None:
    mock_config("""\
[mirror]
storage-backend = filesystem
workers = 2

[plugins]
enabled =
    allowlist_package
""")

    plugins = bandersnatch.filter.LoadedFilters().filter_release_plugins()
    names = [plugin.name for plugin in plugins]
    assert "project_requirements" not in names


def test__allowlist_requirements__filter__matches__release(tmp_path: Path) -> None:
    with open(tmp_path / "requirements.txt", "w") as fh:
        fh.write("""\
#    This is needed for workshop 1
#
foo==1.2.0             # via -r requirements.in
""")

    mock_config(f"""\
[mirror]
storage-backend = filesystem
workers = 2

[plugins]
enabled =
    project_requirements
    project_requirements_pinned
[allowlist]
requirements_path = {tmp_path}
requirements =
    requirements.txt
""")

    mirror = BandersnatchMirror(Path("."), Master(url="https://foo.bar.com"))
    pkg = Package("foo", 1)
    pkg._metadata = {
        "info": {"name": "foo"},
        "releases": {"1.2.0": {}, "1.2.1": {}},
    }

    pkg.filter_all_releases(mirror.filters.filter_release_plugins())

    assert {"1.2.0": {}} == pkg.releases


def test__allowlist_requirements__filter__matches__release_latest(
    tmp_path: Path,
) -> None:
    with open(tmp_path / "requirements.txt", "w") as fh:
        fh.write("""\
foo==1.2.0             # via -r requirements.in
""")

    mock_config(f"""\
[mirror]
storage-backend = filesystem

[plugins]
enabled =
    project_requirements
    project_requirements_pinned
    latest_release
[latest_release]
keep = 2
[allowlist]
requirements_path = {tmp_path}
requirements =
    requirements.txt
""")

    mirror = BandersnatchMirror(Path("."), Master(url="https://foo.bar.com"))
    pkg = Package("foo", 1)
    pkg._metadata = {
        "info": {"name": "foo"},
        "releases": {"1.2.0": {}, "1.2.1": {}, "1.2.2": {}},
    }

    pkg.filter_all_releases(mirror.filters.filter_release_plugins())

    assert {"1.2.0": {}} == pkg.releases


def test__allowlist_requirements__filter__find_files(tmp_path: Path) -> None:
    absolute_file_path = tmp_path / "requirements.txt"
    with open(absolute_file_path, "w") as fh:
        fh.write("""\
#    This is needed for workshop 1
#
foo==1.2.0             # via -r requirements.in
""")

    mock_config(f"""\
[mirror]
storage-backend = filesystem
workers = 2

[plugins]
enabled =
    project_requirements
[allowlist]
requirements =
    {absolute_file_path}
""")

    mirror = BandersnatchMirror(Path("."), Master(url="https://foo.bar.com"))
    mirror.packages_to_sync = {"foo": "", "bar": "", "baz": ""}
    mirror._filter_packages()
    assert {"foo": ""} == mirror.packages_to_sync


def test__allowlist_requirements__filter__requirements__pip__options(
    tmp_path: Path,
) -> None:
    absolute_file_path = tmp_path / "requirements.txt"
    with open(absolute_file_path, "w") as fh:
        fh.write("""\
--extra-index-url https://self-hosted-foo.netname/simple
--trusted-host self-hosted-foo.netname
foo==1.2.0             # via -r requirements.in
""")

    mock_config(f"""\
[mirror]
storage-backend = filesystem
workers = 2

[plugins]
enabled =
    project_requirements
[allowlist]
requirements =
    {absolute_file_path}
""")

    mirror = BandersnatchMirror(Path("."), Master(url="https://foo.bar.com"))
    mirror.packages_to_sync = {"foo": "", "bar": "", "baz": ""}
    mirror._filter_packages()
    assert {"foo": ""} == mirror.packages_to_sync


def test__allowlist_requirements__filter__find__glob__files(tmp_path: Path) -> None:
    with open(tmp_path / "requirements-project1.txt", "w") as fh:
        fh.write("""\
#
foo==1.2.0             # via -r requirements.in
""")

    with open(tmp_path / "requirements-project2.txt", "w") as fh:
        fh.write("""\
#
bar==2.3.0             # via -r requirements.in
""")

    with open(tmp_path / "project3.txt", "w") as fh:
        fh.write("""\
#
baz==4.5.1             # via -r requirements.in
""")

    mock_config(f"""\
[mirror]
storage-backend = filesystem
workers = 2

[plugins]
enabled =
    project_requirements
[allowlist]
requirements_path = {tmp_path}
requirements =
    # Importing all the requirements-*.txt from the chosen folder
    requirements-*.txt
""")

    mirror = BandersnatchMirror(Path("."), Master(url="https://foo.bar.com"))
    mirror.packages_to_sync = {"foo": "", "bar": "", "baz": ""}
    mirror._filter_packages()

    assert "foo" in mirror.packages_to_sync
    assert "bar" in mirror.packages_to_sync
    assert "baz" not in mirror.packages_to_sync


def test_requirements_glob_preserves_subdirectories(tmp_path: Path) -> None:
    for directory, package in [("app", "foo"), ("tools", "bar")]:
        (tmp_path / directory).mkdir()
        (tmp_path / directory / "requirements.txt").write_text(f"{package}==1.0\n")
    (tmp_path / "requirements.txt").write_text("baz==2.0\n")

    mock_config(f"""\
[plugins]
enabled =
    project_requirements
    project_requirements_pinned
[allowlist]
requirements_path = {tmp_path}
requirements =
    */requirements.txt
""")
    filters = bandersnatch.filter.LoadedFilters()
    (project,) = filters.filter_project_plugins()
    (release,) = filters.filter_release_plugins()

    for name in ("foo", "bar"):
        assert project.filter({"info": {"name": name}})
        assert release.filter({"info": {"name": name}, "version": "1.0"})
        assert not release.filter({"info": {"name": name}, "version": "2.0"})
    assert not project.filter({"info": {"name": "baz"}})


def test__allowlist_requirements__filter__requirements__utf16__encoding(
    tmp_path: Path,
) -> None:
    absolute_file_path = tmp_path / "requirements.txt"
    with open(absolute_file_path, "w", encoding="UTF-16") as fh:
        fh.write("""\
foo==1.2.0             # via -r requirements.in
""")

    mock_config(f"""\
[mirror]
storage-backend = filesystem
workers = 2

[plugins]
enabled =
    project_requirements
[allowlist]
requirements =
    {absolute_file_path}
""")

    mirror = BandersnatchMirror(Path("."), Master(url="https://foo.bar.com"))
    mirror.packages_to_sync = {"foo": "", "bar": "", "baz": ""}
    mirror._filter_packages()
    assert {"foo": ""} == mirror.packages_to_sync


def test__allowlist_requirements_pinned__utf16__encoding(tmp_path: Path) -> None:
    absolute_file_path = tmp_path / "requirements.txt"
    absolute_file_path.write_text("foo==1.2.0\n", encoding="UTF-16")

    mock_config(f"""\
[plugins]
enabled =
    project_requirements_pinned
[allowlist]
requirements =
    {absolute_file_path}
""")

    (plugin,) = bandersnatch.filter.LoadedFilters().filter_release_plugins()
    info = {"name": "foo"}
    assert plugin.filter({"info": info, "version": "1.2.0"})
    assert not plugin.filter({"info": info, "version": "1.2.1"})


@pytest.mark.parametrize("encoding", ["UTF-32", "UTF-32-LE", "UTF-32-BE"])
def test__allowlist_requirements__filter__requirements__utf32__encoding(
    tmp_path: Path, encoding: str
) -> None:
    # A UTF-32 little-endian BOM starts with the UTF-16 little-endian BOM,
    # so the longer BOM has to be recognised first or the file is decoded
    # as UTF-16 and every other character is a NUL.
    bom = {
        "UTF-32": b"",
        "UTF-32-LE": codecs.BOM_UTF32_LE,
        "UTF-32-BE": codecs.BOM_UTF32_BE,
    }[encoding]
    absolute_file_path = tmp_path / "requirements.txt"
    absolute_file_path.write_bytes(bom + "foo==1.2.0\n".encode(encoding))

    mock_config(f"""\
[plugins]
enabled =
    project_requirements_pinned
[allowlist]
requirements =
    {absolute_file_path}
""")

    (plugin,) = bandersnatch.filter.LoadedFilters().filter_release_plugins()
    info = {"name": "foo"}
    assert plugin.filter({"info": info, "version": "1.2.0"})
    assert not plugin.filter({"info": info, "version": "1.2.1"})


def test__allowlist_requirements__parses_hash_pinned_lines() -> None:
    requirements = parse_package_lines([
        "foo==1.2.0 --hash=sha256:aaaa --hash=sha256:bbbb",
        "--hash=sha256:cccc",
        "bar==2.0.0",
    ])

    assert {r.name for r in requirements} == {"foo", "bar"}


def test__allowlist_requirements__derives_names_from_urls_and_paths() -> None:
    requirements = parse_package_lines([
        "https://example.com/foo-1.0.tar.gz",
        "./dist/bar-2.0-py3-none-any.whl",
        "file:///tmp/baz-3.0.tar.gz",
        "https://example.com/qux-1.0%2Bcu118-py3-none-any.whl",
    ])

    assert {r.name for r in requirements} == {"foo", "bar", "baz", "qux"}


def test__allowlist_requirements__skips_unparseable_urls(
    caplog: pytest.LogCaptureFixture,
) -> None:
    requirements = parse_package_lines([
        "https://example.com/download",
        "foo==1.0",
    ])

    assert {r.name for r in requirements} == {"foo"}
    assert "Skipping requirement line" in caplog.text


def test__allowlist_requirements__still_rejects_malformed_requirements() -> None:
    with pytest.raises(InvalidRequirement):
        parse_package_lines(["foo=1.0", "bar==2.0"])


def test__allowlist_requirements__comment_ending_in_backslash() -> None:
    requirements = parse_package_lines(["# C:\\mirror\\", "foo==1.2.0", "bar==2"])

    assert {r.name for r in requirements} == {"foo", "bar"}


def test__allowlist_requirements__ignores_other_pip_options() -> None:
    requirements = parse_package_lines(
        ['foo==1.2.0 ; python_version > "3.8" --config-settings "a=b"']
    )

    assert {str(r) for r in requirements} == {'foo==1.2.0; python_version > "3.8"'}


def test__allowlist_requirements__filter__matches__release_with_hash_pins(
    tmp_path: Path,
) -> None:
    # pip-compile --generate-hashes output, with the hashes on continuation lines
    with open(tmp_path / "requirements.txt", "w") as fh:
        fh.write("""\
#
# This file is autogenerated by pip-compile with Python 3.12
#
foo==1.2.0 \\
    --hash=sha256:aaaa \\
    --hash=sha256:bbbb
    # via -r requirements.in
""")

    mock_config(f"""\
[mirror]
storage-backend = filesystem
workers = 2

[plugins]
enabled =
    project_requirements
    project_requirements_pinned
[allowlist]
requirements_path = {tmp_path}
requirements =
    requirements.txt
""")

    mirror = BandersnatchMirror(Path("."), Master(url="https://foo.bar.com"))
    pkg = Package("foo", 1)
    pkg._metadata = {
        "info": {"name": "foo"},
        "releases": {"1.2.0": {}, "1.2.1": {}},
    }

    pkg.filter_all_releases(mirror.filters.filter_release_plugins())

    assert {"1.2.0": {}} == pkg.releases


@pytest.mark.parametrize("line", ["- foo", "--foo", "git+https://example.com/foo"])
def test__allowlist_project__rejects_lines_without_a_requirement(line: str) -> None:
    # Skipping it would leave the allowlist empty, which mirrors every project
    mock_config(f"""\
[plugins]
enabled =
    allowlist_project
[allowlist]
packages =
    {line}
""")

    with pytest.raises(InvalidRequirement):
        bandersnatch.filter.LoadedFilters().filter_project_plugins()


@pytest.mark.parametrize(
    "line, expected",
    [
        ("foo==1 #note", "foo==1"),
        ("foo==1\t# note # more", "foo==1"),
        (f"foo==1 --hash=sha256:{'a' * 64}  # note", "foo==1"),
        ("foo @ https://e.com/x.zip#subdirectory=a", None),
        ('foo @ https://e.com/x.zip#sha256=ab ; python_version < "3.10"', None),
        ("https://e.com/foo-1.0.tar.gz#sha256=ab  # note", "foo"),
        ("./foo-1.0.tar.gz#sha256=ab", "foo"),
        ("./foo-1.0.tar.gz#subdirectory=a/b  # note", "foo"),
        ("/x/foo-1.0-py3-none-any.whl#sha256=ab", "foo"),
    ],
)
def test_comments_and_url_fragments(line: str, expected: str | None) -> None:
    """Like pip, only a # at the start of a line or after whitespace is a comment"""
    assert parse_package_lines([line], strict=True) == {Requirement(expected or line)}


@pytest.mark.parametrize("line", ["foo#note", "foo==1#note"])
def test_comment_needs_whitespace(line: str) -> None:
    with pytest.raises(InvalidRequirement):
        parse_package_lines([line])
