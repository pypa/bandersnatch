import contextlib
import datetime
import filecmp
import hashlib
import logging
import os
import pathlib
import shutil
import tempfile
from collections.abc import Generator
from typing import IO, Any

import filelock

from bandersnatch.storage import PATH_TYPES, StoragePlugin

logger = logging.getLogger("bandersnatch")


class FilesystemStorage(StoragePlugin):
    name = "filesystem"
    PATH_BACKEND: type[pathlib.Path] = pathlib.Path

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)

    def initialize_plugin(self) -> None:
        self.manage_permissions = self.configuration.getboolean(
            "mirror", "storage-filesystem-manage-permissions", fallback=True
        )

    def get_lock(self, path: str | None = None) -> filelock.FileLock:
        """
        Retrieve the appropriate `FileLock` backend for this storage plugin

        :param str path: The path to use for locking
        :return: A `FileLock` backend for obtaining locks
        :rtype: filelock.FileLock
        """
        if path is None:
            path = self.mirror_base_path.joinpath(self.flock_path).as_posix()
        logger.debug(f"Retrieving FileLock instance @ {path}")
        return filelock.FileLock(path)

    def walk(self, root: PATH_TYPES, dirs: bool = True) -> list[pathlib.Path]:
        if not isinstance(root, pathlib.Path):
            root = pathlib.Path(str(root))

        results: list[pathlib.Path] = []
        for pth in root.iterdir():
            if pth.is_dir():
                if dirs:
                    results.append(pth)
                for subpath in self.walk(pth, dirs=dirs):
                    results.append(pth / subpath)
            else:
                results.append(pth)
        return results

    def find(self, root: PATH_TYPES, dirs: bool = True) -> str:
        """A test helper simulating 'find'.

        Iterates over directories and filenames, given as relative paths to the
        root.

        """
        results = self.walk(root, dirs=dirs)
        results.sort()
        return "\n".join(str(result.relative_to(root)) for result in results)

    @contextlib.contextmanager
    def rewrite(
        self,
        filepath: PATH_TYPES,
        mode: str = "w",
        file_metadata: dict[str, str] | None = None,
        **kw: Any,
    ) -> Generator[IO, None, None]:
        """Rewrite an existing file atomically to avoid programs running in
        parallel to have race conditions while reading."""
        # TODO: Account for alternative backends
        if isinstance(filepath, str):
            base_dir = os.path.dirname(filepath)
            filename = os.path.basename(filepath)
        else:
            base_dir = str(filepath.parent)
            filename = filepath.name

        # Change naming format to be more friendly with distributed POSIX
        # filesystems like GlusterFS that hash based on filename
        # GlusterFS ignore '.' at the start of filenames and this avoid rehashing
        with tempfile.NamedTemporaryFile(
            mode=mode, prefix=f".{filename}.", delete=False, dir=base_dir, **kw
        ) as f:
            filepath_tmp = f.name
            try:
                yield f
            except BaseException:
                # A failed write must not leave the partial temporary file
                # behind in the mirror directory. Close first: Windows
                # cannot unlink a file that is still open.
                f.close()
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(filepath_tmp)
                raise

        if not self.exists(filepath_tmp):
            # Allow our clients to remove the file in case it doesn't want it to be
            # put in place actually but also doesn't want to error out.
            return
        os.chmod(filepath_tmp, 0o100644)
        logger.debug(
            f"Writing temporary file {filepath_tmp} to target destination: {filepath!s}"
        )
        self.move_file(filepath_tmp, filepath)

    @contextlib.contextmanager
    def update_safe(self, filename: PATH_TYPES, **kw: Any) -> Generator[IO, None, None]:
        """Rewrite a file atomically.

        Clients are allowed to delete the tmpfile to signal that they don't
        want to have it updated.

        """
        with tempfile.NamedTemporaryFile(
            dir=os.path.dirname(filename),
            delete=False,
            prefix=f"{os.path.basename(filename)}.",
            **kw,
        ) as tf:
            if self.exists(filename):
                os.chmod(tf.name, os.stat(filename).st_mode & 0o7777)
            try:
                yield tf
            except BaseException:
                # A failed write must not leave the partial temporary file
                # behind in the mirror directory. Close first: Windows
                # cannot unlink a file that is still open.
                tf.close()
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(tf.name)
                raise
            if not self.exists(tf.name):
                return
            filename_tmp = tf.name
        if self.exists(filename) and self.compare_files(filename, filename_tmp):
            logger.debug(f"File not changed...deleting temporary file: {filename_tmp}")
            os.unlink(filename_tmp)
        else:
            logger.debug(f"Modifying destination: {filename!s} with: {filename_tmp}")
            self.move_file(filename_tmp, filename)

    def compare_files(self, file1: PATH_TYPES, file2: PATH_TYPES) -> bool:
        """Compare two files, returning true if they are the same and False if not."""
        return filecmp.cmp(str(file1), str(file2), shallow=False)

    def copy_file(self, source: PATH_TYPES, dest: PATH_TYPES) -> None:
        """Copy a file from **source** to **dest**"""
        if not self.exists(source):
            raise FileNotFoundError(source)
        if self.manage_permissions:
            shutil.copy(source, dest)
        else:
            shutil.copyfile(source, dest)
        return

    def move_file(self, source: PATH_TYPES, dest: PATH_TYPES) -> None:
        """Move a file from **source** to **dest**"""
        if not self.exists(source):
            raise FileNotFoundError(source)
        shutil.move(str(source), dest)
        return

    def write_file(self, path: PATH_TYPES, contents: str | bytes) -> None:
        """Write data to the provided path.  If **contents** is a string, the file will
        be opened and written in "r" + "utf-8" mode, if bytes are supplied it will be
        accessed using "rb" mode (i.e. binary write)."""
        if not isinstance(path, pathlib.Path):
            path = pathlib.Path(path)
        if isinstance(contents, str):
            path.write_text(contents)
        else:
            path.write_bytes(contents)

    @contextlib.contextmanager
    def open_file(  # noqa
        self, path: PATH_TYPES, text: bool = True, encoding: str = "utf-8"
    ) -> Generator[IO, None, None]:
        """Yield a file context to iterate over. If text is true, open the file with
        'rb' mode specified."""
        mode = "r" if text else "rb"
        file_encoding = None
        if text:
            file_encoding = encoding
        if not isinstance(path, pathlib.Path):
            path = pathlib.Path(path)
        with path.open(mode=mode, encoding=file_encoding) as fh:
            yield fh

    def read_file(
        self,
        path: PATH_TYPES,
        text: bool = True,
        encoding: str = "utf-8",
        errors: str | None = None,
    ) -> str | bytes:
        """Return the contents of the requested file, either a bytestring or a unicode
        string depending on whether **text** is True"""
        with self.open_file(path, text=text, encoding=encoding) as fh:
            contents: str | bytes = fh.read()
        return contents

    def delete_file(self, path: PATH_TYPES, dry_run: bool = False) -> int:
        """Delete the provided path, recursively if necessary."""
        if not isinstance(path, pathlib.Path):
            path = pathlib.Path(path)
        log_prefix = "[DRY RUN] " if dry_run else ""
        logger.info(f"{log_prefix}Removing file: {path!s}")
        if not dry_run:
            path.unlink()
        return 0

    def mkdir(
        self, path: PATH_TYPES, exist_ok: bool = False, parents: bool = False
    ) -> None:
        """Create the provided directory"""
        if not isinstance(path, pathlib.Path):
            path = pathlib.Path(path)
        return path.mkdir(exist_ok=exist_ok, parents=parents)

    def scandir(self, path: PATH_TYPES) -> Generator[os.DirEntry, None, None]:
        """Read entries from the provided directory"""
        if not isinstance(path, pathlib.Path):
            path = pathlib.Path(path)
        yield from os.scandir(path)

    def rmdir(
        self,
        path: PATH_TYPES,
        recurse: bool = False,
        force: bool = False,
        ignore_errors: bool = False,
        dry_run: bool = False,
    ) -> int:
        """Remove the directory. If recurse is True, allow removing empty children.
        If force is true, remove contents destructively."""
        if not isinstance(path, pathlib.Path):
            path = pathlib.Path(path)
        log_prefix = "[DRY RUN] " if dry_run else ""
        if force:
            logger.info(f"{log_prefix}Forcing removal of files under {path!s}")
            if not dry_run:
                shutil.rmtree(path, ignore_errors=ignore_errors)
                return 0
        if recurse:
            for subdir in path.iterdir():
                if not subdir.is_dir():
                    continue
                logger.info(f"{log_prefix}Removing directory: {subdir!s}")
                if not dry_run:
                    rc = self.rmdir(
                        subdir,
                        recurse=recurse,
                        force=force,
                        ignore_errors=ignore_errors,
                    )
                    if rc != 0:
                        return rc
        logger.info(f"{log_prefix}Removing directory: {path!s}")
        if not dry_run:
            path.rmdir()
        return 0

    def exists(self, path: PATH_TYPES) -> bool:
        """Check whether the provided path exists"""
        if not isinstance(path, pathlib.Path):
            path = pathlib.Path(path)
        return path.exists()

    def is_dir(self, path: PATH_TYPES) -> bool:
        """Check whether the provided path is a directory."""
        if not isinstance(path, pathlib.Path):
            path = pathlib.Path(path)
        return path.is_dir()

    def is_file(self, path: PATH_TYPES) -> bool:
        """Check whether the provided path is a file."""
        if not isinstance(path, pathlib.Path):
            path = pathlib.Path(path)
        return path.is_file()

    def get_hash(self, path: PATH_TYPES, function: str = "sha256") -> str:
        if not isinstance(path, pathlib.Path):
            path = pathlib.Path(path)
        logger.debug(
            f"Opening {path.as_posix()} in binary mode for hash calculation..."
        )
        with open(path.absolute().as_posix(), "rb") as f:
            digest = hashlib.file_digest(f, function).hexdigest()
        logger.debug(f"Calculated digest: {digest!s}")
        return str(digest)

    def get_file_size(self, path: PATH_TYPES) -> int:
        """Return the file size of provided path."""
        if not isinstance(path, pathlib.Path):
            path = pathlib.Path(path)
        return path.stat().st_size

    def get_upload_time(self, path: PATH_TYPES) -> datetime.datetime:
        if not isinstance(path, pathlib.Path):
            path = pathlib.Path(path)
        return datetime.datetime.fromtimestamp(path.stat().st_mtime, datetime.UTC)

    def set_upload_time(self, path: PATH_TYPES, time: datetime.datetime) -> None:
        """Set the upload time of a given **path**"""
        if not isinstance(path, pathlib.Path):
            path = pathlib.Path(path)
        ts = time.timestamp()
        os.utime(path, (ts, ts))

    def delete_package_file(self, path: PATH_TYPES) -> None:
        """Remove a file and if the dir is empty remove it"""
        if not isinstance(path, pathlib.Path):
            path = pathlib.Path(path)
        logger.info(f"unlink {str(path)}")
        path.unlink()

        parent_path = path.parent
        try:
            parent_path.rmdir()
            logger.info(f"rmdir {str(parent_path)}")
        except OSError as oe:
            logger.debug(f"Did not remove {str(parent_path)}: {str(oe)}")
