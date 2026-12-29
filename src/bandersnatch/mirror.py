import asyncio
import configparser
import datetime
import errno
import hashlib
import logging
import sys
import time
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from dataclasses import dataclass
from json import JSONDecodeError, dump, load
from pathlib import Path, WindowsPath
from threading import RLock
from typing import Any
from urllib.parse import urlparse

from filelock import Timeout
from humanfriendly import format_size
from packaging.utils import canonicalize_name

from . import resolver, utils
from .configuration import validate_config_values
from .errors import PackageNotFound
from .filter import LoadedFilters
from .master import Master
from .package import Package
from .simple import SimpleAPI, SimpleFormat, SimpleFormats
from .storage import PATH_TYPES, Storage, storage_backend_plugins

LOG_PLUGINS = True
logger = logging.getLogger(__name__)

# Windows reports over-long file names as ERROR_FILENAME_EXCED_RANGE.
_FILENAME_TOO_LONG_WINERROR = 206


def _is_file_name_too_long(error: Exception) -> bool:
    """Check whether an error means a file name the OS cannot represent."""
    if not isinstance(error, OSError):
        return False
    if error.errno == errno.ENAMETOOLONG:
        return True
    return getattr(error, "winerror", None) == _FILENAME_TOO_LONG_WINERROR


@dataclass
class MirrorPreview:
    force_check: bool = False
    projects: int = 0
    files: int = 0
    known_bytes: int = 0
    unknown_sizes: int = 0

    def record(self, project: str, files: dict[str, int | None]) -> None:
        if not files:
            return
        self.projects += 1
        self.files += len(files)
        size = sum(value for value in files.values() if value is not None)
        self.known_bytes += size
        self.unknown_sizes += sum(value is None for value in files.values())
        count = len(files)
        logger.info(
            "[DRY RUN] %s: %d file%s (%s known)",
            project,
            count,
            "" if count == 1 else "s",
            format_size(size, binary=True),
        )
        # One record per path so a redirected log is a greppable manifest.
        for path in sorted(files):
            logger.info("[DRY RUN]   %s", path)

    def report(self, incomplete: bool) -> None:
        logger.info(
            "[DRY RUN] %s: projects=%d, files=%d, known bytes=%d (%s), "
            "files with unknown size=%d",
            "Incomplete download estimate" if incomplete else "Download estimate",
            self.projects,
            self.files,
            self.known_bytes,
            format_size(self.known_bytes, binary=True),
            self.unknown_sizes,
        )


class Mirror:
    synced_serial: int | None = 0  # The last serial we have consistently synced to.
    target_serial: int | None = None  # What is the serial we are trying to reach?
    packages_to_sync: dict[str, int | str] = {}

    # We are required to leave a 'last changed' timestamp. I'd rather err
    # on the side of giving a timestamp that is too old so we keep track
    # of it when starting to sync.
    now = None

    def __init__(self, master: Master, workers: int = 3):
        self.master = master
        self.filters = LoadedFilters(load_all=True)
        self.workers = workers
        if self.workers > 10:
            raise ValueError("Downloading with more than 10 workers is not allowed")
        if self.workers < 1:
            raise ValueError("Downloading with fewer than 1 worker is not allowed")

        # Lets record and report back the changes we do each run
        # Format: dict['pkg_name'] = [set(removed), Set[added]
        # Class Instance variable so each package can add their changes
        self.altered_packages: dict[str, set[str]] = {}

    async def synchronize(
        self,
        specific_packages: list[str] | None = None,
        sync_simple_index: bool = True,
    ) -> dict[str, set[str]]:
        logger.info(f"Syncing with {self.master.url}.")
        self.now = datetime.datetime.now(datetime.UTC)
        # Lets ensure we get a new dict each run
        # - others importing may not reset this like our main.py
        self.altered_packages = {}

        if specific_packages is None:
            # Changelog-based synchronization
            await self.determine_packages_to_sync()
        else:
            # Synchronize specific packages. This method doesn't update the status file
            # Pass serial number 0 to bypass the stale serial check in Package class
            SERIAL_DONT_CARE = 0
            self.packages_to_sync = {
                utils.bandersnatch_safe_name(name): SERIAL_DONT_CARE
                for name in specific_packages
            }

        if not self.filters.filter_metadata_plugins():
            logger.info("No metadata filters are enabled. Skipping metadata filtering")
        if not self.filters.filter_release_plugins():
            logger.info("No release filters are enabled. Skipping release filtering")
        if not self.filters.filter_release_file_plugins():
            logger.info(
                "No release file filters are enabled. Skipping release file filtering"
            )

        await self.sync_packages()
        self.finalize_sync(sync_index_page=sync_simple_index)
        return self.altered_packages

    def _filter_packages(self) -> None:
        """
        Run the package filtering plugins and remove any packages from the
        packages_to_sync that match any filters.
        - Logging of action will be done within the check_match methods
        """
        global LOG_PLUGINS

        filter_plugins = self.filters.filter_project_plugins()
        if not filter_plugins:
            if LOG_PLUGINS:
                logger.info("No project filters are enabled. Skipping filtering")
                LOG_PLUGINS = False
            return

        # Make a copy of self.packages_to_sync keys
        # as we may delete packages during iteration
        packages = list(self.packages_to_sync.keys())
        for package_name in packages:
            if not all(
                plugin.filter({"info": {"name": package_name}})
                for plugin in filter_plugins
                if plugin
            ):
                if package_name not in self.packages_to_sync:
                    logger.debug(f"{package_name} not found in packages to sync")
                else:
                    del self.packages_to_sync[package_name]

    async def determine_packages_to_sync(self) -> None:
        """
        Update the self.packages_to_sync to contain packages that need to be
        synced.
        """
        raise NotImplementedError()

    async def package_syncer(self, idx: int) -> None:
        logger.debug(f"Package syncer {idx} started for duty")
        while True:
            try:
                package = self.package_queue.get_nowait()
                await package.update_metadata(self.master, attempts=3)
                await self.process_package(package)
            except asyncio.QueueEmpty:
                logger.debug(f"Package syncer {idx} emptied queue")
                break
            except PackageNotFound:
                # This handler is outside the sibling `except Exception` below.
                # A todo rewrite failure must use on_error so one package does
                # not escape asyncio.gather and abort the rest of the mirror.
                try:
                    await self.on_package_not_found(package)
                except Exception as e:
                    self.on_error(e, package=package)
                continue
            except Exception as e:
                self.on_error(e, package=package)

    async def on_package_not_found(self, package: Package) -> None:
        return None

    async def process_package(self, package: Package) -> None:
        raise NotImplementedError()

    async def sync_packages(self) -> None:
        try:
            self.package_queue: asyncio.Queue = asyncio.Queue()
            # Sorting the packages alphabetically makes it more predictable:
            # easier to debug and easier to follow in the logs.
            for name in sorted(self.packages_to_sync):
                serial = int(self.packages_to_sync[name])
                await self.package_queue.put(Package(name, serial=serial))

            sync_coros: list[Awaitable] = [
                self.package_syncer(idx) for idx in range(self.workers)
            ]
            try:
                await asyncio.gather(*sync_coros)
            except KeyboardInterrupt as e:
                self.on_error(e)
        except (ValueError, TypeError) as e:
            # This is for when self.packages_to_sync isn't of type Dict[str, int]
            # Which occurs during testing or if BandersnatchMirror's todolist is
            # corrupted in determine_packages_to_sync()
            # TODO Remove this check by following packages_to_sync's typing
            self.on_error(e)

    def finalize_sync(self, sync_index_page: bool = True) -> None:
        raise NotImplementedError()

    def on_error(self, exception: BaseException, **kwargs: dict) -> None:
        raise NotImplementedError()


def _index_version_sort_key(path: Path) -> str:
    """Order versioned simple pages by the timestamp in their name.

    The name is ``index_<serial>_<timestamp><ext>``. Sorting the whole name
    compares the serial as text, which puts ``index_10`` before ``index_9`` and
    keeps the wrong page when the serial gains a digit.
    """
    parts = path.name.split("_", 2)
    return parts[2] if len(parts) == 3 else path.name


class BandersnatchMirror(Mirror):
    need_index_sync = True
    errors = False

    need_wrapup = False

    def __init__(
        self,
        homedir: Path,
        master: Master,
        storage_backend: str | None = None,
        stop_on_error: bool = False,
        workers: int = 3,
        hash_index: bool = False,
        json_save: bool = False,
        digest_name: str | None = None,
        root_uri: str | None = None,
        keep_index_versions: int = 0,
        diff_append_epoch: bool = False,
        diff_full_path: Path | str | None = None,
        flock_timeout: int = 1,
        diff_file_list: list[Path] | None = None,
        *,
        cleanup: bool = False,
        cleanup_todo: bool = False,
        delete_missing_packages: bool = False,
        release_files_save: bool = True,
        core_metadata_save: bool = True,
        compare_method: str | None = None,
        download_mirror: str | None = None,
        download_mirror_no_fallback: bool | None = False,
        simple_format: SimpleFormat | str = "ALL",
        preview: MirrorPreview | None = None,
    ) -> None:
        super().__init__(master=master, workers=workers)
        self.cleanup = cleanup
        # Drop PackageNotFound names from the todo list. Default off.
        # Does not delete mirrored release files, blobs, or simple pages.
        self.cleanup_todo = cleanup_todo
        # Delete blobs and simple pages for PackageNotFound using local JSON.
        # Default off. Does not change the todo list by itself.
        self.delete_missing_packages = delete_missing_packages

        if storage_backend:
            self.storage_backend = next(iter(storage_backend_plugins(storage_backend)))
        else:
            self.storage_backend = next(iter(storage_backend_plugins()))
        self.stop_on_error = stop_on_error
        self.loop = asyncio.get_event_loop()
        if isinstance(homedir, WindowsPath):
            self.homedir = self.storage_backend.PATH_BACKEND(homedir.as_posix())
        else:
            self.homedir = self.storage_backend.PATH_BACKEND(str(homedir))
        self.lockfile_path = self.homedir / ".lock"
        self.master = master

        # Stop soon after meeting an error. Continue without updating the
        # mirror's serial if false.
        self.stop_on_error = stop_on_error
        # Whether or not to mirror PyPI JSON metadata to disk
        self.json_save = json_save
        # Whether or not to mirror PyPI release files to disk
        self.release_files_save = release_files_save
        # Whether or not to mirror PEP 658/714 core metadata files to disk
        self.core_metadata_save = core_metadata_save
        self.hash_index = hash_index
        # Allow configuring a root_uri to make generated index pages absolute.
        # This is generally not necessary, but was added for the official internal
        # PyPI mirror, which requires serving packages from
        # https://files.pythonhosted.org
        self.root_uri = root_uri or ""
        self.diff_append_epoch = diff_append_epoch
        self.diff_full_path = diff_full_path
        self.keep_index_versions = keep_index_versions
        self.digest_name = digest_name if digest_name else "sha256"
        self.compare_method = compare_method if compare_method else "hash"
        self.download_mirror = download_mirror
        self.download_mirror_no_fallback = download_mirror_no_fallback
        self.workers = workers
        self.diff_file_list = diff_file_list or []
        if self.workers > 10:
            raise ValueError("Downloading with more than 10 workers is not allowed.")
        # Use self. variables to pass as some defaults are defined ...
        self.simple_api = SimpleAPI(
            self.storage_backend,
            simple_format,
            self.diff_file_list,
            self.digest_name,
            hash_index,
            self.root_uri,
            core_metadata=core_metadata_save,
        )
        self.preview = preview
        self._resume_todo = preview is None or not preview.force_check
        if preview is None:
            self._bootstrap(flock_timeout)
        else:
            self._load()
            if self._resume_todo:
                self._validate_todo()
        self._finish_lock = RLock()

    @property
    def webdir(self) -> Path:
        return self.homedir / "web"

    @property
    def todolist(self) -> Path:
        return self.homedir / "todo"

    @property
    def wanted_file(self) -> Path:
        """What `_wanted_packages` was at the last successful sync."""
        return self.homedir / "allowlist-synced.json"

    def _wanted_packages(self) -> dict[str, list[str]]:
        """The requirements the filter plugins want mirrored, by package.
        Leaves out packages a project filter removes, such as blocklisted
        ones, so they are new again once that filter lets them through."""
        project_plugins = self.filters.filter_project_plugins()
        wanted: dict[str, set[str]] = {}
        for plugin in (
            *project_plugins,
            *self.filters.filter_release_plugins(),
        ):
            for req in plugin.wanted_requirements:
                wanted.setdefault(canonicalize_name(req.name), set()).add(str(req))
        return {
            name: sorted(reqs)
            for name, reqs in sorted(wanted.items())
            if all(p.filter({"info": {"name": name}}) for p in project_plugins)
        }

    async def _queue_wanted_packages(self) -> None:
        """Also sync the wanted packages that are new, or wanted in other
        versions, since the last successful sync. They may not have changed
        upstream since then, so the changelog doesn't list them."""
        wanted = self._wanted_packages()
        if not wanted:
            return
        synced: Any = {}
        if self.storage_backend.exists(self.wanted_file):
            try:
                with self.storage_backend.open_file(self.wanted_file, text=True) as fh:
                    synced = load(fh)
            except (OSError, ValueError) as e:
                logger.warning(f"Ignoring unreadable {self.wanted_file}: {e}")
        if not isinstance(synced, dict):
            synced = {}
        queued = {canonicalize_name(name) for name in self.packages_to_sync}
        new = [
            name
            for name, reqs in wanted.items()
            if name not in queued and synced.get(name) != reqs
        ]
        if not new:
            return
        logger.info(
            f"Also syncing {len(new)} packages that are new or changed on the "
            f"resolved allowlist: {', '.join(new)}"
        )
        # With its current serial, a package whose cached metadata is older
        # than that is retried, not saved as synced without its new releases.
        serials = {
            canonicalize_name(name): serial
            for name, serial in (await self.master.all_packages()).items()
        }
        self.packages_to_sync.update({name: serials.get(name, 0) for name in new})
        self.need_index_sync = True

    def _save_wanted_packages(self) -> None:
        wanted = self._wanted_packages()
        if wanted:
            with self.storage_backend.update_safe(
                self.wanted_file, mode="w", encoding="utf-8"
            ) as f:
                dump(wanted, f, indent=1)
        elif self.wanted_file.exists():
            # Resolution is off: updates of its packages are no longer synced
            self.wanted_file.unlink()

    def find_target_serial(self) -> int:
        return max(
            [self.synced_serial] + [int(v) for v in self.packages_to_sync.values()]
        )

    async def determine_packages_to_sync(self) -> None:
        """
        Update the self.packages_to_sync to contain packages that need to be
        synced.
        """
        # In case we don't find any changes we will stay on the currently
        # synced serial.
        self.target_serial = self.synced_serial
        self.packages_to_sync = {}
        logger.info(f"Current mirror serial: {self.synced_serial}")
        self.need_wrapup = True
        full_sync = False

        if self._resume_todo and self.storage_backend.exists(self.todolist):
            # We started a sync previously and left a todo list as well as the
            # targeted serial. We'll try to keep going through the todo list
            # and then mark the targeted serial as done
            logger.info("Resuming interrupted sync from local todo list.")
            with self.storage_backend.open_file(self.todolist, text=True) as fh:
                saved_todo = iter(fh)
                self.target_serial = int(next(saved_todo).strip())
                for line in saved_todo:
                    package, serial = line.strip().split()
                    self.packages_to_sync[package] = int(serial)
        elif not self.synced_serial:
            logger.info("Syncing all packages.")
            full_sync = True
            # First get the current serial, then start to sync. This makes us
            # more defensive in case something changes on the server between
            # those two calls.
            all_packages = await self.master.all_packages()
            self.packages_to_sync.update(all_packages)
            self.target_serial = self.find_target_serial()
        else:
            logger.info("Syncing based on changelog.")
            changed_packages = await self.master.changed_packages(self.synced_serial)
            self.packages_to_sync.update(changed_packages)
            self.target_serial = self.find_target_serial()
            # We can avoid writing the main index page if we don't have
            # anything todo at all during a changelog-based sync.
            self.need_index_sync = bool(self.packages_to_sync)

        if not full_sync:
            await self._queue_wanted_packages()
        self._filter_packages()
        logger.info(f"Trying to reach serial: {self.target_serial}")
        pkg_count = len(self.packages_to_sync)
        logger.info(f"{pkg_count} packages to sync.")

    async def process_package(self, package: Package) -> None:
        loop = asyncio.get_running_loop()
        # Don't save anything if our metadata filters all fail.
        if not package.filter_metadata(self.filters.filter_metadata_plugins()):
            return None

        # save the metadata before filtering releases
        # (dalley): why? the original author does not remember, and it doesn't seem
        # to make a lot of sense.
        # https://github.com/pypa/bandersnatch/commit/2a8cf8441b97f28eb817042a65a042d680fa527e#r39676370
        if self.json_save and self.preview is None:
            json_saved = await loop.run_in_executor(
                self.storage_backend.executor,
                self.save_json_metadata,
                package.metadata,
                package.name,
            )
            assert json_saved

        package.filter_all_releases_files(self.filters.filter_release_file_plugins())
        package.filter_all_releases(self.filters.filter_release_plugins())

        # digests are validated at runtime based on the index metadata
        self.simple_api.validate_digest_availability(package)

        if self.release_files_save:
            await self.sync_release_files(package)
        if self.preview is not None:
            return

        await loop.run_in_executor(
            self.storage_backend.executor, self.sync_simple_pages, package
        )
        # Preserve upstream package name if normalization changes it
        await loop.run_in_executor(
            self.storage_backend.executor,
            self.record_finished_package,
            package.raw_name,
        )

        # Cleanup old legacy non PEP 503 Directories created for the Simple API
        await self.cleanup_non_pep_503_paths(package)

    def finalize_sync(self, sync_index_page: bool = True) -> None:
        if self.preview is not None:
            self.preview.report(self.errors)
            return
        if sync_index_page:
            self.simple_api.sync_index_page(
                self.need_index_sync, self.webdir, self.synced_serial
            )
        if self.need_wrapup:
            self.wrapup_successful_sync()
        return None

    def on_error(self, exception: BaseException, **kwargs: dict) -> None:
        self.errors = True
        package: Any = kwargs.get("package", None)
        if isinstance(exception, KeyboardInterrupt):
            # Setting self.errors to True to ensure we don't save Serial
            # and thus save to disk that we've had a successful sync
            logger.info(
                "Cancelling, all downloads are forcibly stopped, data may be "
                + "corrupted. Serial will not be saved to disk. "
                + "Next sync will start from previous serial"
            )
        elif (
            package is None
            and isinstance(exception, (TypeError, ValueError))
            and self.preview is None
        ):
            # This occurs for testing or when todolist is corrupt
            pass
        else:
            if package:
                logger.exception(
                    f"Error syncing package: {package.name}@{package.serial}"
                )
            if self.stop_on_error:
                logger.error("Exiting early after error.")
                sys.exit(1)

    def _validate_todo(self) -> None:
        """Does a couple of cleanup tasks to ensure consistent data for later
        processing."""
        if self.storage_backend.exists(self.todolist):
            try:
                with self.storage_backend.open_file(self.todolist, text=True) as fh:
                    saved_todo = iter(fh)
                    int(next(saved_todo).strip())
                    for line in saved_todo:
                        _, serial = line.strip().split(maxsplit=1)
                        int(serial)
            except (StopIteration, ValueError, TypeError):
                # The todo list was inconsistent. This may happen if we get
                # killed e.g. by the timeout wrapper. Just remove it - we'll
                # just have to do whatever happened since the last successful
                # sync.
                if self.preview is not None:
                    logger.warning("[DRY RUN] Ignoring inconsistent todo list.")
                    self._resume_todo = False
                    return
                logger.error("Removing inconsistent todo list.")
                self.storage_backend.delete_file(self.todolist)

    async def on_package_not_found(self, package: Package) -> None:
        """Handle a package that no longer exists on PyPI.

        Only ``PackageNotFound`` reaches this hook. A stale serial stays on
        the list and its files stay on disk. ``bandersnatch sync`` does not
        resume the mirror todo, so this hook only records an error in that mode.

        ``cleanup_todo`` removes the name from the todo list.
        ``delete_missing_packages`` deletes release blobs and simple API
        pages named by local JSON metadata. Both default to off.
        """
        if not self.need_wrapup:
            # The user asked for this package by name
            self.errors = True
            return
        if self.preview is not None:
            return
        if self.delete_missing_packages:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(
                self.storage_backend.executor,
                self._delete_missing_package_files,
                package,
            )
        if not self.cleanup_todo:
            return
        if package.raw_name not in self.packages_to_sync:
            return
        logger.info(
            f"Removing {package.raw_name} from the todo list because it "
            + "no longer exists on PyPI"
        )
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(
            self.storage_backend.executor,
            self.record_finished_package,
            package.raw_name,
        )

    def _local_metadata_path(self, package: Package) -> Path | None:
        seen: set[str] = set()
        for name in (package.name, package.raw_name):
            if name in seen:
                continue
            seen.add(name)
            path = self.json_file(name)
            if self.storage_backend.exists(path) and self.storage_backend.is_file(path):
                return path
        return None

    def _release_blob_path(self, url: str) -> Path | None:
        """Return a path strictly under the mirror's packages directory.

        The mirror root, ``packages`` itself, and any path ending in ``/`` are
        rejected. The caller also skips a path that exists as a directory:
        ``Storage.delete`` removes directories recursively.
        """
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"} or not parsed.path.startswith("/"):
            return None
        if parsed.path.endswith("/"):
            return None
        relative = Path(parsed.path.lstrip("/"))
        if relative.is_absolute() or ".." in relative.parts:
            return None
        webdir = Path(self.webdir).resolve()
        packages = (webdir / "packages").resolve()
        candidate = (webdir / relative).resolve()
        if packages not in candidate.parents:
            return None
        return candidate

    def _simple_dirs_for_missing_package(self, package: Package) -> list[Path]:
        dirs = [self.simple_directory(package)]
        if package.raw_name == package.name:
            return dirs
        if self.hash_index:
            raw_dir = self.webdir / "simple" / package.raw_name[0] / package.raw_name
        else:
            raw_dir = self.webdir / "simple" / package.raw_name
        if raw_dir.resolve() != dirs[0].resolve():
            dirs.append(raw_dir)
        return dirs

    def _delete_missing_package_files(self, package: Package) -> None:
        """Delete blobs and simple pages named by local JSON. Leave the JSON."""
        metadata_path = self._local_metadata_path(package)
        if metadata_path is None:
            logger.info(
                f"Not deleting files for {package.raw_name}: no local JSON metadata"
            )
            return
        try:
            with self.storage_backend.open_file(metadata_path, text=True) as fh:
                metadata = load(fh)
        except (JSONDecodeError, OSError, UnicodeError):
            logger.info(
                f"Not deleting files for {package.raw_name}: local JSON metadata "
                + f"at {metadata_path} cannot be read"
            )
            return
        releases = metadata.get("releases") if isinstance(metadata, dict) else None
        if not isinstance(releases, dict):
            logger.info(
                f"Not deleting files for {package.raw_name}: local JSON metadata "
                + "has no releases object"
            )
            return
        logger.info(
            f"Deleting mirrored files for {package.raw_name} because it "
            + "no longer exists on PyPI"
        )
        for blobs in releases.values():
            if not isinstance(blobs, list):
                continue
            for blob in blobs:
                if not isinstance(blob, dict):
                    continue
                url = blob.get("url")
                if not isinstance(url, str):
                    continue
                blob_path = self._release_blob_path(url)
                if blob_path is None or self.storage_backend.is_dir(blob_path):
                    logger.info(
                        "Skipping release URL that is not a file under packages: " + url
                    )
                    continue
                if self.storage_backend.is_file(blob_path):
                    self.storage_backend.delete_file(blob_path)
                sidecar = blob_path.with_name(f"{blob_path.name}.metadata")
                if self.storage_backend.is_file(sidecar):
                    self.storage_backend.delete_file(sidecar)
        for simple_dir in self._simple_dirs_for_missing_package(package):
            self.storage_backend.delete(simple_dir)

    def record_finished_package(self, name: str) -> None:
        with self._finish_lock:
            del self.packages_to_sync[name]
            with self.storage_backend.update_safe(
                self.todolist, mode="w+", encoding="utf-8"
            ) as f:
                # First line is the target serial we're working on.
                f.write(f"{self.target_serial}\n")
                # Consecutive lines are the packages we still have to sync
                todo = [
                    f"{name_} {serial}"
                    for name_, serial in self.packages_to_sync.items()
                ]
                f.write("\n".join(todo))

    async def cleanup_non_pep_503_paths(self, package: Package) -> None:
        """
        Before 4.0 we use to store backwards compatible named dirs for older pip
        This function checks for them and cleans them up
        """

        def raw_simple_directory() -> Path:
            if self.hash_index:
                return self.webdir / "simple" / package.raw_name[0] / package.raw_name
            return self.webdir / "simple" / package.raw_name

        def normalized_legacy_simple_directory() -> Path:
            normalized_name_legacy = utils.bandersnatch_safe_name(package.raw_name)
            if self.hash_index:
                return (
                    self.webdir
                    / "simple"
                    / normalized_name_legacy[0]
                    / normalized_name_legacy
                )
            return self.webdir / "simple" / normalized_name_legacy

        if not self.cleanup:
            return

        logger.debug(f"Running Non PEP503 path cleanup for {package.raw_name}")
        for deprecated_dir in (
            raw_simple_directory(),
            normalized_legacy_simple_directory(),
        ):
            # Had to compare path strs as Windows did not match path objects ...
            if str(deprecated_dir) != str(self.simple_directory(package)):
                if not deprecated_dir.exists():
                    logger.debug(f"{deprecated_dir} does not exist. Not cleaning up")
                    continue

                # On case insensitive filesystems (e.g. macOS APFS / Windows
                # NTFS) a mixed case deprecated dir is the same directory as
                # the live PEP 503 dir - cleaning it up would delete the
                # simple index we just wrote
                try:
                    if deprecated_dir.samefile(self.simple_directory(package)):
                        logger.debug(
                            f"{deprecated_dir} is the PEP 503 simple dir on a "
                            + "case insensitive filesystem. Not cleaning up"
                        )
                        continue
                except (NotImplementedError, OSError, ValueError):
                    # Storage backends without samefile support (e.g. S3) are
                    # case sensitive so the str compare above is sufficient
                    pass

                logger.info(
                    f"Attempting to cleanup non PEP 503 simple dir: {deprecated_dir}"
                )
                try:
                    for file in deprecated_dir.iterdir():
                        file.unlink(missing_ok=True)
                    deprecated_dir.rmdir()
                except Exception:
                    logger.exception(
                        f"Unable to cleanup non PEP 503 dir {deprecated_dir}"
                    )

    def wrapup_successful_sync(self) -> None:
        if self.errors:
            return
        self.synced_serial = int(self.target_serial) if self.target_serial else 0
        if self.todolist.exists():
            self.todolist.unlink()
        logger.info(f"New mirror serial: {self.synced_serial}")
        last_modified = self.homedir / "web" / "last-modified"
        if not self.now:
            logger.error(
                "strftime did not return a valid time - Not updating last modified"
            )
            return

        with self.storage_backend.update_safe(
            last_modified, mode="w", encoding="utf-8"
        ) as f:
            f.write(self.now.strftime("%Y%m%dT%H:%M:%S\n"))
        self._save()
        self._save_wanted_packages()

    def _bootstrap(self, flock_timeout: float = 1.0) -> None:
        paths = [
            self.storage_backend.PATH_BACKEND(""),
            self.storage_backend.PATH_BACKEND("web/simple"),
            self.storage_backend.PATH_BACKEND("web/packages"),
            self.storage_backend.PATH_BACKEND("web/local-stats/days"),
        ]
        if self.json_save:
            logger.debug("Adding json directories to bootstrap")
            paths.extend([
                self.storage_backend.PATH_BACKEND("web/json"),
                self.storage_backend.PATH_BACKEND("web/pypi"),
            ])
        for path in paths:
            path = self.homedir / path
            if not path.exists():
                logger.info(f"Setting up mirror directory: {path}")
                path.mkdir(parents=True)

        flock = self.storage_backend.get_lock(str(self.lockfile_path))
        try:
            logger.debug(f"Acquiring FLock with timeout: {flock_timeout!s}")
            with flock.acquire(timeout=flock_timeout):
                self._validate_todo()
                self._load()
        except Timeout:
            logger.error("Flock timed out!")
            raise RuntimeError(
                f"Could not acquire lock on {self.lockfile_path}. "
                + "Another instance could be running?"
            )

    @property
    def statusfile(self) -> Path:
        return self.storage_backend.PATH_BACKEND(str(self.homedir)) / "status"

    @property
    def generationfile(self) -> Path:
        return self.storage_backend.PATH_BACKEND(str(self.homedir)) / "generation"

    def _reset_mirror_status(self) -> None:
        if self.preview is not None:
            self._resume_todo = False
            return
        for path in [self.statusfile, self.todolist]:
            if path.exists():
                path.unlink()

    def _load(self) -> None:
        # Simple generation mechanism to support transparent software
        # updates.
        CURRENT_GENERATION = 5  # noqa
        try:
            generation = int(self.generationfile.read_text(encoding="ascii").strip())
        except ValueError:
            logger.info("Generation file inconsistent. Reinitialising status files.")
            self._reset_mirror_status()
            generation = CURRENT_GENERATION
        except OSError:
            logger.info("Generation file missing. Reinitialising status files.")
            # This is basically the 'install' generation: anything previous to
            # release 1.0.2.
            self._reset_mirror_status()
            generation = CURRENT_GENERATION
        if generation in [2, 3, 4]:
            # In generation 2 -> 3 we changed the way we generate simple
            # page package directory names. Simply run a full update.
            # Generation 3->4 is intended to counter a data bug on PyPI.
            # https://bitbucket.org/pypa/bandersnatch/issue/56/setuptools-went-missing
            # Generation 4->5 is intended to ensure that we have PEP 503
            # compatible /simple/ URLs generated for everything.
            self._reset_mirror_status()
            generation = 5
        if generation != CURRENT_GENERATION:
            raise RuntimeError(f"Unknown generation {generation} found")
        if self.preview is None:
            with self.storage_backend.update_safe(
                self.generationfile, mode="w", encoding="ascii"
            ) as f:
                f.write(str(CURRENT_GENERATION))
        elif not self._resume_todo:
            return
        # Now, actually proceed towards using the status files.
        if not self.statusfile.exists():
            logger.info(f"Status file {self.statusfile} missing. Starting over.")
            return
        self.synced_serial: int = int(
            self.statusfile.read_text(encoding="ascii").strip()
        )

    def _save(self) -> None:
        with self.storage_backend.update_safe(
            self.statusfile, mode="w+", encoding="ascii"
        ) as f:
            f.write(str(self.synced_serial))

    """
    BandersnatchMirror now includes all the original aspects of Mirror
    The next functions and properties are moved from Package
    """

    def json_file(self, package_name: str) -> Path:
        return self.webdir / "json" / package_name

    def json_pypi_symlink(self, package_name: str) -> Path:
        return self.webdir / "pypi" / package_name / "json"

    def simple_directory(self, package: Package) -> Path:
        if self.hash_index:
            return self.webdir / "simple" / package.name[0] / package.name
        return self.webdir / "simple" / package.name

    def save_json_metadata(self, package_info: dict, name: str) -> bool:
        """
        Take the JSON metadata we just fetched and save to disk
        """
        try:
            with self.storage_backend.rewrite(self.json_file(name)) as jf:
                dump(package_info, jf, indent=4, sort_keys=True)
            self.diff_file_list.append(self.json_file(name))
        except Exception as e:
            logger.error(
                f"Unable to write json to {self.json_file(name)}: {str(e)} ({type(e)})"
            )
            return False

        symlink_dir = self.json_pypi_symlink(name).parent
        symlink_dir.mkdir(exist_ok=True)
        # Lets always ensure symlink is pointing to correct self.json_file
        # In 4.0 we move to normalized name only so want to overwrite older symlinks
        if self.json_pypi_symlink(name).exists():
            self.json_pypi_symlink(name).unlink()
        self.storage_backend.copy_file(
            self.json_file(name), self.json_pypi_symlink(name)
        )

        return True

    def populate_download_urls(
        self, release_file: dict[str, str]
    ) -> tuple[str, list[str]]:
        """
        Populate download URLs for a certain file, possible combinations are:

        - download_mirror is not set:
          return "url" attribute from release_file
        - download_mirror is set, no_fallback is false:
          prepend "download_mirror + path" before "url"
        - download_mirror is set, no_fallback is true:
          return only "download_mirror + path"

        Theoritically we are able to support multiple download mirrors by prepending
        more urls in the list.

        """
        release_url = release_file["url"]
        release_path = urlparse(release_url).path

        if self.download_mirror and not self.download_mirror_no_fallback:
            download_urls = [
                self.download_mirror.rstrip("/") + release_path,
                release_url,
            ]
        elif self.download_mirror and self.download_mirror_no_fallback:
            download_urls = [
                self.download_mirror.rstrip("/") + release_path,
            ]
        else:
            download_urls = [release_url]

        return (release_path, download_urls)

    async def sync_release_files(self, package: Package) -> None:
        """Purge + download files returning files removed + added"""
        downloaded_files: dict[str, int | None] = {}
        deferred_exception = None
        for release_file in package.release_files:
            release_path, download_urls = self.populate_download_urls(release_file)
            upload_time = datetime.datetime.fromisoformat(
                release_file["upload_time_iso_8601"].replace("Z", "+00:00")
            )
            metadata_digest = (
                utils.find_core_metadata_digest(release_file, self.digest_name)
                if self.core_metadata_save
                else None
            )
            for cnt, url in enumerate(download_urls):
                downloaded_metadata_file = None
                try:
                    downloaded_file = await self.download_file(
                        url,
                        release_file["size"],
                        upload_time,
                        release_file["digests"][self.digest_name],
                        urlpath=release_path,
                    )
                    if downloaded_file:
                        path = str(downloaded_file.relative_to(self.homedir))
                        downloaded_files[path] = int(release_file["size"])
                    # PEP 658/714: mirror the core metadata file that is served
                    # next to its release file when upstream provides a checksum
                    if metadata_digest:
                        downloaded_metadata_file = await self.download_metadata_file(
                            f"{url}.metadata",
                            metadata_digest[1],
                            upload_time,
                            digest_name=metadata_digest[0],
                            urlpath=f"{release_path}.metadata" if release_path else "",
                        )
                        if downloaded_metadata_file:
                            path = str(
                                downloaded_metadata_file.relative_to(self.homedir)
                            )
                            downloaded_files[path] = None
                    if downloaded_file or downloaded_metadata_file:
                        break
                except Exception as e:
                    if _is_file_name_too_long(e):
                        # A release file name (usually from an absurdly long
                        # version string) that the storage cannot represent:
                        # skip the file instead of failing the package (#1228)
                        logger.error(
                            f"Skipping download for package {package.name}: "
                            f"file name too long: {url} ({e})"
                        )
                        # Keep the generated simple indexes honest: drop the
                        # file (and any version left with no files, like the
                        # release-file filters do) so the indexes do not
                        # advertise an artifact that was never stored.
                        for version_files in package.releases.values():
                            if release_file in version_files:
                                version_files.remove(release_file)
                                break
                        for version in list(package.releases):
                            if not package.releases[version]:
                                del package.releases[version]
                        break
                    # Avoid flooding log messages with exception traceback
                    if not len(download_urls) == (cnt + 1):
                        logger.info(
                            "Continuing to next candidate URL after error downloading: "
                            f"{url}"
                        )
                    # Log an ERROR entry with traceback for the last URL entry in list,
                    # suggesting the final attempt of retrieving the file has failed
                    else:
                        logger.exception(
                            f"Continuing to next file after error downloading: {url}"
                        )
                    # keep previous exception, also ignore non-default urls
                    if not deferred_exception and len(download_urls) == (cnt + 1):
                        deferred_exception = e
        if self.preview is not None:
            self.preview.record(package.name, downloaded_files)
        if deferred_exception:
            raise deferred_exception  # raise the exception after trying all files
        if self.preview is None:
            self.altered_packages[package.name] = set(downloaded_files)

    def sync_simple_pages(self, package: Package) -> None:
        logger.info(
            f"Storing index page(s): {package.name} - in "
            + str(self.simple_directory(package))
        )
        simple_pages_content = self.simple_api.generate_simple_pages(package)

        if not self.simple_directory(package).exists():
            self.simple_directory(package).mkdir(parents=True)

        if self.keep_index_versions > 0:
            self._save_simple_page_version(package, simple_pages_content)
        else:
            self.write_simple_pages(package, simple_pages_content)

    def write_simple_pages(self, package: Package, content: SimpleFormats) -> None:
        logger.debug(f"Attempting to write PEP691 simple pages for {package.name}")
        if content.html:
            for html_page in ("index.html", "index.v1_html"):
                simple_page = self.simple_directory(package) / html_page
                with self.storage_backend.rewrite(
                    simple_page, "w", encoding="utf-8"
                ) as f:
                    f.write(content.html)
                self.diff_file_list.append(simple_page)
        if content.json:
            simple_json_page = self.simple_directory(package) / "index.v1_json"
            with self.storage_backend.rewrite(
                simple_json_page, "w", encoding="utf-8"
            ) as f:
                f.write(content.json)
            self.diff_file_list.append(simple_json_page)

    def _save_simple_page_version(
        self, package: Package, content: SimpleFormats
    ) -> None:
        logger.debug(
            "Attempting to write PEP691 versioned simple pages for " + package.name
        )
        versions_path = self._prepare_versions_path(package)
        timestamp = utils.make_time_stamp()
        version_file_names = (
            ("index.html", f"index_{package.serial}_{timestamp}.html", content.html),
            (
                "index.v1_html",
                f"index_{package.serial}_{timestamp}.v1_html",
                content.html,
            ),
            (
                "index.v1_json",
                f"index_{package.serial}_{timestamp}.v1_json",
                content.json,
            ),
        )
        for link_name, version_file, page_content in version_file_names:
            if not page_content:
                logger.debug(f"No {link_name} content for {package.name}. Skipping.")
                continue
            full_version_path = versions_path / version_file
            with self.storage_backend.rewrite(
                full_version_path, "w", encoding="utf-8"
            ) as f:
                f.write(page_content)

            self.diff_file_list.append(full_version_path)

            symlink_path = self.simple_directory(package) / link_name
            # TODO: Should this be and rather than or?
            if symlink_path.exists() or symlink_path.is_symlink():
                symlink_path.unlink()

            symlink_path.symlink_to(full_version_path)

    def _prepare_versions_path(self, package: Package) -> Path:
        versions_path = (
            self.storage_backend.PATH_BACKEND(str(self.simple_directory(package)))
            / "versions"
        )
        if not versions_path.exists():
            versions_path.mkdir()
        else:
            for ext in (".html", ".v1_html", ".v1_json"):
                version_files = sorted(
                    (p for p in versions_path.iterdir() if p.name.endswith(ext)),
                    key=_index_version_sort_key,
                )
                version_files_to_remove = (
                    len(version_files) - self.keep_index_versions + 1
                )
                for i in range(version_files_to_remove):
                    version_files[i].unlink()

        return versions_path

    # TODO: This can also return SwiftPath instances now...
    def _file_url_to_local_path(self, url: str) -> Path:
        path = utils.local_release_file_path(self.webdir, url)
        if path is None:
            raise RuntimeError(f"Got invalid download URL: {url}")
        return path

    # TODO: This can also return SwiftPath instances now...
    async def download_file(
        self,
        url: str,
        file_size: str,
        upload_time: datetime.datetime,
        digest: str,
        chunk_size: int = 64 * 1024,
        urlpath: str = "",
    ) -> Path | None:
        if urlpath != "":
            path = self._file_url_to_local_path(urlpath)
        else:
            path = self._file_url_to_local_path(url)
        loop = asyncio.get_running_loop()

        check_file = (
            self.storage_backend.check_release_file
            if self.preview is not None
            else self.storage_backend.release_file_is_current
        )
        is_current = await loop.run_in_executor(
            self.storage_backend.executor,
            lambda: check_file(
                path,
                size=int(file_size),
                upload_time=upload_time,
                digest=digest,
                compare_method=self.compare_method,
                digest_name=self.digest_name,
            ),
        )
        if is_current:
            return None
        if self.preview is not None:
            return path

        logger.info(f"Downloading: {url}")
        await fetch_and_store(
            self.master,
            self.storage_backend,
            url,
            path,
            digest,
            upload_time,
            chunk_size,
            digest_name=self.digest_name,
        )
        return path

    async def download_metadata_file(
        self,
        url: str,
        digest: str,
        upload_time: datetime.datetime,
        digest_name: str = "sha256",
        chunk_size: int = 64 * 1024,
        urlpath: str = "",
    ) -> Path | None:
        """Download a release file's PEP 658/714 core metadata file to live
        alongside it in the mirror (release file path + ".metadata")"""
        if urlpath != "":
            path = self._file_url_to_local_path(urlpath)
        else:
            path = self._file_url_to_local_path(url)
        loop = asyncio.get_running_loop()

        # Upstream only advertises checksums for core metadata files, so
        # unlike release files there is no size to compare
        def metadata_file_is_current() -> bool:
            if not self.storage_backend.exists(path):
                return False
            if self.compare_method == "stat" and (
                self.storage_backend.get_upload_time(path) == upload_time
            ):
                return True
            return self.storage_backend.get_hash(path, digest_name) == digest

        is_current = await loop.run_in_executor(
            self.storage_backend.executor, metadata_file_is_current
        )
        if is_current:
            return None
        if self.preview is not None:
            return path

        logger.info(f"Downloading core metadata: {url}")
        await fetch_and_store(
            self.master,
            self.storage_backend,
            url,
            path,
            digest,
            upload_time,
            chunk_size,
            digest_name=digest_name,
        )
        return path


async def fetch_and_store(
    master: Master,
    storage_backend: Storage,
    url: str,
    path: PATH_TYPES,
    digest: str,
    upload_time: datetime.datetime,
    chunk_size: int = 64 * 1024,
    digest_name: str = "sha256",
    return_size: bool = False,
) -> int | None:
    """
    Fetch from url and store in path.
    """
    if not isinstance(path, storage_backend.PATH_BACKEND):
        path = storage_backend.PATH_BACKEND(str(path))
    dirname = path.parent
    if not dirname.exists():
        dirname.mkdir(parents=True)

    # Even more special handling for the serial of package files here:
    # We do not need to track a serial for package files
    # as PyPI generally only allows a file to be uploaded once
    # and then maybe deleted. Re-uploading (and thus changing the hash)
    # is only allowed in extremely rare cases with intervention from the
    # PyPI admins.
    r_generator = master.get(url, required_serial=None)
    response = await r_generator.asend(None)

    checksum = hashlib.new(digest_name)
    file_metadata = storage_backend.build_release_file_metadata(
        digest, upload_time, digest_name
    )
    digest_mismatch = False
    size = 0
    try:
        with storage_backend.rewrite(path, "wb", file_metadata=file_metadata) as f:
            while True:
                chunk = await response.content.read(chunk_size)
                if not chunk:
                    break
                checksum.update(chunk)
                f.write(chunk)
                size += len(chunk)

            existing_hash = checksum.hexdigest()
            if existing_hash != digest:
                # Bad case: the file we got does not match the expected
                # checksum. Even if this should be the rare case of a
                # re-upload this will fix itself in a later run.
                digest_mismatch = True
                raise ValueError(
                    f"Inconsistent file. {url} has hash {existing_hash} "
                    + f"instead of {digest}."
                )
    except ValueError:
        # delete that bad file
        if (
            digest_mismatch
            and storage_backend.stamps_metadata_on_write()
            and storage_backend.exists(path)
        ):
            storage_backend.delete_file(path)
        raise

    if not storage_backend.stamps_metadata_on_write():
        storage_backend.stamp_file_metadata(path, digest, upload_time, digest_name)

    if return_size:
        return size
    return None


async def _setup_diff_file(
    storage_plugin: Storage, configured_path: str, append_epoch: bool
) -> Path:
    # save some typing. maybe a method to add to Storage?
    async def storage_plugin_exec[T](fn: Callable[..., T], *args: Any) -> T:
        return await storage_plugin.loop.run_in_executor(
            storage_plugin.executor, fn, *args
        )

    # use the storage backend to convert an abstract path to a concrete one
    concrete_path = storage_plugin.PATH_BACKEND(configured_path)

    # create parent directory if needed
    await storage_plugin_exec(
        lambda: concrete_path.parent.mkdir(exist_ok=True, parents=True)
    )

    # adjust the file/directory name if timestamps are enabled
    if append_epoch:
        epoch = int(time.time())
        concrete_path = concrete_path.with_name(f"{concrete_path.name}-{epoch}")

    # if the path is directory, adjust to write to a file inside it
    if await storage_plugin_exec(concrete_path.is_dir):
        concrete_path = concrete_path / "mirrored-files"

    # if there is an existing file there then delete it
    if await storage_plugin_exec(concrete_path.is_file):
        concrete_path.unlink()

    return concrete_path


async def mirror(
    config: configparser.ConfigParser,
    specific_packages: list[str] | None = None,
    sync_simple_index: bool = True,
    *,
    dry_run: bool = False,
    force_check: bool = False,
) -> int:
    config_values = validate_config_values(config)

    storage_plugin = next(
        iter(
            storage_backend_plugins(
                config_values.storage_backend_name, config=config, clear_cache=True
            )
        )
    )

    diff_full_path: Path | None = None
    if config_values.diff_file_path and not dry_run:
        diff_full_path = await _setup_diff_file(
            storage_plugin,
            config_values.diff_file_path,
            config_values.diff_append_epoch,
        )

    mirror_url = config.get("mirror", "master")
    allow_non_https = config.getboolean("mirror", "allow-non-https")
    timeout = config.getfloat("mirror", "timeout")
    global_timeout = config.getfloat("mirror", "global-timeout", fallback=None)
    proxy = config.get("mirror", "proxy", fallback=None)
    storage_backend = config_values.storage_backend_name
    homedir = Path(config.get("mirror", "directory"))

    # Always reference those classes here with the fully qualified name to
    # allow them being patched by mock libraries!
    async with Master(
        mirror_url,
        timeout,
        global_timeout,
        proxy,
        allow_non_https,
    ) as master:
        # The filters load, and the allowlist resolves its dependencies, while
        # the mirror is built. A dry run resolves in memory only: it writes no
        # resolver cache or resolver_output_file.
        with resolver.dry_run() if dry_run else nullcontext():
            mirror = BandersnatchMirror(
                homedir,
                master,
                storage_backend=storage_backend,
                stop_on_error=config.getboolean("mirror", "stop-on-error"),
                workers=config.getint("mirror", "workers"),
                hash_index=config.getboolean("mirror", "hash-index"),
                json_save=config_values.json_save,
                root_uri=config_values.root_uri,
                digest_name=config_values.digest_name,
                compare_method=config_values.compare_method,
                keep_index_versions=config.getint(
                    "mirror", "keep_index_versions", fallback=0
                ),
                diff_append_epoch=config_values.diff_append_epoch,
                diff_full_path=diff_full_path,
                cleanup=config_values.cleanup,
                cleanup_todo=config.getboolean(
                    "mirror", "cleanup_todo", fallback=False
                ),
                delete_missing_packages=config.getboolean(
                    "mirror", "delete_missing_packages", fallback=False
                ),
                release_files_save=config_values.release_files_save,
                core_metadata_save=config_values.core_metadata_save,
                download_mirror=config_values.download_mirror,
                download_mirror_no_fallback=config_values.download_mirror_no_fallback,
                simple_format=config_values.simple_format,
                preview=MirrorPreview(force_check) if dry_run else None,
            )
        changed_packages = await mirror.synchronize(
            specific_packages, sync_simple_index=sync_simple_index
        )

    if dry_run:
        return int(mirror.errors)

    logger.info(f"{len(changed_packages)} packages had changes")
    for package_name, changes in changed_packages.items():
        package_changes = []
        for change in changes:
            package_changes.append(mirror.homedir / change)
        mirror.diff_file_list.extend(package_changes)
        loggable_changes = [str(chg) for chg in package_changes]
        logger.debug(f"{package_name} added: {loggable_changes}")

    if diff_full_path:
        logger.info(f"Writing diff file to '{diff_full_path}'")
        # File is written in text mode; universal newlines will translate this to os.linesep
        diff_text = "\n".join([str(chg.absolute()) for chg in mirror.diff_file_list])
        await storage_plugin.loop.run_in_executor(
            storage_plugin.executor, diff_full_path.write_text, diff_text
        )

    if specific_packages is not None and mirror.errors:
        logger.error("Not all of the requested packages were synced")
        return 1

    return 0
