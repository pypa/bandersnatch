import logging
from collections.abc import Iterable, Iterator
from itertools import takewhile
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlsplit

if TYPE_CHECKING:
    from configparser import ConfigParser, SectionProxy

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import (
    InvalidSdistFilename,
    InvalidWheelFilename,
    canonicalize_name,
    parse_sdist_filename,
    parse_wheel_filename,
)
from packaging.version import InvalidVersion, Version

from bandersnatch.filter import FilterProjectPlugin, FilterReleasePlugin
from bandersnatch.resolver import AllowlistExpansion, expand_allowlist

from .encoding import auto_decode

logger = logging.getLogger("bandersnatch")


class AllowListProject(FilterProjectPlugin):
    name = "allowlist_project"
    # Requires iterable default
    allowlist_package_names: list[str] = []

    def initialize_plugin(self) -> None:
        """
        Initialize the plugin
        """
        # Generate a list of allowlisted packages from the configuration and
        # store it into self.allowlist_package_names attribute so this
        # operation doesn't end up in the fastpath.
        if not self.allowlist_package_names:
            names = set(self._determine_unfiltered_package_names())
            expansion = self._expand()
            if expansion:
                names |= expansion.added_names
                self.wanted_requirements = [Requirement(name) for name in names]
            self.allowlist_package_names = sorted(names)
            logger.info(
                f"Initialized project plugin {self.name}, filtering "
                + f"{self.allowlist_package_names}"
            )

    # Where this plugin's allowlist comes from, for the resolver's logs
    allowlist_source = "[allowlist] packages"

    def _requirement_groups(self) -> list[set[Requirement]]:
        """The explicit requirements, as input to dependency resolution. One
        group per requirements file."""
        return [_parse_package_lines(_allowlist_package_lines(self.configuration))]

    def _expand(self) -> AllowlistExpansion | None:
        """With resolve_dependencies on, resolve the explicit allowlist's
        dependencies. None when it's off."""
        groups = self._requirement_groups()
        return expand_allowlist(
            self.configuration,
            {req for group in groups for req in group},
            self.allowlist_source,
            groups=groups,
        )

    def _determine_unfiltered_package_names(self) -> list[str]:
        """
        Return a list of package names to be filtered base on the configuration
        file.
        """
        # This plugin only processes packages, if the line in the packages
        # configuration contains a PEP440 specifier it will be processed by the
        # allowlist release filter.  So we need to remove any packages that
        # are not applicable for this plugin.
        unfiltered_packages: set[str] = set()
        for package_line in _allowlist_package_lines(self.configuration):
            package_line = package_line.strip()
            if not package_line or package_line.startswith("#"):
                continue
            package_line, *_ = package_line.split("#", maxsplit=1)
            unfiltered_packages.add(
                canonicalize_name(Requirement(package_line.strip()).name)
            )
        return list(unfiltered_packages)

    def filter(self, metadata: dict) -> bool:
        return not self.check_match(name=metadata["info"]["name"])

    def check_match(self, **kwargs: Any) -> bool:
        """
        Check if the package name matches against a project that is allowlisted
        in the configuration.

        Parameters
        ==========
        name: str
            The normalized package name of the package/project to check against
            the blocklist.

        Returns
        =======
        bool:
            True if it matches, False otherwise.
        """
        if not self.allowlist_package_names:
            return False

        name = kwargs.get("name", None)
        if not name:
            return False

        if canonicalize_name(name) in self.allowlist_package_names:
            logger.debug(f"Package {name!r} is allowlisted")
            return False
        return True


def _allowlist_package_lines(config: "ConfigParser") -> list[str]:
    return config.get("allowlist", "packages", fallback="").split("\n")


def get_requirement_files(allowlist: "SectionProxy") -> Iterator[Path]:
    try:
        requirements_path = Path(allowlist["requirements_path"])
    except KeyError:
        requirements_path = Path()

    try:
        lines = allowlist["requirements"]
        requirements_lines = lines.split("\n")
    except KeyError:
        requirements_lines = []

    for requirement_line in requirements_lines:
        requirement_line = requirement_line.strip()
        if not requirement_line or requirement_line.startswith("#"):
            continue
        requirement_line, *_ = requirement_line.split("#", maxsplit=1)
        if requirement_line.strip().find("*") >= 0:
            files = sorted(requirements_path.glob(requirement_line.strip()))
            for file in files:
                logger.debug("considering %s", file)
                yield file
        else:
            requirement = requirement_line.strip()
            logger.debug("considering %s", requirements_path / requirement)
            yield requirements_path / requirement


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


def _requirement_from_url(package_line: str) -> Requirement | None:
    """Derive the project name from a bare URL or local path.

    pip accepts artifact URLs and local paths in requirements files and derives
    the project name from the filename, so do the same for allowlists. Returns
    None when the filename is not a recognised sdist or wheel.
    """
    parsed = urlsplit(package_line)
    path = unquote(parsed.path) if parsed.scheme else package_line
    filename = PurePosixPath(path.replace("\\", "/")).name
    try:
        name, _ = parse_sdist_filename(filename)
    except InvalidSdistFilename:
        try:
            name, _, _, _ = parse_wheel_filename(filename)
        except InvalidWheelFilename:
            return None
    return Requirement(name)


def _parse_package_lines(package_lines: list[str]) -> set[Requirement]:
    """Parse requirements file lines

    Ignores comments, pip option lines and the options after a requirement,
    such as the --hash options pip-compile --generate-hashes writes
    """
    filtered_requirements: set[Requirement] = set()
    for line in _logical_lines(package_lines):
        line, *_ = line.split("#", maxsplit=1)
        # As pip does, everything from the first option on isn't the requirement
        words = takewhile(lambda word: not word.startswith("-"), line.split())
        package_line = " ".join(words)
        if not package_line:
            continue
        try:
            requirement = Requirement(package_line)
        except InvalidRequirement:
            requirement = _requirement_from_url(package_line)
            if requirement is None:
                # Only URLs and paths are skipped. Anything else is a mistake, and
                # dropping it would quietly leave a package out of the mirror.
                if "/" not in package_line and "\\" not in package_line:
                    raise
                logger.warning(
                    "Skipping requirement line, no project name in its URL or path: %s",
                    package_line,
                )
                continue
        requirement.name = canonicalize_name(requirement.name)
        filtered_requirements.add(requirement)
    return filtered_requirements


class AllowListRequirements(AllowListProject):
    name = "project_requirements"
    allowlist_source = "[allowlist] requirements"

    def _requirement_groups(self) -> list[set[Requirement]]:
        return _requirements_by_file(self.configuration)

    def _determine_unfiltered_package_names(self) -> list[str]:
        """
        Return a list of package names to be filtered base on the configuration
        file.
        """
        return [
            req.name
            for requirements in _requirements_by_file(self.configuration)
            for req in requirements
        ]


def _requirements_by_file(config: "ConfigParser") -> list[set[Requirement]]:
    if not config.has_section("allowlist"):
        return []
    requirements = []
    for filepath in get_requirement_files(config["allowlist"]):
        with open(filepath, "rb") as req_fh:
            content = auto_decode(req_fh.read())
            requirements.append(_parse_package_lines(content.splitlines()))
    return requirements


class AllowListRelease(FilterReleasePlugin):
    name = "allowlist_release"
    # Where this plugin's allowlist comes from, for the resolver's logs
    allowlist_source = "[allowlist] packages"
    # Requires iterable default
    allowlist_package_names: list[Requirement] = []

    def initialize_plugin(self) -> None:
        """
        Initialize the plugin
        """
        # Generate a list of allowlisted packages from the configuration and
        # store it into self.allowlist_package_names attribute so this
        # operation doesn't end up in the fastpath.
        if not self.allowlist_package_names:
            requirements = self._determine_filtered_package_requirements()
            expansion = expand_allowlist(
                self.configuration,
                requirements,
                self.allowlist_source,
                groups=self._requirement_groups(requirements),
            )
            if expansion:
                # Explicit requirements keep their own specifiers. A resolved
                # dependency is pinned to its resolved versions with
                # resolver_pin_versions, else all its versions pass.
                requirements += expansion.requirements()
                self.wanted_requirements = requirements
            self.allowlist_release_requirements = requirements
            logger.info(
                f"Initialized release plugin {self.name}, filtering "
                + f"{self.allowlist_release_requirements}"
            )

    def _requirement_groups(
        self, requirements: list[Requirement]
    ) -> list[set[Requirement]]:
        """requirements as input to dependency resolution, one group per
        requirements file."""
        return [set(requirements)]

    def _determine_filtered_package_requirements(self) -> list[Requirement]:
        """
        Parse the configuration file for

        [allowlist]
        packages

        Returns
        -------
        list of packaging.requirements.Requirement
            For all PEP440 package specifiers
        """
        try:
            lines = self.allowlist["packages"]
            package_lines = lines.split("\n")
        except KeyError:
            package_lines = []
        return list(_parse_package_lines(package_lines))

    def pinned_version_exists(self, metadata: dict) -> bool:
        name = canonicalize_name(metadata["info"]["name"])
        for requirement in self.allowlist_release_requirements:
            if name != requirement.name:
                continue
            return len(requirement.specifier) > 0
        return False

    def filter(self, metadata: dict) -> bool:
        """
        Returns False if version fails the filter,
        i.e. doesn't matches an allowlist version specifier
        """
        name = metadata["info"]["name"]
        version = metadata["version"]
        return self._check_match(canonicalize_name(name), version)

    def _check_match(self, name: str, version_string: str) -> bool:
        """
        Check if the package name and version matches against an allowlisted
        package version specifier.

        Parameters
        ==========
        name: str
            Package name

        version: str
            Package version

        Returns
        =======
        bool:
            True if it matches, False otherwise.
        """
        if not name or not version_string:
            return False

        try:
            version = Version(version_string)
        except InvalidVersion:
            logger.debug(f"Package {name}=={version_string} has an invalid version")
            return False
        for requirement in self.allowlist_release_requirements:
            if name != requirement.name:
                continue
            if requirement.specifier.contains(version, prereleases=True):
                logger.debug(
                    f"MATCH: Release {name}=={version} matches specifier "
                    f"{requirement.specifier}"
                )
                return True
        return False


class AllowListRequirementsPinned(AllowListRelease):
    name = "project_requirements_pinned"
    allowlist_source = "[allowlist] requirements"

    def _requirement_groups(
        self, requirements: list[Requirement]
    ) -> list[set[Requirement]]:
        return _requirements_by_file(self.configuration)

    def _determine_filtered_package_requirements(self) -> list[Requirement]:
        """
        Parse the configuration file for
        [allowlist]
        requirements_path = /where_they_are
        requirements =
            requirements.txt

        Returns
        -------
        list of packaging.requirements.Requirement
            For all PEP440 package specifiers
        """
        filtered_requirements: set[Requirement] = set()

        try:
            filepaths = get_requirement_files(self.allowlist)
        except KeyError:
            return []
        for filepath in filepaths:
            with open(filepath) as req_fh:
                filtered_requirements |= _parse_package_lines(req_fh.readlines())
        return list(filtered_requirements)
