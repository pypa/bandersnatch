"""
Parsing of requirement lines, shared by the allowlist and blocklist plugins and
the resolver.

Requirements files and the ``packages`` lists in ``[allowlist]`` and
``[blocklist]`` use the same syntax, so they are read by the same code.
"""

from collections.abc import Iterable, Iterator
from itertools import takewhile

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name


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


def requirement_lines(lines: Iterable[str]) -> Iterator[str]:
    """The requirement on each line that has one

    Leaves out comments, pip option lines and the options after a requirement,
    such as the --hash options pip-compile --generate-hashes writes
    """
    for line in _logical_lines(lines):
        line, *_ = line.split("#", maxsplit=1)
        # As pip does, everything from the first option on isn't the requirement
        words = takewhile(lambda word: not word.startswith("-"), line.split())
        requirement_line = " ".join(words)
        if requirement_line:
            yield requirement_line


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
