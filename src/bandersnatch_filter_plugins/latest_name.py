import logging
from operator import itemgetter

from packaging.version import InvalidVersion, Version, parse

from bandersnatch.filter import FilterReleasePlugin

logger = logging.getLogger("bandersnatch")


class LatestReleaseFilter(FilterReleasePlugin):
    """
    Plugin to download only latest releases
    """

    name = "latest_release"
    keep = 0  # by default, keep 'em all
    # by default, sort by parsed version string, time (of release) is the other option
    sort_by = "version"
    keep_invalid_versions = False

    def initialize_plugin(self) -> None:
        """
        Initialize the plugin reading patterns from the config.
        """
        try:
            latest_config = self.configuration["latest_release"]
            self.keep_invalid_versions = latest_config.getboolean(
                "keep_invalid_versions", fallback=False
            )
        except (KeyError, ValueError):
            self.keep_invalid_versions = False
        logger.info(
            "Initialized latest releases plugin with keep_invalid_versions=%s",
            self.keep_invalid_versions,
        )

        if self.keep:
            return

        try:
            self.keep = int(self.configuration["latest_release"]["keep"])
        except KeyError:
            return
        except ValueError:
            return
        if self.keep > 0:
            logger.info(f"Initialized latest releases plugin with keep={self.keep}")
        try:
            sort_by = self.configuration["latest_release"]["sort_by"]
            if sort_by in ["time", "version"]:
                self.sort_by = sort_by
            else:
                logger.debug(
                    "sort_by only allows 'time' and 'version', and not '{}'".format(
                        sort_by
                    )
                )
            logger.info(
                f"Initialized latest releases plugin with sort_by={self.sort_by}"
            )
            if self.keep_invalid_versions and self.sort_by == "time":
                logger.warning(
                    "keep_invalid_versions=true is ignored when sort_by=time"
                )
        except KeyError:
            return

    def filter(self, metadata: dict) -> bool:
        """
        Returns False if version fails the filter, i.e. is not a latest/current release
        """

        info: dict = metadata["info"]
        releases: dict = metadata["releases"]
        version: str = metadata["version"]

        if self.keep_invalid_versions and self.sort_by == "version":
            try:
                parse(version)
            except InvalidVersion:
                return True

        # Time sorting can keep every release once `keep` exceeds the list.
        # Version sorting cannot: a non-PEP 440 name still has to be left out.
        if self.keep == 0 or (self.sort_by == "time" and self.keep > len(releases)):
            return True

        getter_index = 1
        if self.sort_by == "time":
            getter_index = 0
            versions_sorted = sorted(
                (release for release in releases.items() if release[1]),
                # An index that leaves upload_time_iso_8601 out of a release
                # file used to crash the sync here; sort it as the oldest.
                key=lambda x: x[1][0].get("upload_time_iso_8601") or "",
                reverse=True,
            )
        else:
            versions_pair: list[tuple[Version, str]] = []
            for version_string in releases.keys():
                try:
                    versions_pair.append((parse(version_string), version_string))
                except InvalidVersion:
                    logger.debug(
                        f"Package {info.get('name')}=={version_string} has an "
                        "invalid version"
                    )
            # Sort all versions
            versions_sorted = sorted(versions_pair, reverse=True)
        # Select the first few (larger) items
        versions_allowed = versions_sorted[: self.keep]
        # Collect string versions back into a list
        version_names = list(map(itemgetter(getter_index), versions_allowed))

        # Don't reserve a slot for the current release if file filters
        # removed all its files.
        current_version = info.get("version")
        if current_version not in version_names and metadata.get(
            "current_version_available", current_version in releases
        ):
            if len(version_names) < self.keep:
                version_names.append(current_version)
            else:
                version_names[-1] = current_version

        return version in version_names
