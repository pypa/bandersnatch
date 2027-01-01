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

## Filters and `bandersnatch verify`

Since 8.5.0, `bandersnatch verify` applies every enabled filter plugin, as `bandersnatch mirror` does. Earlier versions applied only the release and release file filters, and ignored project filters (such as `blocklist_project`, `allowlist_project` and `regex_project`) and metadata filters (such as `size_project_metadata` and `regex_project_metadata`).

For a project excluded by a project or metadata filter, `verify` no longer checks its release files or downloads missing ones.

```{warning}
Since 8.5.0, `bandersnatch verify --delete` removes the release files of projects excluded by project or metadata filters. This includes packages fetched with `bandersnatch sync`, which does not run project filters. Earlier versions kept those files.

After upgrading or changing your filters, run `bandersnatch verify --delete --dry-run` first to list the files that would be removed.
Pause `mirror` and `sync` jobs before the preview and keep them paused through deletion. The deletion run scans the mirror again, so its results can differ if the mirror changes.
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
By default, bandersnatch does **not** resolve dependencies, directly or
recursively. `allowlist_project` matches normalized project names exactly and
mirrors only the projects you list. For example, allowlisting `boto3` does not
mirror `botocore` or `s3transfer`, nor their own dependencies such as
`python-dateutil`. A top-N list from download rankings usually includes many
popular dependencies, but it is not guaranteed to be complete.

If clients install only from your mirror, with no fallback to PyPI, an install
fails as soon as any dependency is missing. Turn on
[recursive dependency resolution](#recursive-dependency-resolution) to add
every dependency automatically.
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

bandersnatch reads these files with its own parser, which follows
[pip's format](https://pip.pypa.io/en/stable/reference/requirements-file-format/)
for comments, line continuations and options after a requirement. It differs from
pip in what it does with some lines:

- `-r other.txt` is not followed, and a warning is logged. List that file under
  `requirements` too.
- Constraints files (`-c`) are not applied. Those lines and other option lines, such
  as `-e` and `--index-url`, are skipped without a warning.
- For a URL or a local path, the project name comes from the file name, or from
  `#egg=` if the file name isn't an sdist or wheel. If that gives no valid name, or
  the marker after it is invalid, the line is skipped with a warning.

The `packages` lists under `[allowlist]` and `[blocklist]` use the same parser, but
there a line with only options, such as `-r other.txt`, is an error.

## Recursive dependency resolution

Set `resolve_dependencies = true` in `[allowlist]` and bandersnatch also
mirrors every transitive dependency of the allowlisted packages, so clients
can install them from the mirror alone. It works with all four allowlist
plugins: `allowlist_project` and `allowlist_release` resolve `packages`, and
`project_requirements` and `project_requirements_pinned` resolve the
requirements files.

bandersnatch doesn't resolve dependencies itself. It runs
[uv](https://docs.astral.sh/uv/) (`uv pip compile`), which is an optional
extra:

```shell
pip install "bandersnatch[resolver]"
```

The Docker image includes it. With `resolve_dependencies = true` and no usable
uv (missing, won't run, or older than 0.7.0), bandersnatch stops
before syncing and says where it looked. It never falls back to mirroring the
allowlist without its dependencies.

```ini
[plugins]
enabled =
    allowlist_project
    allowlist_release

[allowlist]
packages =
    requests
    django>=5.0
resolve_dependencies = true
; Resolve once per python version and mirror the union. Default: the python
; bandersnatch runs on.
resolver_python_versions =
    3.12
    3.13
    3.14
```

All the options, which live in `[allowlist]`:

| Option                     | Default                                      | Meaning                                                                                                                                                                                                                                                                                                                      |
| -------------------------- | -------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `resolve_dependencies`     | `false`                                      | Turn resolution on.                                                                                                                                                                                                                                                                                                          |
| `resolver`                 | `uv`                                         | The resolver backend. `uv` is the only one.                                                                                                                                                                                                                                                                                  |
| `resolver_python_versions` | the running python                           | Python versions to resolve for, one per line.                                                                                                                                                                                                                                                                                |
| `resolver_platforms`       | `universal`                                  | `universal` resolves for every platform and environment marker at once. Or list uv target platforms, one per line (for example `x86_64-manylinux_2_28`, `aarch64-apple-darwin`): one resolution runs per python version and platform.                                                                                        |
| `resolver_pin_versions`    | `false`                                      | `false` mirrors every version of a resolved dependency (subject to your other filters), which leaves clients room to resolve differently. `true` mirrors only the resolved versions: a much smaller mirror, but clients must resolve to exactly those versions. Explicitly listed packages always keep their own specifiers. |
| `resolver_cache_ttl`       | `86400`                                      | Seconds to reuse a resolution before resolving again. `0` resolves every run.                                                                                                                                                                                                                                                |
| `resolver_cache_file`      | `<mirror directory>/allowlist-resolved.json` | Where the resolution is cached. Other storage backends (such as S3) have no default: set a local path, or every run resolves again.                                                                                                                                                                                          |
| `resolver_index_url`       | `[mirror] master` + `/simple`                | The index uv reads metadata from.                                                                                                                                                                                                                                                                                            |
| `resolver_output_file`     | none                                         | Write the resolved allowlist, with the chain that pulled in each dependency, to this file for auditing or diffing between runs.                                                                                                                                                                                              |
| `resolver_uv_path`         | none                                         | Use this uv binary instead of looking for one.                                                                                                                                                                                                                                                                               |

How it behaves:

- **Best effort.** To stay efficient, we are starting with one version of each
  allowlisted package per python version and platform: the newest that uv can
  use. For `black>=25.1.0`, every matching `black` release is mirrored, but
  only the newest one's dependencies are resolved. An older release may need a
  package that the newest has dropped, or, with `resolver_pin_versions`, a
  dependency version that isn't mirrored. To cover particular versions, pin
  each one, such as `black==25.1.0` and `black==26.12.0`. A pin inside a range
  you also list narrows the resolution to that pin.
- **Caching.** Resolving fetches metadata for the whole dependency tree, so
  bandersnatch caches the result and reuses it for `resolver_cache_ttl` (a day
  by default). It resolves again sooner when the allowlist or a resolver
  option changes, so a new upstream dependency is noticed within a day.
- **Existing mirrors.** A sync normally only looks at packages that changed
  upstream since the last one. With resolution on, it also syncs every
  package that is new on the resolved allowlist, or wanted in other versions,
  since the last successful sync. No `--force-check` is needed.
  `allowlist-synced.json` in the mirror directory keeps track of this.
- **uv runs.** Each resolution runs uv once per python version and platform,
  plus one retry for each package that has no usable wheels there.
- **Parallelism.** uv fetches metadata with up to `[mirror] workers` requests
  at once, the same limit as the sync, and through the same
  [`proxy`](mirror_configuration.md#proxy).
- **No builds.** uv never builds a package to read its metadata. A package
  with no wheels for a python version is still allowlisted, but its
  dependencies there can't be resolved: bandersnatch logs a warning naming it,
  so you can list them yourself. A dependency like that isn't pinned by
  `resolver_pin_versions`, as the version needed there is unknown.
- **uv settings.** uv ignores `uv.toml` files. Of the `UV_*` environment
  variables, only those for connections, certificates, credentials and uv's
  own cache (such as `UV_CACHE_DIR` and `UV_HTTP_TIMEOUT`) are passed on. Any
  others, such as `UV_EXTRA_INDEX_URL`, could change the resolution.
- **Conflicting entries.** The allowlist is resolved as a whole if possible.
  If entries conflict, each requirements file is resolved on its own, and so
  is each entry for a package listed more than once (such as `idna==3.9` and
  `idna==3.10`). All the results are mirrored. If one entry needs a version
  that another entry's specifier excludes (`app` needs `shared==2`, and you
  list `shared==1`), that version is mirrored too.
- **Failures.** If the allowlist still can't be resolved (different packages in
  one list conflict, or a package doesn't exist), bandersnatch stops with uv's
  error rather than mirror an incomplete set.
- **Other filters still apply** to resolved dependencies. A dependency listed
  in `[blocklist] packages` with `blocklist_project` enabled is not mirrored,
  with a warning naming it and what needs it. `blocklist_release`,
  `latest_release`, `prerelease_release`, platform and size filters can
  remove the very version a dependency resolved to, without a warning.
- **Environment markers.** An allowlist entry with a marker, such as
  `foo ; python_version < "3.10"`, is still mirrored. But if its marker is
  false for every resolved python version, uv resolves nothing for it, so
  none of its dependencies are added.
- **Every command that loads the filters resolves.** Resolution runs when the
  allowlist plugins start, so `mirror`, `mirror --dry-run`, `sync` and
  `verify` all resolve (once per run, from the cache when it is fresh). With
  no fresh cache, even `verify` asks the index for the dependency tree's
  metadata.
  - `sync <packages>` syncs only the packages you name: it does not add their
    dependencies to the list. The expanded release filter still applies, so
    sync the dependencies by name if you need them.
  - `mirror --dry-run` and `verify --dry-run` resolve in memory only: they
    write no resolver cache and no `resolver_output_file`.

The INFO log always says which packages are allowlisted explicitly and which
were added by resolution, with the chain that pulled each one in:

```text
INFO: Allowlisted explicitly in [allowlist] packages (1): httpx
INFO: Resolved dependency 'h11' (0.16.0) added to allowlist: required by httpx -> httpcore -> h11
INFO: Recursive allowlist resolution: 1 explicit packages expanded to 7 (6 added via dependencies, all versions, subject to the other filters) for python 3.12, 3.13, 3.14 [universal]
INFO: Added via dependency resolution: anyio, certifi, h11, httpcore, idna, typing-extensions
```

Run with `--debug` to see the uv command lines, uv's raw output, cache hits and
misses, and how long resolution took.

### Example: our own CI

bandersnatch's integration test runs this feature against PyPI on Linux, macOS
and Windows. This is the filter part of its config,
[`ci.conf`](https://github.com/pypa/bandersnatch/blob/main/src/bandersnatch/tests/ci.conf):

```{literalinclude} ../src/bandersnatch/tests/ci.conf
---
language: ini
start-at: "[plugins]"
end-before: "; vim:"
---
```

[`test_runner.py`](https://github.com/pypa/bandersnatch/blob/main/test_runner.py)
then goes through what a real mirror does:

1. **First `bandersnatch mirror`.** uv resolves the four listed packages for
   each python version. `httpx` brings in `anyio`, `certifi`, `h11`, `httpcore`
   and `idna`, which aren't listed. `pyaib` has no wheels, so it is mirrored
   with a warning that its dependencies weren't resolved. Everything is
   mirrored, with only the resolved versions of each dependency.
1. **Second `bandersnatch mirror`.** The allowlist didn't change, so the cached
   resolution is used.
1. **`outcome` is added to the allowlist, then a third `bandersnatch mirror`.**
   The change triggers a new resolution. `outcome` and its dependency `attrs`
   are added to the existing mirror, without a full sync.
1. **Windows wheels are excluded with `exclude_platform`.** The test runs
   `bandersnatch verify --delete --dry-run` to check that the Windows wheels of
   `black` and their core metadata are listed but still on disk. Then it runs
   `bandersnatch verify --delete` and checks that those files are gone and a
   macOS wheel of the same release and its core metadata remain.
1. **`bandersnatch delete black`.** `black` is removed from the mirror. The
   packages it brought in stay.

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

Values that are not strings are matched as they are written in JSON, such as `true` for a yanked release file. This also applies to release file regex matching.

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
- `py3`, `py3.0` and every later minor version, such as `py3.15`

The bare `py2` / `py3` filter values match wheels that target a major version
without specifying a minor (e.g. `py3-none-any.whl`). These are tracked
alongside the version-specific filters in the `exclude_platform` plugin's
supported set.

Wheels that also run on a Python version you have not listed are kept. Stable
ABI wheels such as `cp37-abi3` run on every later CPython too, so listing Python
versions never excludes them. `py2.py3` wheels are excluded only if you list both
`py2` and `py3`. Platform and architecture keywords still apply to all of these
wheels.

A line can end with a comment (`py2.7  # end of life`). Any other value is
ignored, and a warning in the log names it.

## Keep only latest releases

You can also keep only the latest releases based on greatest [Version](https://packaging.pypa.io/en/latest/version.html) numbers.

```ini
[plugins]
enabled =
    latest_release

[latest_release]
keep = 3
sort_by = [version|time]
keep_invalid_versions = false
```

By default, the plugin does not filter out any release. You have to add the `keep` setting.
The default is to sort by `version` number (parsed according to semantic versioning).
As an alternative, `time` can be used to sort releases chronologically by upload time and select the last `keep` ones.
When sorting by `version`, names are ordered with `packaging.version`. A name that is not valid under PEP 440 cannot be ordered, and parsing it raises `InvalidVersion`, which used to stop the whole project from being mirrored. The plugin logs that name at debug level and leaves it out, including when the project has fewer releases than `keep`.

`latest_release` always selects the project's current version if any of its files pass the file filters.
For example, if the current version has only Windows wheels and you exclude Windows, `keep = 1` selects the newest remaining release.
Other release filters, such as `blocklist_release`, can still exclude a selected version.

Set `keep_invalid_versions = true` with `sort_by = version` to keep non-PEP 440 release names in addition to the selected latest versions. The option is ignored when sorting by upload `time`.

You should be aware that it can break requirements. Prereleases are also kept.

## Block projects above a specified size threshold

Some projects take up a lot of space: the [PyPI stats](https://pypi.org/stats/)
show the largest using over 100 GB each. If you want a wide range of projects
but have limited storage, use `size_project_metadata` to skip large projects.
It adds up the sizes of all files across all releases of each project.
This includes files that `latest_release` or `exclude_platform` would filter
out later.

```ini
[plugins]
enabled =
    size_project_metadata

[size_project_metadata]
max_package_size = 1G
```

Set `max_package_size` to a number of bytes or a value such as `1G` (1 GiB).
A project totaling exactly 1 GiB passes this filter. A project with two
600 MiB releases exceeds the limit, so bandersnatch skips the entire project.

Projects listed in `[allowlist] packages` bypass the size limit. In this
example, [numpy](https://pypi.org/project/numpy/) passes regardless of size.
Other projects must total at most 1 GiB.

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

Adding `allowlist_project` to the example above would restrict the mirror to
`numpy`, which would still bypass the size limit.

To apply the limit to a list of projects, use `project_requirements` and
leave out `[allowlist] packages`. Put `numpy`, `scapy` and `flask` on separate
lines in `/etc/bandersnatch/projects.txt`. (A relative `requirements_path` is
resolved from the directory you run `bandersnatch mirror` in.) This
configuration includes only projects in that file totaling at most 1 GiB each.

```ini
[plugins]
enabled =
    size_project_metadata
    project_requirements

[allowlist]
requirements_path = /etc/bandersnatch
requirements =
    projects.txt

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

- Projects listed in `[allowlist] packages` bypass the version count limits even when `allowlist_project` is enabled.
- Since version counts naturally grow over time, a package can cross the `max_versions` limit and stop updating, or a blocked package can cross the `min_versions` limit when new versions are uploaded. The operator can then add exception rules, run `bandersnatch mirror --force-check`, or prune the package from the mirror (using `bandersnatch delete <package_name>`).
