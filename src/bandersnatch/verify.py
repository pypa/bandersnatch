import argparse
import asyncio
import concurrent.futures
import datetime
import hashlib
import json
import logging
import sys
from argparse import Namespace
from asyncio.queues import Queue
from collections.abc import Iterable, Iterator, Sequence
from configparser import ConfigParser
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass
from itertools import batched
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

from humanfriendly import format_size

from . import resolver
from .errors import PackageNotFound
from .filter import LoadedFilters
from .master import Master
from .mirror import fetch_and_store
from .package import Package
from .storage import PATH_TYPES, FileSpec, Storage, storage_backend_plugins
from .utils import find_core_metadata_digest, local_release_file_path

if TYPE_CHECKING:
    import sqlite3

logger = logging.getLogger(__name__)


@dataclass
class DownloadStats:
    file_count: int = 0
    total_bytes: int = 0
    unknown_size_count: int = 0

    def __add__(self, other: "DownloadStats") -> "DownloadStats":
        return DownloadStats(
            self.file_count + other.file_count,
            self.total_bytes + other.total_bytes,
            self.unknown_size_count + other.unknown_size_count,
        )

    def record_size(self, size: int | None) -> None:
        self.file_count += 1

        if size is None:
            self.unknown_size_count += 1
            return

        self.total_bytes += size


def _parse_release_file_size(jpkg: dict, json_file: str) -> int | None:
    """Return release file size in bytes, or None if the metadata value is invalid."""
    raw_size = jpkg.get("size")
    if raw_size is None:
        return None
    try:
        size = int(raw_size)
    except (TypeError, ValueError):
        logger.error(
            f"Invalid size {raw_size!r} for {jpkg.get('filename', '?')} in {json_file} "
            "- skipping release file"
        )
        return None
    if size < 0:
        logger.error(
            f"Invalid size {raw_size!r} for {jpkg.get('filename', '?')} in {json_file} "
            "- skipping release file"
        )
        return None
    return size


def log_download_summary(stats: DownloadStats, dry_run: bool = False) -> None:
    prefix = "[DRY RUN] " if dry_run else ""

    if stats.file_count == 0:
        message = (
            "No files would be downloaded" if dry_run else "No files were downloaded"
        )
        logger.info(f"{prefix}{message}")
        return

    formatted_size = format_size(stats.total_bytes, binary=True)

    action = (
        f"Would download {stats.file_count} files (~{formatted_size})"
        if dry_run
        else f"Downloaded {stats.file_count} files ({formatted_size})"
    )

    logger.info(f"{prefix}{action}")

    if stats.unknown_size_count:
        warning = f"{stats.unknown_size_count} files had unknown sizes in metadata"
        logger.warning(f"{prefix}{warning}")


def on_error(stop_on_error: bool, exception: BaseException, package: str) -> None:
    if isinstance(exception, KeyboardInterrupt):
        # Setting self.errors to True to ensure we don't save Serial
        # and thus save to disk that we've had a successful sync
        logger.info(
            "Cancelling, all downloads are forcibly stopped, data may be "
            + "corrupted."
        )
    elif isinstance(exception, TypeError) or isinstance(exception, ValueError):
        # This occurs for testing or when todolist is corrupt
        pass
    else:
        if package:
            logger.exception(f"Error syncing package: {package}")
        if stop_on_error:
            logger.error("Exiting early after error.")
            sys.exit(1)


async def get_latest_json(
    master: Master,
    json_path: Path,
    storage_backend: Storage,
    executor: concurrent.futures.ThreadPoolExecutor | None = None,
    delete_removed_packages: bool = False,
) -> None:
    try:
        # Verify has no expected serial; like the old url_fetch path, accept
        # upstreams that do not send X-PYPI-LAST-SERIAL.
        metadata = await master.get_package_metadata(json_path.name, serial=None)
    except PackageNotFound:
        if delete_removed_packages:
            json_path.unlink(missing_ok=True)
        return

    def save_json() -> None:
        json_path.parent.mkdir(parents=True, exist_ok=True)
        with storage_backend.rewrite(json_path, encoding="utf-8") as stream:
            json.dump(metadata, stream, indent=4, sort_keys=True)

    # Storage writes block (S3 uploads on close), so keep them off the loop.
    await asyncio.get_running_loop().run_in_executor(executor, save_json)


def _path_key(path: str) -> int:
    # A collision with an owned path can only keep an unowned file.
    return int.from_bytes(
        hashlib.blake2b(path.encode("utf-8", "surrogatepass"), digest_size=8).digest(),
        "big",
        signed=True,
    )


class _FileIndex:
    """Keep mirror-wide file ownership on disk until the storage scan completes."""

    def __init__(
        self,
        connection: "sqlite3.Connection",
        directory: Path,
        sqlite_version: tuple[int, int, int],
    ) -> None:
        self.connection = connection
        self.directory = directory
        # JSON files whose release files are unknown, so not in the index
        self.unreadable: list[str] = []
        connection.execute("PRAGMA journal_mode = OFF")
        connection.execute("PRAGMA synchronous = OFF")
        connection.execute("PRAGMA locking_mode = EXCLUSIVE")
        connection.execute("PRAGMA cache_size = -65536")  # 64 MiB
        connection.execute("CREATE TABLE owned (h INTEGER PRIMARY KEY)")
        unowned_schema = "CREATE TABLE unowned (path BLOB PRIMARY KEY)"
        # SQLite 3.8.2 added WITHOUT ROWID, which stores the full paths once.
        if sqlite_version >= (3, 8, 2):
            unowned_schema += " WITHOUT ROWID"
        connection.execute(unowned_schema)
        connection.execute("BEGIN")

    def extend(self, paths: Iterable[PATH_TYPES]) -> None:
        self.connection.executemany(
            "INSERT OR IGNORE INTO owned VALUES (?)",
            ((_path_key(str(path)),) for path in paths),
        )

    def record_unowned(self, paths: Iterable[PATH_TYPES]) -> int:
        # UTF-8 with surrogatepass preserves both Python's path ordering and
        # filenames that the system decoded with surrogateescape.
        rows = (
            (path.encode("utf-8", "surrogatepass"), _path_key(path))
            for path in map(str, paths)
        )
        return self.connection.executemany(
            "INSERT OR IGNORE INTO unowned "
            "SELECT ?1 WHERE NOT EXISTS (SELECT 1 FROM owned WHERE h = ?2)",
            rows,
        ).rowcount

    def unowned(self) -> Iterator[str]:
        for (path,) in self.connection.execute(
            "SELECT path FROM unowned ORDER BY path"
        ):
            yield path.decode("utf-8", "surrogatepass")

    def stored_files(
        self, storage: Storage, packages_path: Path
    ) -> Iterator[PATH_TYPES]:
        files = storage.iter_package_files(packages_path)
        if storage.PATH_BACKEND is Path:
            packages_root = packages_path.resolve()
            scratch = self.directory.resolve()
            if scratch.is_relative_to(packages_root):
                # Keep this run's scratch files out of the release-file scan
                # even if TMPDIR is inside a filesystem mirror.
                excluded = packages_path / scratch.relative_to(packages_root)
                return (
                    path for path in files if not Path(path).is_relative_to(excluded)
                )
        return files


@contextmanager
def _file_index(paths: Sequence[PATH_TYPES] | _FileIndex = ()) -> Iterator[_FileIndex]:
    if isinstance(paths, _FileIndex):
        yield paths
        return

    import sqlite3

    with TemporaryDirectory(prefix="bandersnatch-verify-") as directory:
        with closing(
            sqlite3.connect(Path(directory) / "files.db", autocommit=True)
        ) as connection:
            index = _FileIndex(connection, Path(directory), sqlite3.sqlite_version_info)
            index.extend(paths)
            yield index


async def delete_unowned_files(
    storage_backend: Storage,
    mirror_base: Path,
    executor: concurrent.futures.ThreadPoolExecutor,
    all_package_files: Sequence[PATH_TYPES] | _FileIndex,
    dry_run: bool,
) -> int:
    """
    Calculates difference in expected files and stored files. Deletes them using the storage backend implementation
    """
    loop = asyncio.get_running_loop()
    packages_path = storage_backend.PATH_BACKEND(str(mirror_base)) / "web" / "packages"

    batch_size = 256
    with _file_index(all_package_files) as index:
        owned_count = index.connection.total_changes
        stored = batched(index.stored_files(storage_backend, packages_path), batch_size)
        unowned_count = 0
        while batch := await loop.run_in_executor(executor, next, stored, ()):
            unowned_count += index.record_unowned(batch)

        # A failed build discards the scratch index. Commit the complete
        # index before using it to decide which files to delete.
        index.connection.execute("COMMIT")

        logger.info(f"We have {owned_count} files. {unowned_count} unowned files")
        if not unowned_count:
            logger.info(f"{mirror_base} has no files to delete")
            return 0

        if dry_run:
            logger.info(f"[DRY RUN] {unowned_count} unowned files:")
            for path in index.unowned():
                logger.info(path)
        else:
            logger.info(f"Deleting {unowned_count} unowned files")
            first_error: BaseException | None = None
            for paths in batched(index.unowned(), batch_size):
                results = await asyncio.gather(
                    *(
                        loop.run_in_executor(
                            executor,
                            storage_backend.delete_package_file,
                            storage_backend.PATH_BACKEND(path),
                        )
                        for path in paths
                    ),
                    return_exceptions=True,
                )
                for result in results:
                    if first_error is None and isinstance(result, BaseException):
                        first_error = result
            if first_error is not None:
                raise first_error
    return 0


def _passes_project_filters(
    project_name: str, project_filters: Sequence[object]
) -> bool:
    return all(
        plugin.filter({"info": {"name": project_name}})  # type: ignore[attr-defined]
        for plugin in project_filters
        if plugin
    )


async def load_package(
    master: Master,
    storage_backend: Storage,
    json_file: str,
    mirror_base_path: Path,
    args: argparse.Namespace,
    executor: concurrent.futures.ThreadPoolExecutor | None = None,
    stop_on_error: bool = False,
    loaded_filters: LoadedFilters | None = None,
    unreadable: list[str] | None = None,
) -> Package | None:
    if loaded_filters is None:
        loaded_filters = LoadedFilters()
    if unreadable is None:
        unreadable = []

    # The filters load, and the allowlist resolves its dependencies, on first use
    with resolver.dry_run() if args.dry_run else nullcontext():
        project_filters = loaded_filters.filter_project_plugins()

    json_base = mirror_base_path / "web" / "json"
    json_full_path = json_base / json_file

    # Filter using metadata info.name (matching mirror) rather than the
    # normalized JSON filename. Read the saved JSON first so already-excluded
    # projects skip --json-update as well.
    saved_metadata: dict | None = None
    if project_filters and storage_backend.exists(json_full_path):
        try:
            with storage_backend.open_file(json_full_path, text=True) as jfp:
                loaded = json.load(jfp)
        except ValueError:  # bad JSON or bad UTF-8, which --json-update can repair
            loaded = None
        if isinstance(loaded, dict):
            saved_metadata = loaded
            saved_info = saved_metadata.get("info")
            saved_name = (
                saved_info.get("name") if isinstance(saved_info, dict) else None
            )
            if isinstance(saved_name, str) and not _passes_project_filters(
                saved_name, project_filters
            ):
                logger.debug(
                    f"Skipping {json_file} ({saved_name}): "
                    "excluded by project filter plugin"
                )
                return None

    logger.info(f"Parsing {json_file}")

    if args.json_update:
        if not args.dry_run:
            try:
                await get_latest_json(
                    master, json_full_path, storage_backend, executor, args.delete
                )
                saved_metadata = None
            except Exception as e:
                on_error(stop_on_error, e, package=json_file)
        else:
            logger.info(f"[DRY RUN] Would of grabbed latest json for {json_file}")

    if saved_metadata is not None:
        metadata = saved_metadata
    else:
        if not storage_backend.exists(json_full_path):
            logger.debug(
                f"Not trying to sync package as {json_full_path} does not exist"
            )
            return None

        try:
            with storage_backend.open_file(json_full_path, text=True) as jfp:
                metadata = json.load(jfp)
        except json.decoder.JSONDecodeError as jde:
            logger.error(
                f"Failed to load {json_full_path} metadata: {jde} - skipping ..."
            )
            unreadable.append(json_file)
            return None

    try:
        pkg = Package.from_metadata(metadata)
    except ValueError as e:
        logger.error(
            f"Failed to load {json_full_path} into a Package: {e} - skipping ..."
        )
        unreadable.append(json_file)
        return None

    if project_filters and not _passes_project_filters(
        pkg.info["name"], project_filters
    ):
        logger.debug(
            f"Skipping {json_file} ({pkg.info['name']}): "
            "excluded by project filter plugin"
        )
        return None

    # Apply metadata, release-file, and release filter plugins like mirror
    with resolver.dry_run() if args.dry_run else nullcontext():
        if not pkg.filter_metadata(loaded_filters.filter_metadata_plugins()):
            logger.debug(f"Skipping {json_file}: excluded by metadata filter plugin")
            return None
        pkg.filter_all_releases_files(loaded_filters.filter_release_file_plugins())
        pkg.filter_all_releases(loaded_filters.filter_release_plugins())

    return pkg


async def verify(
    master: Master,
    config: ConfigParser,
    storage_backend: Storage,
    json_file: str,
    mirror_base_path: Path,
    all_package_files: list[PATH_TYPES] | _FileIndex | None,
    args: argparse.Namespace,
    executor: concurrent.futures.ThreadPoolExecutor | None = None,
    stats: DownloadStats | None = None,
    loaded_filters: LoadedFilters | None = None,
) -> None:
    """
    Verify a single package JSON file and remediate any missing/corrupt files.

    1. Caluclates expected release files from the JSON file
    2. Calls storage backend to verify the files and returns any missing or corrupt files
    3. Downloads those files and stores them using the storage backend
    """

    stop_on_error = config.getboolean("mirror", "stop-on-error")
    digest_name = config.get("mirror", "digest_name", fallback="sha256")
    core_metadata_save = config.getboolean("mirror", "core-metadata", fallback=True)

    unreadable = (
        all_package_files.unreadable
        if isinstance(all_package_files, _FileIndex)
        else []
    )
    pkg = await load_package(
        master,
        storage_backend,
        json_file,
        mirror_base_path,
        args,
        executor,
        stop_on_error,
        loaded_filters=loaded_filters,
        unreadable=unreadable,
    )

    if pkg is None:
        return

    # Build the expected FileSpec list for all release files in this package.
    specs: list[FileSpec] = []
    unverifiable: list[PATH_TYPES] = []
    for release_version in pkg.releases:
        for jpkg in pkg.releases[release_version]:
            file_size = _parse_release_file_size(jpkg, json_file)
            if file_size is None:
                # Can't be verified, but still belongs to the package
                path = local_release_file_path(mirror_base_path / "web", jpkg["url"])
                if path is not None:
                    unverifiable += [path, path.with_name(f"{path.name}.metadata")]
                continue
            raw_time = jpkg.get("upload_time_iso_8601", "1970-01-01T00:00:00Z")
            upload_time = datetime.datetime.fromisoformat(
                raw_time.replace("Z", "+00:00")
            )
            release_path = local_release_file_path(
                mirror_base_path / "web", jpkg["url"]
            )
            if release_path is None:
                logger.warning(
                    f"Skipping {jpkg['filename']}: its URL is not a file under "
                    + "the mirror packages directory"
                )
                continue
            spec = FileSpec(
                path=release_path,
                url=jpkg["url"],
                filename=jpkg["filename"],
                size=file_size,
                digests=jpkg.get("digests", {}),
                upload_time=upload_time,
            )
            specs.append(spec)

            # PEP 658/714 core metadata file mirrored alongside the release
            # file - size is unknown (0 skips size comparisons)
            metadata_digest = (
                find_core_metadata_digest(jpkg, digest_name)
                if core_metadata_save
                else None
            )
            if metadata_digest:
                metadata_url = f"{jpkg['url']}.metadata"
                metadata_spec = FileSpec(
                    path=release_path.with_name(f"{release_path.name}.metadata"),
                    url=metadata_url,
                    filename=f"{jpkg['filename']}.metadata",
                    size=0,
                    digests={metadata_digest[0]: metadata_digest[1]},
                    upload_time=upload_time,
                )
                specs.append(metadata_spec)

    if all_package_files is not None:
        all_package_files.extend(spec.path for spec in specs)
        all_package_files.extend(unverifiable)

    # Ask the storage backend which files are missing or corrupt.
    deferred_exception = None
    async for bad_spec in storage_backend.verify_files(specs, dry_run=args.dry_run):
        if args.dry_run:
            logger.info(f"[DRY RUN] {bad_spec.filename} would be fetched")
            if stats is not None:
                stats.record_size(bad_spec.size)
        else:
            # Fall back to whatever digest the spec carries when the configured
            # one is unavailable (e.g. core metadata files carry one upstream
            # advertised digest which may not match digest_name)
            fetch_digest_name = digest_name
            if fetch_digest_name not in bad_spec.digests and bad_spec.digests:
                fetch_digest_name = next(iter(sorted(bad_spec.digests)))
            try:
                size = await fetch_and_store(
                    master,
                    storage_backend,
                    bad_spec.url,
                    bad_spec.path,
                    bad_spec.digests.get(fetch_digest_name, ""),
                    bad_spec.upload_time,
                    digest_name=fetch_digest_name,
                    return_size=True,
                )

                if size is not None and stats is not None:
                    stats.record_size(size)

            except Exception as e:
                logger.exception(
                    f"Error downloading {bad_spec.filename} ({bad_spec.url})"
                )
                if not deferred_exception:
                    deferred_exception = e

    if deferred_exception:
        on_error(stop_on_error, deferred_exception, package=json_file)

    logger.info(f"Finished validating {json_file}")


async def verify_producer(
    master: Master,
    config: ConfigParser,
    storage_backend: Storage,
    all_package_files: list[PATH_TYPES] | _FileIndex | None,
    mirror_base_path: Path,
    json_files: list[str],
    args: argparse.Namespace,
    executor: concurrent.futures.ThreadPoolExecutor | None = None,
    loaded_filters: LoadedFilters | None = None,
) -> DownloadStats:
    if loaded_filters is None:
        loaded_filters = LoadedFilters()

    queue: asyncio.Queue = asyncio.Queue()
    for jf in json_files:
        await queue.put(jf)

    async def consume(q: Queue) -> DownloadStats:
        local_stats = DownloadStats()

        while True:
            try:
                json_file = q.get_nowait()
            except asyncio.QueueEmpty:
                break

            await verify(
                master,
                config,
                storage_backend,
                json_file,
                mirror_base_path,
                all_package_files,
                args,
                executor,
                stats=local_stats,
                loaded_filters=loaded_filters,
            )
        return local_stats

    verifiers = config.getint("mirror", "verifiers", fallback=3)

    consumers = [asyncio.create_task(consume(queue)) for _ in range(verifiers)]
    try:
        consumer_results = await asyncio.gather(*consumers)
    except BaseException:
        # Stop other verifiers before closing their shared HTTP session and
        # the temporary file index, and preserve the first exception.
        for consumer in consumers:
            consumer.cancel()
        await asyncio.gather(*consumers, return_exceptions=True)
        raise

    return sum(consumer_results, DownloadStats())


async def metadata_verify(config: ConfigParser, args: Namespace) -> int:
    """Crawl all saved JSON metadata or online to check we have all packages.
    If ``--delete`` is given, also remove files not referenced by any package.
    """
    # Without a consumer the ownership index stays empty, so --delete
    # would treat every release file as unowned.
    if config.getint("mirror", "verifiers", fallback=3) < 1:
        logger.error("[mirror] verifiers must be at least 1")
        return 2

    storage_backend = next(
        iter(
            storage_backend_plugins(
                config=config,
                clear_cache=True,
                backend=config.get("mirror", "storage-backend"),
            )
        )
    )

    mirror_base_path = storage_backend.PATH_BACKEND(config.get("mirror", "directory"))
    json_base = mirror_base_path / "web" / "json"
    workers = args.workers or config.getint("mirror", "workers")
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=workers)

    logger.info(f"Starting verify for {mirror_base_path} with {workers} workers")
    try:
        json_files = list(x.name for x in json_base.iterdir())
    except FileExistsError as fee:
        logger.error(f"Metadata base dir {json_base} does not exist: {fee}")
        return 2
    # Interrupted writes can leave hidden files in an otherwise empty directory.
    if all(name.startswith(".") for name in json_files):
        logger.error("No JSON metadata files found. Can not verify")
        return 3

    logger.debug(f"Found {len(json_files)} objects in {json_base}")
    logger.debug(f"Using a {workers} thread ThreadPoolExecutor")
    with _file_index() if args.delete else nullcontext() as index:
        async with Master(
            config.get("mirror", "master"),
            config.getfloat("mirror", "timeout"),
            config.getfloat("mirror", "global-timeout", fallback=None),
        ) as master:
            producer_results = await verify_producer(
                master,
                config,
                storage_backend,
                index,
                mirror_base_path,
                json_files,
                args,
                executor,
            )

        log_download_summary(producer_results, args.dry_run)

        if index is None:
            return 0

        # An interrupted write leaves a hidden temporary file, which is no package
        unreadable = [name for name in index.unreadable if not name.startswith(".")]
        if unreadable:
            # Their release files would look unowned
            logger.error(
                "Not deleting unowned files, the metadata of these packages cannot "
                + f"be read: {', '.join(sorted(unreadable))}. Run "
                + "'bandersnatch verify --json-update' to fetch it again"
            )
            return 1

        return await delete_unowned_files(
            storage_backend, mirror_base_path, executor, index, args.dry_run
        )
