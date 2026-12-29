import json
import logging
import re
from configparser import SectionProxy
from typing import Any

from humanfriendly import InvalidSize, parse_size
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import parse

from bandersnatch_filter_plugins.allowlist_name import AllowListProject

from bandersnatch.filter import Filter  # isort:skip
from bandersnatch.filter import FilterMetadataPlugin  # isort:skip
from bandersnatch.filter import FilterReleaseFilePlugin  # isort:skip

logger = logging.getLogger("bandersnatch")

# Reserved config key. Every other key in the plugin section is a metadata path.
_SEARCH_OPTION = "search"


class RegexFilter(Filter):
    """
    Plugin to download only packages having metadata matching
    at least one of the  specified patterns.
    """

    name = "regex_filter"
    match_patterns = "any"
    nulls_match = True
    # False keeps re.match. True uses re.search. Set from the `search` option.
    search: bool = False
    initialized = False
    patterns: dict = {}

    def initialize_plugin(self) -> None:
        """
        Initialize the plugin reading patterns from the config.
        """
        try:
            config: SectionProxy = self.configuration[self.name]
        except KeyError:
            return
        else:
            logger.info(f"Initializing {self.name} plugin")
            if not self.initialized:
                try:
                    self.search = config.getboolean(_SEARCH_OPTION, fallback=False)
                except ValueError:
                    logger.warning(
                        f"Invalid search value for {self.name}; "
                        "search must be a boolean, so re.match will be used."
                    )
                    self.search = False
                for k in config:
                    if k == _SEARCH_OPTION:
                        continue
                    pattern_strings = [
                        pattern for pattern in config[k].split("\n") if pattern
                    ]
                    self.patterns[k] = [
                        re.compile(pattern_string) for pattern_string in pattern_strings
                    ]
                logger.info(f"Initialized {self.name} plugin with {self.patterns}")
                self.initialized = True

    def filter(self, metadata: dict) -> bool:
        """
        Filter out all projects that don't match the specified metadata patterns.
        """
        # If no patterns set, always return true
        if not self.patterns:
            return True

        # Walk through keys of patterns dict and return True iff all match
        return all(self._match_node_at_path(k, metadata) for k in self.patterns)

    def _match_node_at_path(self, key: str, metadata: dict) -> bool:
        # Grab any tags prepended to key
        tags = key.split(":")

        # Take anything following the last semicolon as the path to the node
        path = tags.pop()

        # Set our default matching rules for each key
        match_patterns = self.match_patterns
        nulls_match = self.nulls_match

        # Interpret matching rules in tags
        if tags:
            for tag in tags:
                if tag == "not-null":
                    nulls_match = False
                if tag == "match-null":
                    nulls_match = True
                elif tag == "all":
                    match_patterns = "all"
                elif tag == "any":
                    match_patterns = "any"
                elif tag == "none":
                    match_patterns = "none"

        # Get value (List) of node using dotted path given by key
        node = self._find_element_by_dotted_path(path, metadata)

        # Use selected match mode, defaulting to "any"
        if match_patterns == "all":
            return self._match_all_patterns(key, node, nulls_match=nulls_match)
        elif match_patterns == "none":
            return self._match_none_patterns(key, node, nulls_match=nulls_match)
        else:
            return self._match_any_patterns(key, node, nulls_match=nulls_match)

    # TODO: Add unittest and cleanup code + fix typing
    def _find_element_by_dotted_path(self, path: str, metadata: dict) -> list:
        # Walk our metadata structure following dotted path.
        split_path = path.split(".")
        node = metadata
        for p in split_path:
            if p in node and node[p] is not None:
                node = node[p]
            else:
                return []
        if isinstance(node, list):  # type: ignore
            return node  # type: ignore
        else:
            return [node]

    def _match_any_patterns(
        self, key: str, values: list[str], nulls_match: bool = True
    ) -> bool:
        results = []
        for pattern in self.patterns[key]:
            if nulls_match and not values:
                results.append(True)
                continue
            for value in values:
                results.append(self._pattern_matches(pattern, value))
        return any(results)

    def _match_all_patterns(
        self, key: str, values: list[str], nulls_match: bool = True
    ) -> bool:
        results = []
        for pattern in self.patterns[key]:
            if nulls_match and not values:
                results.append(True)
                continue
            results.append(any(self._pattern_matches(pattern, v) for v in values))
        return all(results)

    def _pattern_matches(
        self,
        pattern: re.Pattern[str],
        value: str | bytes | bool | int | float | list[Any] | dict[str, Any],
    ) -> bool:
        text = self._value_as_text(value)
        if text is None:
            return False
        if self.search:
            return pattern.search(text) is not None
        return pattern.match(text) is not None

    @staticmethod
    def _value_as_text(
        value: str | bytes | bool | int | float | list[Any] | dict[str, Any],
    ) -> str | None:
        """Return the text to match a regex against, or None if there is none.

        Metadata comes from PyPI's JSON API. Strings are matched as they are,
        and other values as written in JSON, so yanked is ``true`` and size is
        ``5000``. A value that can't be turned into text matches nothing.
        """
        if isinstance(value, str):
            return value
        if isinstance(value, bytes):
            try:
                return value.decode("utf-8")
            except UnicodeDecodeError:
                logger.debug(f"Not matching {value!r}: not valid UTF-8")
                return None
        try:
            return json.dumps(value, ensure_ascii=False)
        except (TypeError, ValueError) as e:
            # TypeError: not a JSON type, e.g. a set. ValueError: circular reference.
            logger.debug(f"Not matching {value!r}: cannot be written as JSON: {e}")
            return None

    def _match_none_patterns(
        self, key: str, values: list[str], nulls_match: bool = True
    ) -> bool:
        if not values:
            return nulls_match
        return not self._match_any_patterns(key, values)


class RegexProjectMetadataFilter(FilterMetadataPlugin, RegexFilter):
    """
    Plugin to download only packages having metadata matching
    at least one of the specified patterns.
    """

    name = "regex_project_metadata"
    match_patterns = "any"
    nulls_match = True
    initialized = False
    patterns: dict = {}

    def initilize_plugin(self) -> None:
        RegexFilter.initialize_plugin(self)

    def filter(self, metadata: dict) -> bool:
        return RegexFilter.filter(self, metadata)


class RegexReleaseFileMetadataFilter(FilterReleaseFilePlugin, RegexFilter):
    """
    Plugin to download only release files having metadata
        matching at least one of the specified patterns.
    """

    name = "regex_release_file_metadata"
    match_patterns = "any"
    nulls_match = True
    initialized = False
    patterns: dict = {}

    def initilize_plugin(self) -> None:
        RegexFilter.initialize_plugin(self)

    def filter(self, metadata: dict) -> bool:
        return RegexFilter.filter(self, metadata)


class SizeProjectMetadataFilter(FilterMetadataPlugin, AllowListProject):
    """
    Plugin to download only packages having total file sizes less than
    a configurable threshold.
    """

    name = "size_project_metadata"
    initialized = False
    max_package_size: int = 0
    allowlist_package_names: list[str] = []

    def initialize_plugin(self) -> None:
        """
        Initialize the plugin reading settings from the config.
        """
        if not self.initialized:
            try:
                human_package_size = self.configuration["size_project_metadata"][
                    "max_package_size"
                ]
            except KeyError:
                logger.warning(
                    f"Unable to initialise {self.name} plugin;"
                    "must create max_package_size in configuration."
                )
                return
            try:
                self.max_package_size = parse_size(human_package_size, binary=True)
            except InvalidSize:
                logger.warning(
                    f"Unable to initialise {self.name} plugin;"
                    f'max_package_size of "{human_package_size}" is not valid.'
                )
                return
            if self.max_package_size > 0:
                if not self.allowlist_package_names:
                    self.allowlist_package_names = (
                        self._determine_unfiltered_package_names()
                    )

                log_msg = (
                    f"Initialized metadata plugin {self.name} to block projects "
                    + f"> {self.max_package_size} bytes"
                )
                if self.allowlist_package_names:
                    log_msg += (
                        "; except packages in the allowlist: "
                        + f"{self.allowlist_package_names}"
                    )
                logger.info(log_msg)

            self.initialized = True

    def filter(self, metadata: dict) -> bool:
        """
        Return False for projects with metadata indicating
        total file sizes greater than threshold.
        """
        if self.max_package_size <= 0:
            return True

        if self.allowlist_package_names and not self.check_match(
            name=metadata["info"]["name"]
        ):
            return True

        total_size = 0
        for release in metadata["releases"].values():
            for file in release:
                total_size += file["size"]

        if total_size <= self.max_package_size:
            return True

        logger.debug(
            "Skipping project %s because its total release file size is %d bytes, "
            "above the %s limit of %d bytes",
            metadata.get("info", {}).get("name", "<unknown>"),
            total_size,
            self.name,
            self.max_package_size,
        )
        return False


class VersionsCountProjectMetadataFilter(FilterMetadataPlugin, AllowListProject):
    """
    Filters projects based on the total number of published versions.

    Blocks projects where the version count is below min_versions or
    above max_versions. Projects in the allowlist bypass this filter.
    """

    name = "versions_count_project_metadata"
    initialized = False
    min_versions: int = 0
    max_versions: int = 0
    allowlist_package_names: list[str] = []

    def initialize_plugin(self) -> None:
        if self.initialized:
            return
        try:
            config = self.configuration[self.name]
        except KeyError:
            logger.warning(f"No [{self.name}] config section found; plugin inactive.")
            self.initialized = True
            return

        try:
            self.min_versions = config.getint("min_versions", fallback=0)
            self.max_versions = config.getint("max_versions", fallback=0)
        except ValueError as exc:
            logger.warning(
                f"Unable to initialise {self.name} plugin, min_versions/max_versions must be integers: {exc}"
            )
            self.min_versions = 0
            self.max_versions = 0
            self.initialized = True
            return

        if self.max_versions > 0 and self.min_versions > self.max_versions:
            logger.warning(
                f"Unable to initialise {self.name} plugin. min_versions is greater than max_versions"
            )
            self.min_versions = 0
            self.max_versions = 0
            self.initialized = True
            return

        if self.min_versions or self.max_versions:
            self.allowlist_package_names = self._determine_unfiltered_package_names()
            logger.info(
                f"Initialized {self.name}: min={self.min_versions}, "
                f"max={self.max_versions}, allowlist={self.allowlist_package_names}"
            )

        self.initialized = True

    def filter(self, metadata: dict) -> bool:
        if not self.min_versions and not self.max_versions:
            return True
        if self.allowlist_package_names and not self.check_match(
            name=metadata["info"]["name"]
        ):
            return True

        count = len(metadata["releases"])
        if self.min_versions and count < self.min_versions:
            logger.debug(
                f"Blocking {metadata['info']['name']}: "
                f"{count} versions < min {self.min_versions}"
            )
            return False
        if self.max_versions and count > self.max_versions:
            logger.debug(
                f"Blocking {metadata['info']['name']}: "
                f"{count} versions > max {self.max_versions}"
            )
            return False
        return True


class VersionRangeFilter(Filter):
    """
    Plugin to download only items having metadata
        version ranges matching specified versions.
    """

    name = "version_range_filter"
    initialized = False
    specifiers: dict = {}
    nulls_match = True

    def initialize_plugin(self) -> None:
        """
        Initialize the plugin reading version ranges from the config.
        """
        try:
            config: SectionProxy = self.configuration[
                "version_range_release_file_metadata"
            ]
        except KeyError:
            return
        else:
            if not self.initialized:
                for k in config:
                    # self.specifiers[k] = SpecifierSet(config[k])
                    self.specifiers[k] = [
                        parse(ver) for ver in config[k].split("\n") if ver
                    ]
                logger.info(
                    f"Initialized version_range_release_file_metadata plugin with {self.specifiers}"  # noqa: E501
                )
                self.initialized = True

    def filter(self, metadata: dict) -> bool:
        """
        Return False for input not having metadata
        entries matching the specified version specifier.
        """
        # If no specifiers set, always return true
        if not self.specifiers:
            return True
        # Walk through keys of patterns dict and return True iff all match

        return all(self._match_node_at_path(k, metadata) for k in self.specifiers)

    def _find_element_by_dotted_path(self, path: str, metadata: dict) -> Any:
        # Walk our metadata structure following dotted path.
        split_path = path.split(".")
        node = metadata
        for p in split_path:
            if p in node and node[p] is not None:
                node = node[p]
            else:
                return None

        return node

    def _match_node_at_path(self, key: str, metadata: dict) -> bool:
        # Grab any tags prepended to key
        tags = key.split(":")

        # Take anything following the last semicolon as the path to the node
        path = tags.pop()

        # Set our default matching rules for each key
        nulls_match = self.nulls_match

        # Interpret matching rules in tags
        if tags:
            for tag in tags:
                if tag == "not-null":
                    nulls_match = False
                if tag == "match-null":
                    nulls_match = True

        # Get value (List) of node using dotted path given by key
        node = self._find_element_by_dotted_path(path, metadata)

        # Check for null matching
        if not node:
            return nulls_match

        # Check if SpeciferSet matches target versions
        # TODO: Figure out proper intersection of SpecifierSets
        try:
            ospecs: SpecifierSet = SpecifierSet(node)
        except InvalidSpecifier:
            # Old releases can have an invalid value, e.g. `>=3.6.*`.
            # Ignore it, as pip does, and keep the item.
            name = self._find_element_by_dotted_path(
                "release_file.filename", metadata
            ) or self._find_element_by_dotted_path("info.name", metadata)
            logger.debug(f"Ignoring invalid {key}='{node}' for {name}")
            return True
        ispecs = self.specifiers[key]
        if any(ospecs.contains(ispec, prereleases=True) for ispec in ispecs):
            return True
        # Otherwise, fail
        logger.debug(
            f"Failed check for {key}='{ospecs}' against '{ispecs}'"  # noqa: E501
        )
        return False


class VersionRangeProjectMetadataFilter(FilterMetadataPlugin, VersionRangeFilter):
    """
    Plugin to download only projects having metadata
        entries matching specified version ranges.
    """

    name = "version_range_project_metadata"
    initialized = False
    specifiers: dict = {}
    nulls_match = True

    def initialize_plugin(self) -> None:
        VersionRangeFilter.initialize_plugin(self)

    def filter(self, metadata: dict) -> bool:
        return VersionRangeFilter.filter(self, metadata)


class VersionRangeReleaseFileMetadataFilter(
    FilterReleaseFilePlugin, VersionRangeFilter
):
    """
    Plugin to download only release files having metadata
        entries matching specified version ranges.
    """

    name = "version_range_release_file_metadata"
    initialized = False
    specifiers: dict = {}
    nulls_match = True

    def initialize_plugin(self) -> None:
        VersionRangeFilter.initialize_plugin(self)

    def filter(self, metadata: dict) -> bool:
        return VersionRangeFilter.filter(self, metadata)
