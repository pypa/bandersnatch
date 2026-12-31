import contextlib
import hashlib
import logging
import os
import os.path
import platform
import re
import shutil
import sys
import tempfile
from collections.abc import Generator
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import IO, Any
from urllib.parse import unquote, urlparse

import aiohttp
from packaging.tags import INTERPRETER_SHORT_NAMES

from . import __version__

logger = logging.getLogger(__name__)


def user_agent() -> str:
    template = "bandersnatch/{version} ({python}, {system})"
    template += f" (aiohttp {aiohttp.__version__})"
    version = __version__
    python = sys.implementation.name
    python += " {}.{}.{}-{}{}".format(*sys.version_info)
    uname = platform.uname()
    system = " ".join([uname.system, uname.machine])
    return template.format(**locals())


SAFE_NAME_REGEX = re.compile(r"[^A-Za-z0-9.]+")
USER_AGENT = user_agent()
WINDOWS = bool(platform.system() == "Windows")


class StrEnum(str, Enum):
    """Enumeration class where members can be treated as strings."""

    value: str

    def __str__(self) -> str:
        return self.value


def make_time_stamp() -> str:
    """Helper function that returns a timestamp suitable for use
    in a filename on any OS"""
    return f"{datetime.utcnow().isoformat()}Z".replace(":", "")


def convert_url_to_path(url: str) -> str:
    return urlparse(url).path[1:]


def local_release_file_path(webdir: Path, url: str) -> Path | None:
    """Map a release-file URL to a path strictly inside ``webdir/packages``.

    The URL path is percent-decoded and resolved. A path that escapes the
    ``packages`` directory, or that names it, is refused. ``packages`` may be
    a symlink (e.g. to another disk): containment is checked against its
    resolved target, and the returned path is built under ``webdir`` so it
    keeps going through the symlink. Callers must not write or delete a
    refused path: ``Storage.delete`` removes a directory recursively.
    """
    raw_path = unquote(urlparse(url).path)
    if not raw_path.startswith("/packages/") or raw_path.endswith("/"):
        return None
    anchor = Path(os.fspath(webdir)).resolve()
    packages_root = (anchor / "packages").resolve()
    candidate = (anchor / raw_path[1:]).resolve()
    if candidate == packages_root or not candidate.is_relative_to(packages_root):
        return None
    return webdir / "packages" / candidate.relative_to(packages_root)


def supported_digests() -> frozenset[str]:
    """Digests Bandersnatch can use as fixed-length PEP 691 checksums.

    ``algorithms_available`` is OpenSSL-dependent, so a config that validates
    on one host may fail on another. PEP 691 points at
    ``hashlib.algorithms_guaranteed`` instead. The ``shake_*`` algorithms are
    excluded because they are extendable-output functions: ``hexdigest()``
    requires a length and therefore cannot produce a fixed checksum.
    """
    return frozenset(hashlib.algorithms_guaranteed) - {"shake_128", "shake_256"}


def find_core_metadata_digest(
    release_file: dict[str, Any], preferred_digest: str = "sha256"
) -> tuple[str, str] | None:
    """Return a (digest_name, digest_value) pair for a release file's
    PEP 658/714 core metadata file or None when upstream does not
    advertise a checksum hashlib can verify.

    PyPI's JSON API sets "core-metadata" to false (no metadata file) or a
    dict of hashes - e.g. {"sha256": "..."} - for each release file. PEP 714
    also allows true (metadata exists but without a checksum) - we return
    None for that as there is nothing to verify a download against.
    Prefer the mirror's configured digest, then sha256, then any other
    hashlib supported digest so an upstream algorithm change keeps working."""
    core_metadata = release_file.get("core-metadata")
    if not isinstance(core_metadata, dict):
        return None
    for digest_name in (preferred_digest, "sha256"):
        digest = core_metadata.get(digest_name)
        if isinstance(digest, str) and digest:
            return digest_name, digest
    for digest_name, digest in sorted(core_metadata.items()):
        if digest_name in supported_digests() and isinstance(digest, str) and digest:
            return digest_name, digest
    return None


EPOCH_UPLOAD_TIME = "1970-01-01T00:00:00Z"


def release_file_upload_time(release_file: dict[str, Any]) -> datetime:
    """Return the upload time a release file carries, as an aware datetime.

    An index that leaves upload_time_iso_8601 out of a release file, or sets
    it to null, used to raise KeyError or AttributeError and take the whole
    package down with it. Such a file is treated as uploaded at the epoch,
    which is how verify already read a missing value."""
    raw_time = release_file.get("upload_time_iso_8601")
    if not isinstance(raw_time, str) or not raw_time:
        raw_time = EPOCH_UPLOAD_TIME
    return datetime.fromisoformat(raw_time.replace("Z", "+00:00"))


def hash(path: Path, function: str = "sha256") -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(
            f,
            function,
        ).hexdigest()


def find(root: Path | str, dirs: bool = True) -> str:
    """A test helper simulating 'find'.

    Iterates over directories and filenames, given as relative paths to the
    root.

    """
    # TODO: account for alternative backends
    if isinstance(root, str):
        root = Path(root)

    results: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        names = filenames
        if dirs:
            names += dirnames
        for name in names:
            results.append(Path(dirpath) / name)
    results.sort()
    return "\n".join(str(result.relative_to(root)) for result in results)


@contextlib.contextmanager
def remove_on_failure(path: str) -> Generator[None]:
    """Remove a temporary file if the block that writes it raises.

    Enter this before the file itself, so the file is closed first. Closing
    flushes, which can fail too (e.g. on a full disk), and Windows cannot unlink
    a file that is still open.
    """
    try:
        yield
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(path)
        raise


@contextlib.contextmanager
def rewrite(
    filepath: str | Path, mode: str = "w", **kw: Any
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
    f = tempfile.NamedTemporaryFile(
        mode=mode, prefix=f".{filename}.", delete=False, dir=base_dir, **kw
    )
    filepath_tmp = f.name
    with remove_on_failure(filepath_tmp), f:
        yield f

    if not os.path.exists(filepath_tmp):
        # Allow our clients to remove the file in case it doesn't want it to be
        # put in place actually but also doesn't want to error out.
        return
    os.chmod(filepath_tmp, 0o100644)
    shutil.move(filepath_tmp, filepath)


def find_all_files(files: set[Path], base_dir: Path) -> None:
    for f in base_dir.rglob("*"):
        if not f.is_file():
            continue
        if hasattr(f, "keep_file") and f.name == f.keep_file:
            continue
        files.add(f)


def unlink_parent_dir(path: Path) -> None:
    """Remove a file and if the dir is empty remove it"""
    logger.info(f"unlink {str(path)}")
    path.unlink()

    parent_path = path.parent
    try:
        parent_path.rmdir()
        logger.info(f"rmdir {str(parent_path)}")
    except OSError as oe:
        logger.debug(f"Did not remove {str(parent_path)}: {str(oe)}")


def bandersnatch_safe_name(name: str) -> str:
    """Convert an arbitrary string to a standard distribution name
    Any runs of non-alphanumeric/. characters are replaced with a single '-'.

    - This was copied from `pkg_resources` (part of `setuptools`)

    bandersnatch also lower cases the returned name
    """
    return SAFE_NAME_REGEX.sub("-", name).lower()


# From https://peps.python.org/pep-0616/
def removeprefix(original: str, prefix: str) -> str:
    """Return a string with the given prefix string removed if present.
       If the string starts with the prefix string, return string[len(prefix):].
       Otherwise, return the original string.

    Args:
        original (str): string to remove the prefix (e.g. 'py3.6')
        prefix (str): the prefix to remove (e.g. 'py')

    Returns:
        str: either the modified or the original string (e.g. '3.6')
    """
    if original.startswith(prefix):
        prefix_len = len(prefix)
        mod_str = original[prefix_len:]
        return mod_str
    else:
        return original


# Python tags https://peps.python.org/pep-0425/#python-tag
def parse_version(version: str) -> list[str]:
    """Converts a version string to a list of strings to check the 1st part of build
    tags. See PEP 425 (https://peps.python.org/pep-0425/#python-tag) for details.

    Args:
        version (str): string in the form of '{major}.{minor}'
            e.g. '3.6'

    Returns:
        List[str]: list of 1st element strings from build tag tuples
            See https://peps.python.org/pep-0425/#python-tag for details.
            Some Windows binaries have only the 1st part before the file extension.
            e.g. ['-cp36-', '-pp36-', '-ip36-', '-jy36-', '-py3.6-', '-py3.6.']
    """
    _versions: list[str] = []

    _version_with_dot = removeprefix(version.lower(), "py")
    _version_without_dot = _version_with_dot.replace(".", "")

    interpreters = list(INTERPRETER_SHORT_NAMES.values())
    interpreters.remove("py")
    tag_separator1 = "-"
    tag_separator2 = "."

    _versions.extend([
        tag_separator1 + i + _version_without_dot + tag_separator1 for i in interpreters
    ])
    _versions.extend([
        tag_separator1
        + INTERPRETER_SHORT_NAMES.get("python")
        + _version_with_dot
        + tag_separator1
    ])
    _versions.extend([
        tag_separator1
        + INTERPRETER_SHORT_NAMES.get("python")
        + _version_with_dot
        + tag_separator2
    ])

    return _versions
