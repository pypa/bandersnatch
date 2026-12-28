import argparse
import asyncio
import logging
import logging.config
import sys
from configparser import ConfigParser
from pathlib import Path

import bandersnatch.configuration
import bandersnatch.delete
import bandersnatch.log
import bandersnatch.master
import bandersnatch.mirror
import bandersnatch.verify
from bandersnatch.config.exceptions import ConfigError, ConfigFileNotFound
from bandersnatch.storage import storage_backend_plugins

# See if we have uvloop and use if so
try:
    import uvloop

    uvloop.install()
except ImportError:
    pass

logger = logging.getLogger(__name__)  # pylint: disable=C0103


def _delete_parser(subparsers: argparse._SubParsersAction) -> None:
    d = subparsers.add_parser(
        "delete",
        help=(
            "Consulte metadata (locally or remotely) and delete "
            + "entire package artifacts."
        ),
    )
    d.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Do not download or delete files",
    )
    d.add_argument(
        "--workers",
        type=int,
        default=0,
        help="# of parallel iops [Defaults to bandersnatch.conf]",
    )
    d.add_argument(
        "--skip-json-fetch",
        action="store_true",
        default=False,
        help="Skip fetching JSON metadata from PyPI for packages not found locally",
    )
    d.add_argument("pypi_packages", nargs="*")
    d.set_defaults(op="delete")


def _mirror_parser(subparsers: argparse._SubParsersAction) -> None:
    m = subparsers.add_parser(
        "mirror",
        help="Performs a one-time synchronization with the PyPI master server.",
    )
    m.add_argument(
        "--dry-run",
        action="store_true",
        help="List files a sync would download and estimate their size",
    )
    m.add_argument(
        "--force-check",
        action="store_true",
        default=False,
        help=(
            "Force bandersnatch to reset the PyPI serial (set the status file to 0) "
            + "and drop the todo list of an unfinished sync to perform a full sync"
        ),
    )
    m.add_argument(
        "--cleanup-todo",
        action="store_true",
        default=False,
        help=(
            "Remove packages that no longer exist on PyPI from the todo list. "
            + "Does not delete mirrored files. Stale serials are left in place."
        ),
    )
    m.set_defaults(op="mirror")


def _verify_parser(subparsers: argparse._SubParsersAction) -> None:
    v = subparsers.add_parser(
        "verify", help="Read in Metadata and check package file validity"
    )
    v.add_argument(
        "--delete",
        action="store_true",
        default=False,
        help=(
            "Delete unreferenced release files. Pause mirror and sync jobs "
            "until verification finishes."
        ),
    )
    v.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Do not download or delete files; log a dry-run summary at the end",
    )
    v.add_argument(
        "--json-update",
        action="store_true",
        default=False,
        help="Enable updating JSON from PyPI",
    )
    v.add_argument(
        "--workers",
        type=int,
        default=0,
        help="# of parallel iops [Defaults to bandersnatch.conf]",
    )
    v.set_defaults(op="verify")


def _sync_parser(subparsers: argparse._SubParsersAction) -> None:
    m = subparsers.add_parser(
        "sync",
        help="Synchronize specific packages with the PyPI master server.",
    )
    m.add_argument(
        "packages",
        metavar="package",
        nargs="+",
        help="The name of package to sync",
    )
    m.set_defaults(op="sync")
    m.add_argument(
        "--skip-simple-root",
        action="store_true",
        default=False,
        help="Skip updating simple index root page",
    )


def _make_parser() -> argparse.ArgumentParser:
    # Separated so sphinx-argparse-cli can do its auto documentation magic.
    parser = argparse.ArgumentParser(
        description="PyPI PEP 381 mirroring client.", prog="bandersnatch"
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {bandersnatch.__version__}"
    )
    parser.add_argument(
        "-c",
        "--config",
        default="/etc/bandersnatch.conf",
        help="use configuration file (default: %(default)s)",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        default=False,
        help="Turn on extra logging (DEBUG level)",
    )

    subparsers = parser.add_subparsers(required=True)
    _delete_parser(subparsers)
    _mirror_parser(subparsers)
    _verify_parser(subparsers)
    _sync_parser(subparsers)

    return parser


async def async_main(args: argparse.Namespace, config: ConfigParser) -> int:
    match args.op.lower():
        case "delete":
            async with bandersnatch.master.Master(
                config.get("mirror", "master"),
                config.getfloat("mirror", "timeout"),
                config.getfloat("mirror", "global-timeout", fallback=None),
            ) as master:
                return await bandersnatch.delete.delete_packages(config, args, master)
        case "verify":
            return await bandersnatch.verify.metadata_verify(config, args)
        case "sync":
            return await bandersnatch.mirror.mirror(
                config, args.packages, not args.skip_simple_root
            )

    if args.dry_run:
        return await bandersnatch.mirror.mirror(
            config, dry_run=True, force_check=args.force_check
        )

    if args.force_check:
        storage_plugin = next(
            iter(
                storage_backend_plugins(
                    backend=config.get("mirror", "storage-backend"),
                    config=config,
                    clear_cache=True,
                )
            )
        )
        mirror_dir = storage_plugin.PATH_BACKEND(config.get("mirror", "directory"))
        todo_file = mirror_dir / "todo"
        if storage_plugin.exists(todo_file):
            try:
                # A todo list left by an earlier run would be resumed instead
                # of checking all packages.
                storage_plugin.delete_file(todo_file)
                logger.info("Removed the todo list of an unfinished sync")
            except OSError as e:
                logger.error(f"Could not remove todo list ({todo_file}): {e}")
        status_file = mirror_dir / "status"
        if storage_plugin.exists(status_file):
            try:
                # Reset the serial to 0 via the storage backend so a full sync
                # occurs. Using the backend keeps this working for non-local
                # backends (e.g. S3), unlike a local shutil.move(). See #2278.
                previous_serial_raw = storage_plugin.read_file(status_file)
                previous_serial = (
                    previous_serial_raw.decode()
                    if isinstance(previous_serial_raw, bytes)
                    else previous_serial_raw
                ).strip()
                storage_plugin.write_file(status_file, "0")
                logger.debug(
                    "Force bandersnatch to check everything against the master PyPI "
                    "- status file %s was reset to serial 0 (from %s)",
                    status_file,
                    previous_serial,
                )
            except OSError as e:
                logger.error(f"Could not reset status file ({status_file}): {e}")
        else:
            logger.info(
                f"No status file to reset ({status_file}) - Full sync will occur"
            )

    if args.cleanup_todo:
        config.set("mirror", "cleanup_todo", "true")

    return await bandersnatch.mirror.mirror(config)


def main(loop: asyncio.AbstractEventLoop | None = None) -> int:
    parser = _make_parser()
    if len(sys.argv) < 2:
        parser.print_help()
        parser.exit()

    args = parser.parse_args()

    bandersnatch.log.setup_logging(args)

    # Prepare default config file if needed.
    config_path = Path(args.config)
    try:
        logger.info("Reading configuration file '%s'", config_path)
        config = bandersnatch.configuration.BandersnatchConfig(config_path)
    except ConfigFileNotFound:
        if args.op == "mirror" and args.dry_run:
            logger.error("Config file %s is required for a mirror dry run", config_path)
            return 1
        logger.warning(f"Config file '{args.config}' missing, creating default config.")
        logger.warning("Please review the config file, then run 'bandersnatch' again.")
        bandersnatch.configuration.create_example_config(config_path)
        return 1
    except ConfigError as err:
        logger.error("Unable to load configuration: %s", err)
        logger.debug("Error details:", exc_info=err)
        return 2

    user_log_config = config.get("mirror", "log-config", fallback=None)
    if user_log_config:
        logging.config.fileConfig(Path(user_log_config))

    if loop:
        loop.set_debug(args.debug)
    return asyncio.run(async_main(args, config))


if __name__ == "__main__":
    exit(main())
