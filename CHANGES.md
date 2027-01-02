# Unreleased

## Documentation

- Document `storage-filesystem-manage-permissions` and fix the filesystem storage section heading in the storage options docs `PR #2508`

# 8.6.2

## Changed behavior

- A comment in an allowlist, blocklist or requirements file now needs whitespace before its `#`, as in pip. Write `foo #note`, because `foo#note` is now an error. `PR #2505`
- Allowlist lines with a URL or path followed by a marker, or a URL with `#egg=`, used to be skipped with a warning. Their projects are now mirrored, so some mirrors will download more packages. `PR #2506`

## Bug Fixes

- Read more requirement lines the way pip does. A URL or path followed by a marker (`https://example.com/foo-1.0.tar.gz ; python_version > "3"`) keeps the marker, and a URL such as `git+https://example.com/foo.git#egg=foo` gives the project `foo`. Lines like these used to be skipped with a warning or lose their marker, so some mirrors will download more packages. `-r other.txt` in a requirements file is still not followed, but now logs a warning. `PR #2506`
- Keep URL fragments such as `#subdirectory=src` and any following environment marker when resolving allowlist requirements. A comment now starts at the beginning of a line or after whitespace, as in pip, so `foo#note` is now an error and must be written `foo #note`. `PR #2505`
- A failed write through `rewrite()` or `update_safe()` no longer leaves the partial temporary file (`.index.html.<random>` and the like) behind in the mirror directory. Repeated failures used to accumulate them there. `PR #2502`
- `verify` with the S3 backend no longer downloads every core metadata (`.metadata`) file again on each run. PyPI gives no size for these files, and the S3 check compared the stored size with 0. `PR #2503`
- `exclude_platform` accepts any Python version, so `py3.15` works. The list stopped at `py3.14`, and a later version was ignored without a message. A comment after a platform (`windows  # note`) is now left out, as in `[blocklist] packages`. Its words used to be read as platforms, and `in` matched `linux`, which dropped every Linux wheel. Any other unknown value is logged as a warning. `PR #2501`
- `bandersnatch delete` now asks the storage backend for a package's saved JSON in both places, the way it already read the file. The second check used a local `Path.exists()`, so the two checks could disagree when the backend does not hand back local paths. `PR #2504`
- Exclude `bandersnatch.tests` from built wheels while keeping tests in the source distribution. `PR #2500`
- `sync_release_files` and `verify` now read a release file's upload time through one helper. A release file that leaves `upload_time_iso_8601` out made the sync fail with `KeyError`, and one that sets it to null failed with `AttributeError`; a null value also failed `verify`. Such a file is now treated as uploaded at the epoch, which is how `verify` already read a missing value. `PR #2499`
- `bandersnatch delete` with `hash-index = true` no longer removes the simple pages of other projects when the project has a one-character name. `delete q` used to remove all of `simple/q`, which also holds projects such as `qrcode` and `quart`. `PR #2498`

# 8.6.1

## Bug Fixes

- Log why a package was not synced when the error is a `TypeError` or `ValueError`, such as an untrusted TLS certificate, invalid JSON or an invalid upload time. `mirror`, `sync` and `verify --json-update` used to skip the package without a reason in the log, and `stop-on-error` did not stop on these errors or on a checksum mismatch. `PR #2485`
- Read a UTF-32 requirements file for the allowlist as UTF-32. Its little-endian byte order mark starts with the UTF-16 one, so the file was decoded as UTF-16 and parsing failed on the NUL characters. `PR #2494`
- The `latest_release` filter with `sort_by = time` no longer crashes the sync when a release file has no `upload_time_iso_8601`, which an index other than PyPI can leave out. A release without it now sorts as the oldest. `PR #2488`
- `regex_project_metadata` and `regex_release_file_metadata` can match values that are not strings, such as `yanked`, `size` and `last_serial`. They are matched as written in JSON, so `none:release_file.yanked = true` drops yanked files. Such a pattern used to raise an error, so the whole package was skipped. `PR #2486`
- Accept a trailing slash in `root_uri` and `download-mirror`, as the documentation examples write them. File URLs used to get a double slash (`https://files.pythonhosted.org//packages/...`), which files.pythonhosted.org answers with 404. `PR #2496`
- The PEP 691 JSON simple page gives the reason a file was yanked, as the HTML page does. It used to write only `true`, so pip showed `Reason for being yanked: <none given>`. `PR #2495`

## CI / test

- Run mirror startup and download tests in their own temporary directories so they cannot overwrite files in the shared temporary directory. `PR #2487`

# 8.6.0

## New Features

- The `latest_release` filter can optionally keep non-PEP 440 release names with `keep_invalid_versions = true` when sorting by version. `PR #2470`

## Bug Fixes

- `verify` rejects a `verifiers` count below 1 and treats a JSON directory containing only hidden files as empty. In either case, `verify --delete` could remove every release file. `PR #2483`
- `exclude_platform` keeps stable ABI wheels when it excludes the Python version they are tagged with. A `cp37-abi3` wheel also runs on every later CPython, but excluding `py3.7` dropped it. Excluding `py2` no longer drops `py2.py3` wheels. Run `bandersnatch mirror --force-check` to add the missing files to an existing mirror. `PR #2478`
- `bandersnatch mirror` now refuses a worker count below 1 instead of running a sync that downloads nothing. `PR #2480`
- `latest_release` no longer reserves a slot for a version after file filters remove all of its files. With `keep = 1`, this could leave the index empty and cause `verify --delete` to remove every release. `PR #2481`
- The PEP 691 JSON simple page leaves out `requires-python` and `upload-time` for a release file whose metadata has no value. It used to write `null` or an empty string, and uv rejects the whole page if `upload-time` is either. `PR #2472`
- `verify --delete` no longer removes the release files of a package whose saved JSON metadata cannot be read. It now deletes nothing in that case, names the packages and exits with status 1. Release files without a valid size in the metadata are kept too. `PR #2468`
- `bandersnatch sync` now exits with status 1 if a requested package fails to sync or does not exist on the master server. It used to exit with 0. `PR #2469`
- Leaving out the command (`mirror`, `sync`, `verify` or `delete`) after an option, such as `bandersnatch --debug`, now ends with a usage error and status 2. It used to raise `AttributeError`. `PR #2482`
- Read `[blocklist] packages` like `[allowlist] packages`, so an inline comment (`foo  # note`) no longer raises `InvalidRequirement`, and decode UTF-16 requirements files for `project_requirements_pinned` as `project_requirements` does. `PR #2471`
- `mirror --force-check` now checks all packages when an earlier sync left a `todo` list. It used to sync only the packages on that list, also with `--dry-run`. `PR #2473`
- The `version_range_release_file_metadata` filter keeps a release file with an invalid `requires_python`, such as `>=3.6.*`, as pip does, and `not-null:` drops a file without a value. Both used to raise an error that was not logged, so the whole package was skipped and later `mirror` runs only retried that package. `PR #2479`

## CI / test

- Test that `verify --delete` removes previously mirrored Windows wheels and their core metadata after enabling `exclude_platform`, while keeping a macOS wheel of the same release. `PR #2476`

## Documentation

- Explain how `size_project_metadata` counts release files and how to enforce the size limit on a list of projects. `PR #2474`
- Warn about concurrent writes during `verify --delete` and its dry run. `PR #2477`

# 8.5.0

## Changed behavior

- `bandersnatch verify` now applies project and metadata filter plugins, as `mirror` does. **`verify --delete` now removes release files of projects excluded by those filters, including ones fetched with `bandersnatch sync`.** Earlier versions kept them. Run `bandersnatch verify --delete --dry-run` first to list what would be removed. Filter plugins are also initialized once per verify run instead of per package. `PR #2465`

## Bug Fixes

- Strip `--hash` options from a requirement and join its continuation lines before parsing an allowlist requirements file, so a `pip-compile --generate-hashes` file no longer raises `InvalidRequirement` at startup. `PR #2460`
- Derive allowlist project names from bare artifact URLs and local paths, as pip does, and skip URLs and paths that don't name a project with a warning instead of failing to load the allowlist. `PR #2464`
- Sort kept index versions by their timestamp rather than by the whole file name, so a project whose serial gains a digit no longer has its newest page deleted while an older one is kept. `PR #2462`

# 8.4.0

## New Features

- Optionally mirror the transitive dependencies of allowlisted packages: set `resolve_dependencies = true` in `[allowlist]`. bandersnatch resolves them with uv (`pip install "bandersnatch[resolver]"`, included in the Docker image), caches the result for a day by default, and logs which packages were added by resolution and what required them. Tested in CI against PyPI on Linux, macOS and Windows. `PR #2453`

## Documentation

- Explain how to check local mirror disk usage on the filesystem backend. `PR #2449`
- Show how to generate an allowlist from PyPI download rankings and mirror just those projects. `PR #2439`

## Other

- Test that syncing without filter plugins keeps non-PEP 440 release files and lists them in the JSON Simple index. `PR #2450`
- Explain how to check mirror completeness and why `verify` can miss entire projects. `PR #2447`
- Explain why `size_project_metadata` skips a project in debug logs, including its total release file size and the configured limit. `PR #2429`

## Bug Fixes

- Preserve subdirectories when matching requirements files with an allowlist glob such as `*/requirements.txt`. `PR #2448`
- `verify --json-update` and `delete` now fetch package JSON through the same metadata request as `mirror` and write it through the configured storage backend, so refreshed JSON lands in S3 when using the S3 backend. `PR #2437`
- Keep a release file path inside the mirror directory. A package file URL can be made to point outside the mirror directory. `PR #2430`
- Filter every PEP 440 pre-release spelling (such as `1.0a`, `1.0c1`, `1.0.dev`, `1.0.RC1`) in `prerelease_release`. `PR #2440`

# 8.3.0

## New Features

- Add `mirror --dry-run` to list pending downloads by project and estimate their size without changing the mirror. `PR #2426`
- Allow `exclude_platform` to exclude a single CPU architecture (e.g. `aarch64`, `win32`, `universal2`) instead of a whole platform. Architecture keywords match only a file's platform tag, so `ppc64` does not exclude `ppc64le` and project names are never matched. See the filtering docs for how each OS names its architectures. `PR #2416`

## Bug Fixes

- Honor `match-null` and `not-null` in `none:` regex metadata filters. A missing or null field now passes under `none:` and `none:match-null:` (the default), instead of always being filtered out. Use `none:not-null:` to keep the old behavior of dropping projects and files whose field is null. `PR #2427`
- Reset the saved S3 serial when running `mirror --force-check` so an existing serial no longer causes an incremental sync. `PR #2417`
- Reduce memory usage during `verify --delete` by indexing release-file paths in a temporary SQLite database and limiting the number of pending deletions. `PR #2418`

# 8.2.2

## New Features

- Accept any algorithm in `hashlib.algorithms_guaranteed` for `digest_name` (excluding the `shake_*` extendable-output functions), instead of any OpenSSL-provided `hashlib.algorithms_available` name. This keeps digest validation consistent across hosts and matches the PEP 691 hash registry. `PR #2414`

## Bug Fixes

- Use the configured `digest_name` when verifying and downloading release files, rather than always comparing a `sha256` value. With `digest_name` other than `sha256` and `compare-method = hash`, every sync previously deleted and re-downloaded every file because the local sha512 hash was compared against a sha256 checksum. `PR #2414`

# 8.2.1

## Other

- Write compact simple index JSON with one `json.dumps` call instead of `json.dump`. Pretty JSON is unchanged. `PR #2396`

## Bug Fixes

- Match `[filter_prerelease] packages` against the canonical project name, so projects whose PyPI name is not canonical (e.g. `Django`) have their pre-releases filtered `PR #2402`
- Skip releases without files when sorting `latest_release` candidates by upload time, instead of failing with `IndexError` `PR #2395`
- Avoid creating local directories for S3 locks when using filelock 4.2.1 `PR #2376`
- Avoid prerelease-setting deprecation warnings in release allowlist and blocklist filters `PR #2375`

# 8.2.0

## New Features

- Add `delete_missing_packages` (default false). During `bandersnatch mirror`, a `PackageNotFound` package with readable local JSON metadata has the release blobs and simple API pages named by that metadata deleted. Only files strictly under `packages/` are removed; a URL that names a directory, including the mirror root, is skipped. Stale serials are unchanged, and the todo list is left to `cleanup_todo`. `PR #2369`

## Bug Fixes

- Add `--skip-json-fetch` option to `bandersnatch delete` to skip fetching JSON metadata from PyPI for packages not found locally, allowing deletion of packages that have been removed from PyPI `PR #2362`
- When `cleanup_todo` is enabled, or `bandersnatch mirror --cleanup-todo` is passed, packages that raise `PackageNotFound` are removed from the todo list. The default stays off. Stale serials stay on the list, and mirrored files are not deleted. If rewriting the todo fails, the error is recorded and the mirror continues. `PR #2361`

# 8.1.0

## New Features

- `regex_project_metadata` and `regex_release_file_metadata` accept `search = true` to match patterns with `re.search`. The default remains `re.match`. `PR #2358`

## Bug Fixes

- Skip non-PEP 440 versions in the `latest_release` plugin when sorting by version, and still keep the project's current version `PR #2357`
- Skip release files whose names the storage cannot represent (for example from absurdly long version strings) with a one-line error instead of failing the package sync, and exclude the skipped files from the generated simple indexes `PR #2359`

# 8.0.0

## New Features

- Mirror PEP 658 / PEP 714 core metadata files: when upstream advertises a `core-metadata` checksum for a release file (live on pypi.org's JSON API since [warehouse #20193](https://github.com/pypi/warehouse/pull/20193)), the extracted metadata is downloaded to `RELEASE_FILE.metadata` alongside the release file and checksum verified. Generated simple indexes advertise the files via the PEP 714 `data-core-metadata` (+ legacy `data-dist-info-metadata`) HTML attributes and the `core-metadata` JSON key, letting pip resolve dependencies without downloading full release files. Controlled by the new `[mirror] core-metadata` option (default `true`). `bandersnatch verify` re-fetches missing/corrupt core metadata files (use `--json-update` to backfill an existing mirror) and `bandersnatch delete` removes them. Checksum selection prefers the configured `digest_name`, then `sha256`, then any hashlib supported digest upstream offers `PR #2311`
- Verify abstraction layer: add `Storage.verify_files()`, `Storage.iter_package_files()`, `Storage.set_hash()`, and `Storage.delete_package_file()` so each storage backend can implement integrity checking optimally. The filesystem default retains existing behaviour; the S3 backend now uses concurrent `HeadObject` calls with stored sha256 metadata, eliminating full-file downloads on the happy path. `PLUGIN_API_REVISION` bumped to 2. `PR #2286`
- New `[s3] verify_concurrency` option (default `50`) controls the maximum number of simultaneous S3 API calls during `bandersnatch verify`. Verify runs on its own thread pool and HTTP connection pool sized to this value, decoupled from `[mirror] workers` (capped at 10 for PyPI politeness) since verify only touches your own bucket. Tune relative to your S3 request-rate limit and mirror size.
- S3 client is now configured with botocore `adaptive` retry mode so transient `SlowDown` throttle responses from S3 are absorbed automatically rather than crashing a long-running verify run. The retry ceiling is configurable via the new `[s3] max_attempts` option (default `10`). A `WARNING` is logged if throttling persists after all retries.
- `bandersnatch verify` now honours `compare-method` and `digest_name` config settings (previously always performed a sha256 hash regardless of config). The S3 backend's `verify_files` honours `compare-method` too: `stat` mode trusts a matching upload time with no content read, while `hash` mode always confirms content.
- S3 verify now back-fills hash metadata for legacy objects on first verify (unless `--dry-run`), making future runs use only fast `HeadObject` calls; upload time and digest are validated and stored via the storage backend, with `.s3keep` logic moved fully into the S3 plugin.
- Core verify and mirror flows now rely on storage backend methods (`set_hash`, etc.) for hash and metadata handling, enabling backend-specific optimizations.
- Mirror skip checks use `Storage.release_file_is_current()`; S3 certifies with one `HeadObject`, migrates legacy objects on first check, and stamps metadata on `PutObject`. Storage plugins must accept optional `file_metadata` on `rewrite()`. `PR #2296`
- Remove legacy XML-RPC support paths; metadata sync now uses only the PEP 691 Simple API `PR #2276`
- Allow configuring any PEP691 compliant digest that the index offers `PR #2262`
- Use hashlib.file_digest() to calculate file hashes when verifying `PR #2277`
- Add new `versions_count_project_metadata` filter plugin to filter packages by total version count `PR #2281`
- Update get_hash() method for filesystem storage backend to use hashlib.file_digest() `PR #2288`
- `bandersnatch verify` logs the count and total size of release files it downloads (or would download with `--dry-run`); release files without a usable `size` in metadata are skipped; `--delete` dry-run and delete actions log via the application logger. `PR #2290`

## CI / test

- Add Python 3.15 to CI matrix and supported versions `PR #2239`
- Declare workflow-level `permissions: contents: read` on the 8 remaining workflows (CVE-2025-30066 hardening) `PR #2241`
- Skip base class tests in test runs `PR #2263`
- Transitioned from unittest.TestCase to pytest fixtures (`PR #2265`, `PR #2273`, `PR #2274`)
- Replace MinIO Docker container with moto in-memory mock for S3 tests `PR #2272`
- Bump filelock to 3.29.6 and update lock-file assertions to expect the persisted `.lock` file on Unix; filelock >=3.29.5 keeps Unix lock files after release (filelock PR #577) to avoid a lock-reuse race, while Windows still best-effort removes it `PR #2304`

## Documentation

- Docs: add troubleshooting for Simple API JSON mirroring `PR #2145`
- Docs: list all supported python versions for `exclude_platform` in filtering configuration `PR #2232`
- Docs: document running the full test suite against a specific Python version via Docker

## Bug Fixes

- Fix `cleanup = true` deleting the live simple index directory of mixed case package names (e.g. `ACMPlus`) on case insensitive filesystems (macOS APFS / Windows NTFS): the legacy non PEP 503 dir and the normalized dir are the same directory there, so cleanup now skips dirs that resolve to the live simple dir `PR #2311`
- Drop `setuptools` from runtime requirements: nothing in bandersnatch imports `setuptools`/`pkg_resources` anymore (plugin loading uses `importlib.metadata`), so it is no longer declared in `install_requires` or the pinned requirements files. It remains only as the PEP 517 build backend in `pyproject.toml` `PR #2306`
- Fix broken `bandersnatch_docker_compose` symlinks (`Dockerfile`, `nginx.conf`) whose targets included a trailing newline, leaving them unresolvable on disk `PR #2280`
- Fix `mirror --force-check` to reset the mirror serial via the configured storage backend so it works with non-local backends such as S3 (previously used a local `shutil.move()` to `/tmp`) `Issue #2278`, `PR #2279`
- Demote per-package filter matching logs from INFO to DEBUG to reduce noise during mirror and verify runs `PR #2193`
- Exclude PEP 600 `manylinux_2_*` wheel tags when `exclude_platform = linux` is configured `PR #2151`

# 7.1.0

## New Features

- Make filesystem permissions management configurable `PR #2137`

# 7.0.1

## New Features

- Add musllinux platform tag to list of excludable Linux platforms `PR #2109`

# 7.0.0

## New Features / big changes

- Default to simple API for api-method for package listing `PR #2089`
  - Replaces xmlrpc on PyPI and paves the way for it to be deprecated
    - It also allows mirrors to mirror from other mirrors
- Remove py3.11 support `PR #2082`
- Remove swift support `PR #2081`

## CI / test

- Move all main CI integration tests to simple API
  - One dedicated 3.14 xmlrpc test left until deletion
- Unittests only test simple API

# 6.8.0

## New Features

- Declare support for python 3.14 `PR #2079`
  - Move Docker to 3.14 too `PR #2080`

# 6.7.0

## New Features

- Declare support for python 3.13 `PR #1848`
- Add support PEP691 simple API for package metadata (off by default till 7.0) `PR #2075`

## Bug Fixes

- Support reading HTTP proxy URLs from environment variables, and SOCKS proxy URLs from the 'mirror.proxy' config option `PR #1861`
- Remove usage of deprecated datetime.datetime.utcnow()
- Make our custom Exceptions pass B042 (#2074)

## CI

- Dependabot `reviewers` configuration option being replaced by code owners `PR #1943`

# 6.6.0

## New Features

- Add arbitrary configuration option for S3 Storage Backend Boto3 calls `PR #1697`
- Add pytest marker to allow skipping of S3 tests `PR #1766`
- Added HTTPS support in Docker Compose + Enabled bind-mount volume for Nginx config + add documentation in README.md `PR #1653`
- Initial support for python 3.12 `PR #1728`
- Move Docker images to 3.12 `PR #1733`
  - Removing swift builds due to lack or assistance - Happy to bring back if you're willing to help maintain
- Move black, mypy + pyupgrade to >= 3.11 codebase `PR #1734`
- Allow non-HTTPS-enabled mirrors `PR #1765`
- Correct example config `PR #1807`

## Documentation

- Updated documentation for `[mirror]` configuration options `PR #1669`
- Updated documentation `PR #1760`

## Bug Fixes

- Fix event loop usage and test setup to move to latest test deps `PR #1829`
- Fix filtering for verify to fix deletion `PR #1690`
- Drop `types-pkg_resources` `PR #1793`
- Fix config file value interpolation for the `diff-file` option `PR #1715`
- Fix diff-file being created when the option wasn't set `PR #1716`
- Provide default values for most config options in the `[mirror]` section `PR #1740`
- Fix command execution by `runner.py` - `PR #1753`

## Deprecation

- Move from pkg_resources to importlib_metadata for filter entry point usage `PR #1739`

# 6.5.0

## New Features

- Add option to filter releases based on upload time `PR #1594`
- `project_requirements_pinned` with a pinned version (range) disables additional release filter for this package `PR #1601`
- Add command configuration for bandersnatch in Docker Compose, including 'mirror' default, 'verify' and 'once' options, improve documentation for docker compose, and added "Removing the Repository" section in Docker Compose README with a link in the main README. `PR #1645`

# 6.4.0

- Move JSON Simple API to version 1.1 (as per PEP700) `PR #1557`
- Move to >= 3.10 project `PR #1457`

## Bug Fixes

- Support `py2` + `py3` bdist file name filtering `PR #1495`

# 6.3.0

## Bug Fixes

- Fix digest used for file hashes in PEP 691 simple JSON file output `PR #1442`
  - The `digest_name` setting from configuration (default value: `sha256`) will now be used for both HTML and JSON files.
  - This mirrors pypi.org ("Warehouse") behavior
  - Please use `bandersnatch mirror --force-check` to regenerate all your mirror's simple API
    - `bandersnatch sync` could also be a way to update important packages faster too

# 6.2.0

## New Features

- Add scandir() as Storage plugin API to speedup large directory read when generating global index `PR #1340`
- Declare support for Python 3.11 `PR #1338`
- Move Docker to build in 3.11 `PR #1341`
- Add "--force-check" parameter to runner.py `PR #1347`

## Bug Fixes

- Fixed read of requirement files with non UTF-8 encoding - compatible with pip `PR #1387`
- Type checking fixed to pass mypy > 1.0.0
- Don't attempt docker on forks `PR #1336`

## Notice

- This will be the last python 3.8 and 3.9 tested version. Going to plan to be >= 3.10

# 6.1.0

## New Features

- Add a `packages` config under `[filter_prerelease]` for prerelease filter to filter only specified packages. `PR #1328`

## Dropped Support

- Dropped LegacyVersion support for latest_name plugin `PR #1315`
- No longer issue PURGE requests on StalePage exceptions as PyPI now requires authentication `PR #1335`

## CI

- Format with black `--preview` style `PR #1313`
  - I contribute to black and want to help find bugs ...

# 6.0.1

## Bug Fixes

- Fixed JSON only mirroring adding correct path to diff_file_list `PR #1248`
- Fixed requirements file parsing when it contains pip options `PR #1231`

## New Features

- Added the possibility to limit the time range in which the docker image runner can execute the bandersnatch mirroring activity.
  This can be done by providing an optional command line argument with like `--hours-range 23-7` where the interval is expressed
  as `<start_hour>-<end_hour>`. `PR #1232`
- Add support for globbing in the allowed requirements list.
  User can specify `requirements*.txt` or `*.txt` to merge multiple requirements files `PR #1230`

# 6.0.0

## New Features

- Add [PEP691](https://peps.python.org/pep-0691/) simple index support `PR #1154`
- Add example nginx serving for PEP 691 `PR #1161`

# 5.3.0 (2022-07-29)

## New Features

- Add delete and verify support in s3 (and maybe swift) storage backend `PR #1142`
- Add `--skip-simple-root` option for `bandersnatch sync` command `PR #1145`

## Other

- Replace pyup with dependabot
  - Resulted in lots of depdendencies updating
- Docs typo fixes

# 5.2.0 (2022-05-02)

## New Features

- Add PEP 629 header to Simple API HTML `PR #1122`
- Added support to exclude specific Python minor versions `PR #1110` - Thanks **davidkim83**
- Add S3 Docker Image building `PR #1092`

## Other

- Got Swift usage documentation
- Move Docker containers to Python 3.10 `PR #1092`
- Python 3.10 is now supported `PR #1073` - Thanks **isidentical**
- Move minio docker image running to official image

# 5.1.1 (2021-12-14)

## Bug fixes

- Fix debug output for package changes at end of mirror operation `PR #1066` - Thanks **forky2**

## Other

- Update lots of dependency version pins
- Fix documentation build CI

# 5.1.0 (2021-11-02)

## New Features

- Add support of downloading packages from alternative mirror `PR #928` -- Thanks **happyaron**
- Add support of s3 storage `PR #886` -- Thanks **LeoQuote**

## Bug fixes

- Add bandersnatch command line help to the documentation main page `PR #920` - Thanks **ichard26**
- Generate data-yanked tag in simple page `PR #931` - Thanks **happyaron**
- Protect repository metadata from being trashed when disk is full `PR #962` - Thanks **happyaron**
- Fix tox to used pinned requirements\*.txt files for deps - `PR #1011` - Thanks **cooperlees**

## Documentation

- Add Storage Options documentation `PR #1006` - Thanks **cooperlees**
- Update all dependencies to latest except pyparsing + docutils

## Dependencies

- Change pyup to run monthly + auto add skip_news `PR #1043` - Thanks **cooperlees**

# 5.0.0 (2021-4-28)

## New Features

- bandersnatch is now a >= 3.8 Python project
- New size_project_metadata filter plugin, which can deny download of projects larger than defined threshold - `PR #806`
- Add option to compare file size and upload time instead of sha256sum for downloading - `PR #822`
- Add optional uvloop support - `PR #891` - Thanks **cooperlees**
- Move to official docker upload action w/arm64 images uploaded - `PR #896` - Thanks **cooperlees**

## Deprecations

- blacklist/whitelist will no longer work in bandersnatch configuration - `PR #897` - Thanks **cooperlees**
  - Please use allowlist/denylist respectively

## Bug Fixes

- Unused storage plugins are loaded and cause non-fatal errors if dependencies are missing - `PR #799` - Thanks **electricworry**
- Replaced usages of `asynctest` with `unittest.mock` in tests - `PR #807` and `PR #856` - Thanks **ichard26**
- Remove debugging line that loads entire files into memory. - `PR #858` - Thanks **asrp**
- Removed terrible isinstance check of unittest.Mock in mirror.py - `PR #859` - Thanks **ichard26**
- Put potential time consuming IO operations into executor - `PR #877`
- Migrated Markdown documentation from recommonmark to MyST-Parser + docs config clean up - `PR #879` - Thanks **ichard26**
- Use `shutil.move()` for temp file management - `PR #883` - Thanks **happyaron**
- Fixed logging bug in `SizeProjectMetadataFilter` to show it activated - `PR #889` - Thanks **cooperlees**
- Attempt to wrap all potentially block calls in a ThreadPoolExecutor - `PR #894` - Thanks **cooperlees**

# 4.4.0 (2020-12-31)

## New Features

- Build a swift and non swift docker image - `PR #754`
- Split Docker Build to accept build args to optionally include swift support - `PR #741` - Thanks **nlaurance-pyie**
- Slimmer docker image - `PR #738` - Thanks **nlaurance-pyie**
- Renamed black/white to block/allow lists - `PR #737` - Thanks **nlaurance-pyie**
- packages allowlist can be defined from requirements like files - `PR #739` - Thanks **nlaurance-pyie**
- Simplify logging around filters - `PR #678` - Thanks **@dalley**

## Bug Fixes

- Handling of timeouts that can occur in verify. - `PR #785` - Thanks **electricworry**
- Added retry logic on timeouts when fetching metadata - `PR #773` - Thanks **gerrod3**
- Fix links, improve docs CI, and improve external object linking - `PR #776` - Thanks **ichard26**
- Handle 404 status for json verify - `PR #763` - Thanks **electricworry**
- Clean up isort config after upgrade to 5+ - `PR #767` - Thanks **ichard26**
- Remove duplicate max() target serial finding code + update typing - `PR #745`
- swift.py: use BaseFileLock's lock_file property - `PR #699` - Thanks **hauntsaninja**
- Move to latest isort + mypy fixes - `PR #706`
- Update change log url in project metadata - `PR #673` - Thanks **@abn**

# 4.3.0 (2020-8-25)

## New Features

- Add SOCKS proxy support to aiohttp via aiohttp-socks - `PR #668`
- Add support for skipping mirroring release files (metadata only) - `PR #670` - Thanks **@abn**

## Bug Fixes

- Move GitHub actions to v2 tags - `PR #666` - Thanks **@ryuichi1208**

# 4.2.0 (2020-8-20)

## New Features

Thanks to RedHat engineers **@dalley** + **@gerrod3** for all this refactor work in PR #591

- New generic Mirror class to perform Python metadata syncing
  - *(previous Mirror class has been renamed to BandersnatchMirror)*
- Package's filter methods are now part of its public API
- New `errors.py` file to house Bandersnatch specific errors

## Internal API Changes

- Old Mirror class has been renamed to BandersnatchMirror. Performs same functionality with use of new Mirror API.
- BandersnatchMirror now performs all filesystem operations throughout the sync process including the ones previously
  in Package.
- Package no longer performs filesystem operations. Properties `json_file`, `json_pypi_symlink`, `simple_directory`
  and methods `save_json_metadata`, `sync_release_files`, `gen_data_requires_python`, `generate_simple_page`,
  `sync_simple_page`, `_save_simple_page_version`, `_prepare_versions_path`, `_file_url_to_local_url`,
  `_file_url_to_local_path`, `download_file` have all been moved into BandersnatchMirror. Package's `sync` has been
  refactored into Bandersnatch's `process_package`.
- Package class is no longer created with an instance of Mirror
- StaleMetadata exception has been moved to new errors.py file
- PackageNotFound exception has been moved to new errors.py file

## Bug Fixes

- Fixed Fix latest_release plugin to ensure latest version is included - `PR #660` - Thanks **@serverwentdown**

## 4.1.1 (2020-8-12)

### Bug Fixes

- Fixed name parsing issue for allow/blocklist project filters - `PR #651` - Thanks **@gerrod3**

# 4.1.0 (2020-8-9)

*Storage abstraction refactor + Type Annotating!*

## New Features

- bandersnatch is now 100% type annotated - `PRs #546 #561 #592 #593` - Thanks **@ichard26** + **@rkm**
- Move to storage abstraction - `PR #445` - Thanks **@techalchemy**
  - Can now support more than just filesystem e.g. swift
- Add `sync` subcommand to force a sync on a particular PyPI package - `PR #572` - Thanks **@z4yx**
- Added new allowlist filter - `PR #626` - Thanks **@gerrod3**
- Make webdir/pypi/json/PKG symlinks relative - `PR #637` - Thanks **@indrat**
  - Makes mirror files more portable
- Add __main__ and program name override to ArgumentParser - `PR #643` - Thanks **@rkm**
  - Allow non pkg_resources install to work

## Internal API Changes

- Refactored the removal of releases for release_plugins to happen inside of Package `PR #608` - Thanks **@gerrod3**
- Minor refactor of Package class `PR #606` - Thanks **@dralley**
- Refactored filter loading into separate class `PR #599` - Thanks **@gerrod3**
- Move legacy directory cleanup to mirror.py `PR #586`
- Move verify to use Master for HTTP calls - `PR #555`
- Move http request code for package metadata to master.py - `PRs #550` - Thanks **@dralley**

## Bug Fixes

- Fixed allow/blocklist release filtering pre-releases - `PR #641` - Thanks **@gerrod3**
- Casefold *(normalize per PEP503)* package names in blacklist/whitelist plugins config - `PR #629` - Thanks **@lepaperwan**
- Fix passing package info to filters in verify action. `PR #638` - Thanks **@indrat**
- Fix todo file removal - `PR #571`
- Introduce a new `global-timeout` config option for aiohttp coroutines - Default 5 hours - `PR #540` - Thanks **@techalchemy**
- Many doc fixes - `PRs #542 #551 #557 #605 #628 #630` - Thanks **@pgrimaud** + **@ichard26** + **@hugovk**
- Move to setting timeout only on session + 10 * total_timeout (over sock timeouts) - `PR #535`
- Stop using `include_package_data` option in setup.cfg to get config files included in more installs - `PR #519`

## 4.0.3 (2020-5-7)

- Change aiohttp-xmlrpc to use Master.session to ensure config shared - `PR #506` - Thanks **@alebourdoulous** for reporting
  - e.g. Maintin trust of proxy server environment variables

## 4.0.2 (2020-4-26)

- Raise for error HTML response on all aiohttp session requests - `PR #494 / #496` - Thanks **@windtail**
- Pass str to shutil.move due to Python bug - `PR #497` - Thanks **@SanketDG**
- Some more type hints added to `verify.py` - `PR #488` - Thanks **@SanketDG**
- Ignore `atime` on stat in test `test_package_sync_does_not_touch_existing_local_file` comparison
  as it causes stat compare fail on a slower run - `PR #487` - Thanks **@SanketDG**

## 4.0.1 (2020-4-5)

- Pass correct aiohttp timeout objects - `PR #478`
- Replace pkg_resources with importlib.resources - `PR #479` - Thanks **@SanketDG**

# 4.0.0 (2020-3-29)

*asyncio aiohttp refactor*

- Replace requests with aiohttp - `PR #440`
  - Replace xmlrpc2 with aiohttp-xmlrpc - `PR #404`
- Only store PEP503 Normalized Simple API directories - `PR #465 + #455`
- Flag errors when KeyboardInterrupt raised during sync - `PR #421`
- Finish Windows Support + Add CI - `PRs #469 + #471` - Thanks **@FaustinCarter**
- Autobuild Docker images with master - `PR #88` - Thanks **@abitrolly**
- Only print conf deprecations if found in config - `PR #327`
- Add PyPI metadata and Python version plugin filters - `PR #391` - Thanks **@TemptorSent**
- Add in *GitHub Actions CI* for Linux (Ubuntu), MacOSX + Windows

# 3.6.0 (2019-09-24)

- Add `delete` subcommand to delete specific PyPI Packages from mirror - `PR #324`

# 3.5.0 (2019-09-14)

- Add support for differential file generation - Thanks **@artagel** - `PR #313`

## 3.4.1 (2019-06-18)

- Match prerelease versions with multiple digit suffixes - Thanks **@indrat**

# 3.4.0 (2019-05-30)

- Fix keep_index_versions by removing symlinks for non normalized_legacy_simple_directory
  index.htmnl - `Fixes #262` - Thanks **@ipbeegle**
- Version plugin api + allow external plugins + move to setup.cfg - `Fixes ` - Thanks **@dwighthubbard**
- Add in support for `[plugins]` config section with deprecation warning till 4.0
- Add a Maintainers guide + Mission Statement to README.md
- Lots of doc fixes - `Fixes #217-#222` - Thanks **@vinayak-mehta**
- Add last_serial in index.html - `Fixes #141` - Thanks **@rene-d**
- Rewrite of FilterReleasePlugin filter function - `Fixes #196` - Thanks **@rene-d**

## 3.3.1 (2019-04-14)

- Make plugins logs less noisy and more stateful (don't initialize multiple times) - `Fixes #134 #147 #193 #195`
- Latest releases plugin always keeps current version - `Fixes #196` - Thanks **@rene-d**

# 3.3.0 (2019-04-11)

- Add latest version and specific platform plugins - `Fixes #49` - Thanks **@rene-d**
- Generate data-requires-python attributes in index.html - `Fixes #68` - Thanks **@z4yx**
- Make package filtering logging less noisy when disabled - `Fixes #146`
- Many pyup.io dependency upgrades

# 3.2.0 (2019-01-25)

- Change plugins to be off unless explicitly enabled via configuration - `Fixes #142`
- Change all path interactions to use **Pathlib** for more Windows support - `Addresses #23`
- Add a MacOS CI Run with azure pipelines
- Move test_runner from shell to Python for Windows - `Addresses #23`
- More testing improvements and refactor for verify.py
- We now have a reference Docker file + runner.py - `Fixes #113`
- Many pyup.io dependency upgrades

### Known Bug

- From 3.0.0 we've been implicitly turning on *ALL* plugins - This version reverses that

## 3.1.3 (2018-12-26)

- Print help message when no arguments given to bandersnatch - Thanks **@GreatBahram**
- aiohttp >= 3.5.0 test and we no longer have `.netrc` error message

## 3.1.2 (2018-12-02)

- Load default config or passed in config file only *(not both)* - `Fixes #95` - Thanks **@GreatBahram**
- Add `--force-check` to mirror to enable full PyPI Syncs - `Fixes #97` - Thanks **@GreatBahram**

## 3.1.1 (2018-11-25)

- Add missing `filelock` dependency to `setup.py` `Fixes #93`

## 3.1.0 (2018-11-25)

- Store N versions of index.html - `Fixes #9` - Thanks **@yeraydiazdiaz**
- Add CI Integration test - `Fixes #78` - Thanks **@cooperlees**
- Test / pin to latest dependencies via PyUP - `Fixes #70` - Thanks **@cooperlees**
- Revert pinning versions in `setup.py` - `Fixes #81`
- Add Pre-release + regex filter plguins `Fixes #83` - Thanks **@yeraydiazdiaz**

## 3.0.1 (2018-10-30)

- Fix setup.py *url* to point at GitHub (https://github.com/pypa/bandersnatch)

# 3.0.0 (2018-10-30)

- Move to asyncio executors around request calls `Fixes #81` *(on BitBucket)*
- Use platform.uname() to support Windows `Fixes #19`
- Add **bandersnatch verify** subcommand to re-download + delete unneeded packages `Fixes #8` + many follow on Issues during testing - Thanks **electricworry** & **tau3** for testing + fixes!
- Introduce much more Lint checks (black, isort, mypy) other than flake8 - Thanks **@asottile**
- Make tox run lint checks + print out test coverage - Thanks **@cooperlees**
- Add whitelist + blacklist plugins - Thanks **@dwighthubbard**
- Add generated documentation - Thanks **@dwighthubbard**
- Move to requiring Python >= 3.6.1 `Fixes #66`

**Moved to GitHub @ PyCon US 2018 - All `Fixes` now refer to GitHub issues**

## 2.2.1 (2018-05-01)

- Fix missed MANIFEST.in change for this file :P `Fixes #108` - Thanks **@cooperlees**

## 2.2.0 (2018-03-28)

- Allow digest_name to be specified. `Fixes #105` - Thanks **@ewdurbin** !
- synchronize generated index pages with warehouse - Thanks **@ewdurbin** !
- Allow root_uri to be configured - Thanks **@ewdurbin** !
  - This is how warehouse (pypi.org) will function

## 2.1.3 (2018-03-04)

- Change version from using pkg_resources and set it in package __init__.py.
  `Fixes #98`.
- Add ability to blacklist packages to sync via conf file. `Fixes #100`.

## 2.1.2

- Add saving of JSON metadata grabbed from pypi.facebook.com for syncing `Fixes #91` - Thanks **@cooperlees**
  - Can be disabled via config and disabled by default
  - bandersnatch symlinks WEB_ROOT/pypi/PKG_NAME/json to WEB_ROOT/json/PKG_NAME

## 2.1.0

- Fix proxy usage. A bug in the usage of requests on our XMLRPC client
  caused this to break. You can now set `*_proxy` environment variables
  and get them picked up properly. `Fixes #59`.
- Add a dict returned from mirror.synchronize() to show deleted
  and added files from the last run
- Fix sorting of releases to use filename and not url
- Tweak atomic file writes in utils.rewrite() to prefix the temporary
  file with the 'hidden' filename of the destination adding more
  support for hashed POSIX filesystems like GlusterFS. - Thanks **@cooperlees**

# 2.0.0 (2017-04-05)

- Move to Python 3. - Thanks **@cooperlees** !

  Official support starts with Python 3.5 but might get away with using an
  earlier version of Python 3 (maybe 3.3 or so). However, we plan to start
  using Python 3.5 features (like *asyncio*) in the near future, so please
  be advised that running with an older version of Python 3 is not
  a supported option for the long term.

- General update of our dependencies to pave the road for Python 3 support.

- Remove residual references to the old "statistics" script that isn't in
  use any longer.

- Fix return code -- we accidentally returned 1 on successful runs
  as debugging code was mixed in the main call. `Fixes #67`.

- Make the package-specific simple pages human-readable again. `Fixes #71`.

## 1.11 (2016-05-18)

- Add option to dir-hash index files. See
  https://bitbucket.org/pypa/bandersnatch/pull-requests/22/add-option-to-dir-hash-index-files for a lot more information. Thanks
  @iwienand!

- Fix an edge case: IO errors while marking off packages as "done"
  could result in crashing workers that would result in bandersnatch
  getting stuck. Thanks **@wjjt**!

## 1.10.0.1 (2016-05-11)

- Brownbag release for re-upload. My train's Wifi broke while uploading
  ending up with a partial file on PyPI. Can your train service do better
  than mine?

## 1.10 (2016-05-11)

This is release is massively supported by **@dstufft** getting bandersnatch
back in sync with current packaging ecosystem changes. All clap your hands
now, please.

- Refactor the generation update code to avoid weird update paths
  due to, well, my personal kink: 'over complication'.

- Generate the simple index ourselves instead of copying it from PyPI.

- Support files hosted on a separate domain.

- Implement PEP 503 normalization rules while also providing support
  for legacy and very legacy clients.

## 1.9 (2016-04-21)

- Fix a long standing, misunderstood bug: a non-deleting mirror would
  delete packages if they were fully removed from PyPI. `Fixes #61`

## 1.8 (2015-03-16)

- Don't require a X-PyPI-Last-Serial header on file downloads.
  (Thanks to **@dstufft**.)

- Increase our generation to help mirrors recover potential
  setuptools corruption after some data bug on PyPI.

## 1.7 (2014-12-14)

- Fixes #54 by reordering the simple index page and file fetching
  parts. Thanks **@dstufft** for the inspiration.

- Stop syncing serversig files and even start removing them.

## 1.6.1 (2014-09-24)

- Create a new generation to enforce a full sync when upgrading.
  This is required to get the canonical names for all packages.

## 1.6 (2014-09-24)

- Implement canonical package directory names to support an upcoming PIP
  release and other tools. (Thanks to **@dstufft**)

- Fix a race condition where workers could get stuck indefinitely waiting for
  another item in a depleted queue. (Thanks to **@hongqn**)

## 1.5 (2014-07-21)

- Delete broken tests that I forgot to remove.

- Reduce the officially sanctioned maximum number of connections.

## 1.4 (2014-04-15)

- Move towards replacing the XMLRPC API with JSON to make our requests
  cacheable. Also reduces the amount of requests needed dramatically.

- Remove apache stats script as this information is no longer being used anyway.

## 1.3 (2014-02-16)

- Move to xmlrpc2 to get SSL verification on XML-RPC calls, too. (`Fixes #40` and
  big thanks to **@ewdurbin**)

## 1.2 (2014-01-08)

- Potential performance improvement: use requests' session object to allow HTTP
  pipelining. Thanks to Wouter Bolsterlee for the recommendation in `Fixes #39`.

## 1.1 (2013-11-26)

- Made code Python 2.6 compatible. Thanks to **@ewdurbin** for the pull request.

## 1.0.5 (2013-07-25)

- Refactor lock acquisition to avoid shadowing exceptions when creating the
  lockfile vs. acquiring the lock.

- Move from distribute back to setuptools.

## 1.0.4 (2013-07-10)

- Slight brownbag release: the requirements.txt accidentally included a
  development version of py.test due to my usage of mr.developer.

## 1.0.3 (2013-07-08)

- Fix brownbag release with broken 'stable' tag and missing requirements.txt
  update.

## 1.0.2 (2013-07-08)

- Generate the index simple page ourselves: its not signed anyway and helps
  PyPI caching more aggressively.

- Add a py.test plugin to actually show a green bar. Hopefully will be
  integrated into py.test in the near future.

- Fix dealing with inconsistent todo files: empty files or with an incorrect
  header will just be deleted and processing resumes at the last known good
  state.

- Mark up requirement of Python 2.7 `Fixes #19`

- Fix dealing with new CDN cache issues. Thanks to **@dstufft** for making PyPI
  support mirrors again.

- Improve test coverage.

## 1.0.1 (2013-04-18)

- Fix packaging: include default config file. (Thanks to **Jannis Leidel**)

# 1.0 (2013-04-09)

- Update pip install documentation to use the a URL for referring to the
  requirements.txt directly.

- Adjust buildout and jenkins job to stop fighting over the distribute version
  to install.

## 1.0rc6 (2013-04-09)

- Hopefully fixed updating the stable tag when releasing.

## 1.0rc5 (2013-04-09)

- Experiment with zest.releaser integration to automatically generate
  requirements.txt during release process.

## 1.0rc4 (2013-04-09)

- Experiment with zest.releaser integration to automatically generate
  requirements.txt during release process.

## 1.0rc3 (2013-04-09)

- Experiment with zest.releaser integration to automatically generate
  requirements.txt during release process.

## 1.0rc2 (2013-04-09)

- Experiment with zest.releaser integration to automatically generate
  requirements.txt during release process.

## 1.0rc1 (2013-04-09)

- Initial release. Massive rewrite of pep381client.
