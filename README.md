[![Code style: black](https://img.shields.io/badge/code%20style-black-000000.svg)](https://github.com/ambv/black)
[![Actions Status](https://github.com/pypa/bandersnatch/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/pypa/bandersnatch/actions?query=branch%3Amain)
[![codecov.io](https://codecov.io/github/pypa/bandersnatch/coverage.svg?branch=main)](https://codecov.io/github/pypa/bandersnatch)
[![Documentation Status](https://readthedocs.org/projects/bandersnatch/badge/?version=latest)](http://bandersnatch.readthedocs.io/en/latest/?badge=latest)
[![Downloads](https://pepy.tech/badge/bandersnatch)](https://pepy.tech/project/bandersnatch)

______________________________________________________________________

This is a PyPI mirror client according to `PEP 381` + `PEP 503` + `PEP 691`
<http://www.python.org/dev/peps/pep-0381/>.

- bandersnatch uses the PEP 691 Simple JSON API for package metadata (default since 7.0)
- bandersnatch >=6.0 implements PEP691 Simple metadata mirroring
- bandersnatch >=8.0
  - removes xmlrpc support
  - mirrors PEP 658 / PEP 714 core metadata files
    (`core-metadata` config option - on by default)
- [Documentation](https://bandersnatch.readthedocs.io/en/latest/)

Bandersnatch is supported (and tested) on Linux, Mac and Windows.

**bandersnatch maintainers** are looking for more **help**! Please refer to our
[MAINTAINER](https://github.com/pypa/bandersnatch/blob/master/MAINTAINERS.md)
documentation to see the roles and responsibilities. We would also
ask you read our **Mission Statement** to ensure it aligns with your thoughts for
this project.

- If interested contact @cooperlees

## Installation

The following instructions will place the bandersnatch executable in a
virtualenv under `bandersnatch/bin/bandersnatch`.

- bandersnatch **requires** `>= Python 3.12.0`
  - It may work, but we only test >= 3.12
    (and may have syntax in use for that min version)

## Docker

This will pull latest build. Please use a specific tag if desired.

- Docker image includes `/bandersnatch/src/runner.py` to periodically
  run a `bandersnatch mirror`
  - Please `/bandersnatch/src/runner.py --help` for usage
- With docker, we recommend bind mounting in a read only `bandersnatch.conf`
  - Defaults to `/conf/bandersnatch.conf`

```shell
docker pull pypa/bandersnatch
docker run pypa/bandersnatch bandersnatch --help
```

### Docker Compose

Bandersnatch setup using docker-compose is available [here](https://github.com/pypa/bandersnatch/tree/main/src/bandersnatch_docker_compose)

### pip

This installs the latest stable, released version.

```shell
python3 -m venv bandersnatch
bandersnatch/bin/pip install bandersnatch
bandersnatch/bin/bandersnatch --help
```

## Quickstart

- Run `bandersnatch mirror` - it will create an empty configuration file
  for you in `/etc/bandersnatch.conf`.
- Review `/etc/bandersnatch.conf` and adapt to your needs.
- Reduce mirror size with a `blocklist` or `allowlist`. You can
  [generate an allowlist of popular projects](https://bandersnatch.readthedocs.io/en/latest/filtering_configuration.html#mirroring-a-subset-of-pypi)
  or [analyze PyPI downloads](https://packaging.python.org/guides/analyzing-pypi-package-downloads/)
  to choose your own list. The allowlist plugins can also
  [recursively resolve and mirror the dependencies](https://bandersnatch.readthedocs.io/en/latest/filtering_configuration.html#recursive-dependency-resolution)
  of the packages you list (off by default). Use platform filters to skip Windows and macOS binaries.
- Run `bandersnatch mirror` again. It will populate your mirror with the
  current status of the selected PyPI packages.
  For the total size of packages on PyPI, see <https://pypi.org/stats/>.
  To measure your mirror, see [Checking local disk usage](#checking-local-disk-usage).
- Run `bandersnatch mirror` regularly to update your mirror with any
  intermediate changes.

### Webserver

Configure your webserver to serve the `web/` sub-directory of the mirror.
For PEP691 support we need to respect the format the client requests.

For an [nginx](https://www.nginx.com/) example, please look at our
[banderx](https://github.com/pypa/bandersnatch/tree/main/src/banderx)
docker container and [nginx.conf](https://github.com/pypa/bandersnatch/blob/main/src/banderx/nginx.conf)
example configuration.

- Note that it is a good idea to have your webserver publish the HTML index
  files correctly with UTF-8 as the charset. The index pages will work without
  it but if humans look at the pages the characters will end up looking funny.

- Make sure that the webserver uses UTF-8 to look up unicode path names. nginx
  gets this right by default - not sure about others.

For more information visit out [official documentation](https://bandersnatch.readthedocs.io/)
for instructions on how to use a NGINX example Docker Image.

If you are looking to an docker-compose example head over [here](https://github.com/pypa/bandersnatch/tree/main/src/bandersnatch_docker_compose)

### Cron jobs

You need to set up one cron job to run the mirror itself.

Here's a sample that you could place in `/etc/cron.d/bandersnatch`:

```cron
    LC_ALL=en_US.utf8
    */2 * * * * root bandersnatch mirror |& logger -t bandersnatch[mirror]
```

This assumes that you have a `logger` utility installed that will convert the
output of the commands to syslog entries.

[SystemD Timers](https://www.freedesktop.org/software/systemd/man/systemd.timer.html)
are also another alternative in today's modern world.

### Maintenance

bandersnatch does not keep much local state in addition to the mirrored data.
In general you can just keep rerunning `bandersnatch mirror` to make it fix
errors.

#### Checking local disk usage

On Linux and macOS with the filesystem backend, run `df -h /srv/pypi`
to check available space without scanning the mirror. Replace
`/srv/pypi` with your configured `directory`. The figures cover the
entire filesystem.

For frequent checks, a dedicated filesystem lets you track the mirror
separately. For example, if you mount a volume at `web/packages`,
run `df -h /srv/pypi/web/packages` to check the package volume.

On a shared filesystem, `du -sh /srv/pypi` walks the directory tree to
measure disk usage. If the mirror directory or `web/packages` is a
symbolic link, run `du -sh` on its target to measure that directory.

Summing file sizes in saved project JSON can count files excluded by
filters or missing locally. `bandersnatch mirror --dry-run` estimates the
size of downloads for that run, which can be zero even on a full disk.

#### Checking mirror completeness

Disk usage, directory counts, and PyPI project totals alone cannot establish
completeness. Filters can exclude projects or files, PyPI changes between
syncs, and saved JSON metadata and generated indexes can cover different
sets of projects.

To preview pending downloads without changing the mirror, run
`bandersnatch mirror --force-check --dry-run` (available since 8.3.0).
The preview checks the full upstream project list with your configured
filters, which can be expensive.

Run `bandersnatch mirror --force-check` for a full sync, which can take hours.
It drops the `todo` list of an unfinished sync. To resume a full sync that was
interrupted, run `bandersnatch mirror` without `--force-check`.
To repair a known project such as Poetry, run `bandersnatch sync poetry`. The
exit status is 1 if a requested package fails to sync or does not exist.

`bandersnatch verify` checks release files referenced by locally saved JSON
metadata. Success does not mean every upstream project is present.
`bandersnatch verify --json-update` refreshes metadata only for projects
already in `web/json`, so it cannot discover missing projects.

**Defer `bandersnatch verify --delete` while investigating completeness.**
It removes unreferenced files, and incomplete metadata can leave legitimate
release files unreferenced. Since 8.5.0, `verify --delete` also removes release
files of projects excluded by configured project or metadata filters, including
packages fetched directly with `bandersnatch sync` (which does not run project
filters). Earlier versions kept those files.

Pause scheduled `mirror` and `sync` jobs and let running jobs finish before
you preview deletions with `bandersnatch verify --delete --dry-run`. Keep other
writers paused until `bandersnatch verify --delete` finishes. Verification reads
saved metadata before listing release files, so a file added between those
steps can look unreferenced.

The deletion run scans the mirror again. If the mirror changes after the
preview, the list of files to remove can change too. If the saved metadata of
a package cannot be read, nothing is deleted and the exit status is 1.

#### Other Commands

- `bandersnatch delete --help` - Allows you to specify package(s) to be removed from your mirror (*dangerous*)
- `bandersnatch verify --help` - Shows options for checking release files against local metadata

`verify --delete` builds a temporary SQLite index of release-file paths before
removing unreferenced files. For large mirrors, choose a temporary directory
with enough disk space using `TMPDIR` (or `TEMP` on Windows).

### Operational notes

#### Case-sensitive filesystem needed

You need to run bandersnatch on a case-sensitive filesystem.

OS X natively does this OK even though the filesystem is not strictly
case-sensitive and bandersnatch will work fine when running on OS X. However,
tarring a bandersnatch data directory and moving it to, e.g. Linux with a
case-sensitive filesystem will lead to inconsistencies. You can fix those by
deleting the status files and have bandersnatch run a full check on your data.

#### Windows requires elevated prompt

Bandersnatch makes use of symbolic links. On Windows, this permission is turned off by default for non-admin users. In order to run bandersnatch on Windows either call it from an elevated command prompt (i.e. right-click, run-as Administrator) or give yourself symlink permissions in the group policy editor.

#### Many sub-directories needed

The PyPI has a quite extensive list of packages that we need to maintain in a
flat directory. Filesystems with small limits on the number of sub-directories
per directory can run into a problem like this:

```console
    2013-07-09 16:11:33,331 ERROR: Error syncing package: zweb@802449
    OSError: [Errno 31] Too many links: '../pypi/web/simple/zweb'
```

Specifically we recommend to avoid using ext3. Ext4 and newer does not have the
limitation of 32k sub-directories.

#### Using simple API for metadata

Bandersnatch uses the PEP 691 Simple API for package listings. PyPI caches this
endpoint, so mirrors can lag by up to about one hour (as of 202511).

The advantages are:

- CDN cached
  - So more performant
- Could now potentially use mirrors to mirror

The disadvantage:

- Limited by CDN caching / TTLs
  - As of 202511 this is 1 hour
  - This means it will take around an hour for mirrors to
    be in sync with PyPI.

#### Client Compatibility

A bandersnatch static mirror is compatible only to the "static", cacheable
parts of PyPI that are needed to support package installation. It does not
support more dynamic APIs of PyPI that maybe be used by various clients for
other purposes.

Due to all main metadata functions now being cachable, mirrors do have enough metadata
with the "JSON API" and "Simple API" being fully mirrored.

### Bandersnatch Mission

The bandersnatch project strives to:

- Mirror all static objects of the Python Package Index (<https://pypi.org/>)
- bandersnatch's main goal is to support the main global index to local syncing **only**
- This will allow organizations to have lower latency access to PyPI and
  save bandwidth on their WAN connections and more importantly the PyPI CDN
- Custom features and requests may be accepted if they can be of a *plugin* form
  - e.g. refer to the `blocklist` and `allowlist` plugins

### Contact

If you have questions or comments, please submit a bug report to
<https://github.com/pypa/bandersnatch/issues/new>

- Discord: #bandersnatch now sit in the *PyPA Discord* server. To join visit <https://discord.com/invite/pypa>

### Code of Conduct

Everyone interacting in the bandersnatch project's codebases, issue trackers,
chat rooms, and mailing lists is expected to follow the
[PSF Code of Conduct](https://github.com/pypa/.github/blob/main/CODE_OF_CONDUCT.md).

### Kudos

This client is based on the original pep381client by *Martin v. Loewis*.

*Richard Jones* was very patient answering questions at PyCon 2013 and made the
protocol more reliable by implementing some PyPI enhancements.

*Christian Theune* for creating and maintaining `bandersnatch` for many years!
