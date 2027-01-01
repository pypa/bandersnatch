"""
Parsing of requirement lines, shared by the allowlist and blocklist plugins and
the resolver.

Requirements files and the ``packages`` lists in ``[allowlist]`` and
``[blocklist]`` use the same syntax, so they are read by the same code.
"""

import logging
from collections.abc import Iterable, Iterator
from itertools import takewhile
from pathlib import PurePosixPath
from urllib.parse import parse_qs, unquote, urlsplit

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import (
    InvalidSdistFilename,
    InvalidWheelFilename,
    canonicalize_name,
    parse_sdist_filename,
    parse_wheel_filename,
)

logger = logging.getLogger("bandersnatch")


def _logical_lines(lines: Iterable[str]) -> Iterator[str]:
    """Join lines continued with a trailing backslash"""
    pending = ""
    for line in lines:
        line = line.strip()
        if line.startswith("#"):
            line = ""  # a comment ends a continuation, as in pip
        if line.endswith("\\"):
            pending += line.rstrip("\\") + " "
            continue
        yield pending + line
        pending = ""
    yield pending


def requirement_lines(lines: Iterable[str], *, strict: bool = False) -> Iterator[str]:
    """The requirement on each line that has one

    Leaves out comments, pip option lines and the options after a requirement,
    such as the --hash options pip-compile --generate-hashes writes

    With strict, a line with only options raises InvalidRequirement. Option lines
    are normal in a requirements file, but a mistake in a packages list: skipping
    "- foo" there would quietly leave foo out of the allowlist or blocklist.
    """
    for line in _logical_lines(lines):
        # As in pip, only a # at the start of a line or after whitespace
        # starts a comment. Keep URL fragments and any following marker.
        words = takewhile(lambda word: not word.startswith(("-", "#")), line.split())
        requirement_line = " ".join(words)
        if requirement_line:
            yield requirement_line
        elif strict and line.strip():
            raise InvalidRequirement(f"No requirement in line: {line.strip()!r}")
        elif line.strip().startswith(("-r", "--requirement")):
            logger.warning(
                "Not following %r, bandersnatch doesn't read included files",
                line.strip(),
            )


def parse_requirement(line: str) -> Requirement:
    """Parse one of requirement_lines, with its name normalized"""
    requirement = Requirement(line)
    requirement.name = canonicalize_name(requirement.name)
    return requirement


def names_whole_project(requirement: Requirement) -> bool:
    """Whether a requirement is only a name: no specifier, extras, URL or marker"""
    return not (
        requirement.specifier
        or requirement.extras
        or requirement.url
        or requirement.marker
    )


def _requirement_from_url(package_line: str) -> Requirement | None:
    """Derive the project name from a bare URL or local path.

    pip accepts artifact URLs and local paths in requirements files and derives
    the project name from the filename or an #egg= fragment, so do the same for
    allowlists. A marker after the URL is kept. Returns None when there is no name,
    or when the name or marker is invalid.
    """
    # As in pip, a marker after a URL or path needs whitespace before its ;
    # requirement_lines has already made that whitespace a single space
    url, separator, marker = package_line.partition(" ;")
    # Not urlsplit for the fragment: a local path can have one too
    location, _, fragment = url.partition("#")
    parsed = urlsplit(location)
    path = unquote(parsed.path) if parsed.scheme else location
    filename = PurePosixPath(path.replace("\\", "/")).name
    name: str
    try:
        name, _ = parse_sdist_filename(filename)
    except InvalidSdistFilename:
        try:
            name, _, _, _ = parse_wheel_filename(filename)
        except InvalidWheelFilename:
            # May have extras, as in #egg=foo[bar]
            name = parse_qs(fragment).get("egg", [""])[0]
            if not name:
                return None
    try:
        return parse_requirement(f"{name}{separator}{marker}")
    except InvalidRequirement:
        return None


def parse_package_lines(
    package_lines: Iterable[str], *, strict: bool = False
) -> set[Requirement]:
    """Parse the lines of an allowlist, including artifact URLs and paths

    Ignores comments and pip options, see requirement_lines. With strict, a URL
    or path without a project name raises InvalidRequirement too.
    """
    filtered_requirements: set[Requirement] = set()
    for package_line in requirement_lines(package_lines, strict=strict):
        try:
            requirement = parse_requirement(package_line)
        except InvalidRequirement:
            url_requirement = _requirement_from_url(package_line)
            if url_requirement is None:
                # Only URLs and paths are skipped. Anything else is a mistake, and
                # dropping it would quietly leave a package out of the mirror.
                if strict or ("/" not in package_line and "\\" not in package_line):
                    raise
                logger.warning(
                    "Skipping requirement line, no valid project name and marker "
                    "in its URL or path: %s",
                    package_line,
                )
                continue
            requirement = url_requirement
        filtered_requirements.add(requirement)
    return filtered_requirements
