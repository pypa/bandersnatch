# Mirror filtering

_NOTE: All references to whitelist/blacklist are deprecated, and will be replaced with allowlist/blocklist in 5.0_

The mirror filter configuration settings are in the same configuration file as the mirror settings.
There are different configuration sections for the different plugin types.

Filtering Plugin package lists can use the
[PEP503](https://peps.python.org/pep-0503/#normalized-names) normalized
names. Any non-normalized names in `bandersnatch.conf` will be automatically
converted.

E.g. to Blocklist [discord.py](https://pypi.org/project/discord.py/) the string 'discord-py'
is correct, but 'discord.PY' will also work.

Plugins for release version filtering usually act in a way, that releases are only downloaded if all filter plugin rules are satisfied.
An exception to this rule is the `project_requirements_pinned` filter: if there is a version number/range specified no other filter are applied.
This allows smaller mirrors with newest versions and specifically needed ones.

## Plugins Enabling

The plugins setting is a list of plugins to enable.

Example (enable all installed filter plugins):

- *Explicitly* enabling plugins is now **mandatory** for *activating plugins*
- They will *do nothing* without activation

Also, enabling will get plugin's defaults if not configured in their respective sections.

```ini
[plugins]
enabled = all
```

Example (only enable specific plugins):

```ini
[plugins]
enabled =
    allowlist_project
    blocklist_project
    ...
```

## allowlist / blocklist filtering settings

The blocklist / allowlist settings are in configuration sections named **[blocklist]** and **[allowlist]**
these section provides settings to indicate packages, projects and releases that should /
should not be mirrored from PyPI.

This is useful to avoid syncing broken or malicious packages.

## packages

The packages setting is a list of python [pep440 version specifier](https://peps.python.org/pep-0440/#version-specifiers) of packages to not be mirrored. Enable version specifier filtering for blocklist and allowlist packages through enabling the 'blocklist_release' and 'allowlist_release' plugins, respectively.

Any packages matching the version specifier for blocklist packages will not be downloaded. Any packages not matching the version specifier for allowlist packages will not be downloaded.

Example:

```ini
[plugins]
enabled =
    blocklist_project
    blocklist_release
    allowlist_project
    allowlist_release

[blocklist]
packages =
    example1
    example2>=1.4.2,<1.9,!=1.5.*,!=1.6.*

[allowlist]
packages =
    black==18.5
    ptr
```

## Mirroring a subset of PyPI

Bandersnatch does not bundle an allowlist of popular packages because download
rankings change and a bundled list would quickly go stale. The community
maintains [Top PyPI Packages](https://hugovk.github.io/top-pypi-packages/)
independently of Bandersnatch and updates the rankings monthly.

Run this command to print the 1,000 most downloaded projects, indented for
`bandersnatch.conf`. Change `1000` to adjust the list length.

```shell
curl -fsSL https://hugovk.github.io/top-pypi-packages/top-pypi-packages.min.json \
  | python -c 'import json, sys; print("\n".join("    " + row["project"] for row in json.load(sys.stdin)["rows"][:1000]))'
```

For a Linux mirror, add these settings to your existing `bandersnatch.conf`.
Replace the two example names under `packages` with the command's output,
keeping the indentation. Rerun the command to refresh the list.

```ini
[plugins]
enabled =
    allowlist_project
    exclude_platform

[allowlist]
packages =
    numpy
    requests

[blocklist]
platforms =
    windows
    macos
    freebsd
```

```{warning}
Bandersnatch does **not** resolve dependencies, directly or recursively.
`allowlist_project` matches normalized project names exactly and mirrors only
the projects you list. For example, allowlisting `boto3` does not mirror
`botocore` or `s3transfer`, nor their own dependencies such as
`python-dateutil`. A top-N list from download rankings usually includes many
popular dependencies, but it is not guaranteed to be complete.

If clients install only from your mirror, with no fallback to PyPI, an install
fails as soon as any dependency is missing. Resolve the full dependency tree
of the projects you need (for example with `pip-compile` or
`uv pip compile`) and add every resolved project to the list, or use
[`project_requirements`](#requirements-files-filtering) with the resolved
requirements file. Automatic resolution is tracked in
[issue #2441](https://github.com/pypa/bandersnatch/issues/2441).
```

`exclude_platform` filters individual release files. Enable it in `[plugins]`
and list platforms under `[blocklist]` even when you use an allowlist.
These exclusions skip Windows, macOS and FreeBSD binaries while keeping
Linux wheels, pure-Python wheels (`*-none-any.whl`) and source distributions.
If you don't need older versions, also enable
[`latest_release`](#keep-only-latest-releases) and set `keep` in `[latest_release]`.

Before a large sync, preview the files and estimated download size.

```shell
bandersnatch -c bandersnatch.conf mirror --dry-run
```

To test the filters on a new mirror, try the two example projects first.
Check that the preview lists Linux wheels for NumPy, pure-Python wheels for
Requests and source distributions for both, with no `win_amd64` or `macosx_` wheels.

## Metadata Filtering

Packages and release files may be selected by filtering on specific metadata value.

General form of configuration entries is:

```ini
[filter_some_metadata]
tag:tag:path.to.object =
    matcha
    matchb
```

## requirements files Filtering

Packages and releases might be given as requirements.txt files

if requirements_path is missing it is assumed to be system root folder ('/')

```ini
[plugins]
enabled =
    project_requirements
    project_requirements_pinned
[allowlist]
requirements_path = /my_folder
requirements =
    requirements.txt
```

Requirements file can be also expressed as a glob file name. In the following example all the requirements files matching the `requirements-*.txt` pattern will be considered and loaded.

```ini
[plugins]
enabled =
    project_requirements
[allowlist]
requirements_path = /requirements
requirements =
    requirements-*.txt
```

### Project Regex Matching

Filter projects to be synced based on regex matches against their raw metadata entries straight from parsed downloaded json.

Example:

```ini
[regex_project_metadata]
not-null:info.classifiers =
        .*Programming Language :: Python :: 2.*
```

Valid tags are `all`,`any`,`none`,`match-null`,`not-null`, with default of `any:match-null`

Patterns use `re.match` and are anchored at the start of the value. Set `search = true` in this section to use `re.search` instead. `search` defaults to false.

All metadata provided by json is available, including `info`, `last_serial`, `releases`, etc. headings.

### Release File Regex Matching

Filter release files to be downloaded for projects based on regex matches against the stored metadata entries for each release file.

Example:

```ini
[regex_release_file_metadata]
any:release_file.packagetype =
    sdist
    bdist_wheel
```

Valid tags are the same as for projects. `search` is the same option and also defaults to false.

```ini
[regex_release_file_metadata]
search = true
none:release_file.filename =
    macosx_
```

With `search = true`, `macosx_` matches a filename that contains that text anywhere. Leave `search` unset to keep matching from the start. Patterns that already start with `.*`, including `.*macosx_.*` and `.*-freebsd.*`, match the same filenames with `re.match` and `re.search`, so `search = true` does not change them.

Metadata available to match consists of `info`, `release`, and `release_file` top level structures, with `info`
containing the package-wide info, `release` containing the version of the release and `release_file` the metadata
for an individual file for that release.

## Prerelease filtering

Bandersnatch includes a plugin to filter our pre-releases of packages. To enable this plugin simply add `prerelease_release` to the enabled plugins list.

```ini
[plugins]
enabled =
    prerelease_release
```

If you only want to filter out the pre-releases for some specific projects (e.g. with nightly updates), list them in the configuration like:

```ini
[filter_prerelease]
packages =
    duckdb
```

## Regex filtering

Advanced users who would like finer control over which packages and releases to filter can use the regex Bandersnatch plugin.

This plugin allows arbitrary regular expressions to be defined in the configuration, any package name or release version that matches will *not* be downloaded.

The plugin can be activated for packages and releases separately. For example to activate the project regex filter simply add it to the configuration as before:

```ini
[plugins]
enabled =
    regex_project
```

If you'd like to filter releases using the regex filter use `regex_release` instead.

The regex plugin requires an extra section in the config to define the actual patterns to used for filtering:

```ini
[filter_regex]
packages =
    .+-evil$
releases =
    .+alpha\d$
```

Note the same `filter_regex` section may include a `packages` and a `releases` entry with any number of regular expressions.

## Platform/Python-specific binaries filtering

This filter allows advanced users not interesting in Windows/macOS/Linux specific binaries to not mirror the corresponding files.

You can also exclude Python versions by their minor version (ex. Python 2.6, 2.7) if you're sure your mirror does not need to serve these binaries.

```ini
[plugins]
enabled =
    exclude_platform
[blocklist]
platforms =
    windows
    py2.6
    py2.7
```

Available platforms are:

- `windows`
- `macos`
- `freebsd`
- `linux`

To exclude a single CPU architecture without excluding the rest of its platform, use an architecture keyword:

- `aarch64`, `arm64`, `armv6l`, `armv7l`
- `amd64`, `x86_64`, `i686`, `win32`
- `ppc64`, `ppc64le`, `s390x`, `riscv64`, `loongarch64`
- `universal2`

```ini
[blocklist]
platforms =
    aarch64
    win32
```

An architecture keyword matches the architecture at the end of a file's platform tag (e.g. `manylinux_2_17_aarch64`, `macosx_11_0_arm64`, `win_amd64`), never a substring of the filename. So `ppc64` does not exclude `ppc64le` files, and a project whose name contains a keyword is unaffected. Pure wheels (`py3-none-any`) and source distributions are never excluded.

Keywords apply on **every** OS that uses that name, and each OS names the same chip differently:

| Keyword      | Linux       | macOS                  | Windows                  |
| ------------ | ----------- | ---------------------- | ------------------------ |
| `x86_64`     | `*_x86_64`  | `macosx_*_x86_64`      | — (Windows uses `amd64`) |
| `amd64`      | —           | —                      | `win_amd64`              |
| `aarch64`    | `*_aarch64` | — (macOS uses `arm64`) | —                        |
| `arm64`      | —           | `macosx_*_arm64`       | `win_arm64`              |
| `i686`       | `*_i686`    | —                      | — (Windows uses `win32`) |
| `win32`      | —           | —                      | `win32`                  |
| `universal2` | —           | `macosx_*_universal2`  | —                        |

To drop all 64-bit ARM builds, list both `aarch64` and `arm64`. To drop all 64-bit x86 builds, list both `x86_64` and `amd64`.

Available python versions are:

- `py2`, `py2.4` ~ `py2.7`
- `py3`, `py3.0` ~ `py3.14`

The bare `py2` / `py3` filter values match wheels that target a major version
without specifying a minor (e.g. `py3-none-any.whl`). These are tracked
alongside the version-specific filters in the `exclude_platform` plugin's
supported set.

## Keep only latest releases

You can also keep only the latest releases based on greatest [Version](https://packaging.pypa.io/en/latest/version.html) numbers.

```ini
[plugins]
enabled =
    latest_release

[latest_release]
keep = 3
sort_by = [version|time]
```

By default, the plugin does not filter out any release. You have to add the `keep` setting.
The default is to sort by `version` number (parsed according to semantic versioning).
As an alternative, `time` can be used to sort releases chronologically by upload time and select the last `keep` ones.
When sorting by `version`, names are ordered with `packaging.version`. A name that is not valid under PEP 440 cannot be ordered, and parsing it raises `InvalidVersion`, which used to stop the whole project from being mirrored. The plugin logs that name at debug level and leaves it out, including when the project has fewer releases than `keep`. The project's current version is always kept.

You should be aware that it can break requirements. Prereleases are also kept.

## Block projects above a specified size threshold

There is an increasing number of projects that consume a large amount of space.
At the time of writing (Jan 2021) the [stats](https://pypi.org/stats/) shows some
of the top projects consume over 100GB each, and the top 100 projects all consume
more than 8GB each.

If your usecase for a PyPI mirror is to have the diversity of packages but you
have storage constraints, it may be preferable to block large packages. This
can be done with the `size_project_metadata` plugin.

```ini
[plugins]
enabled =
    size_project_metadata

[size_project_metadata]
max_package_size = 1G
```

This will block the download of any project whose total size exceeds 1GB. (The
value of `max_package_size` can be either an integer number of bytes or a human-
readable value as shown.)

It can be combined with an allowlist to overrule the size limit for large projects
you are actually interested in and want make exceptions for. The following has the
logic of including all projects where the size is \<1GB *or* the name is
[numpy](https://pypi.org/project/numpy/).

```ini
[plugins]
enabled =
    size_project_metadata

[allowlist]
packages =
    numpy

[size_project_metadata]
max_package_size = 1G
```

If the allowlist_project is also enabled, then the filter becomes a logical
and, e.g. the following will include all projects where the size is \<1GB *and* the
name appears in the allowlist:

```ini
[plugins]
enabled =
    size_project_metadata
    allowlist_project

[allowlist]
packages =
    numpy
    scapy
    flask

[size_project_metadata]
max_package_size = 1G
```

Note that because projects naturally grow in size, one that was once within the
size can grow beyond the limit, and will stop being updated. It is then a choice
for the maintainer to make whether to add the package to the exception list
(and possibly run a `bandersnatch mirror --force-check`) or to prune the project
from the mirror (with `bandersnatch delete <package_name>`).

## Filter projects by version count

Some projects publish an extremely large number of versions, which can consume a significant amount of disk space or bandwidth. Alternatively, you might want to filter out packages that have very few releases, which might indicate early-stage, testing, or abandoned projects.

This can be done with the `versions_count_project_metadata` plugin, which blocks packages whose version count falls outside of configured limits.

```ini
[plugins]
enabled =
    versions_count_project_metadata

[versions_count_project_metadata]
min_versions = 3
max_versions = 500
```

This will block the download of any project that has fewer than 3 versions or more than 500 versions. (If `min_versions` is not specified or set to `0`, no minimum check is performed. If `max_versions` is not specified or set to `0`, no maximum check is performed. If `min_versions` is greater than `max_versions`, a warning is logged and the plugin is deactivated.)

Just like the `size_project_metadata` plugin:

- It can be combined with an `allowlist` (to allow/bypass specific packages as exceptions) or with `allowlist_project` (acting as a logical AND).
- Since version counts naturally grow over time, a package can cross the `max_versions` limit and stop updating, or a blocked package can cross the `min_versions` limit when new versions are uploaded. The operator can then add exception rules, run `bandersnatch mirror --force-check`, or prune the package from the mirror (using `bandersnatch delete <package_name>`).
