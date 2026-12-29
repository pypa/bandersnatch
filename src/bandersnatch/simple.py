import html
import json
import logging
from enum import Enum, auto
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple
from urllib.parse import urlparse

from .package import Package
from .utils import find_core_metadata_digest, supported_digests

if TYPE_CHECKING:
    from .storage import Storage


class SimpleFormats(NamedTuple):
    html: str
    json: str


class SimpleFormat(Enum):
    ALL = auto()
    HTML = auto()
    JSON = auto()


logger = logging.getLogger(__name__)


class InvalidSimpleFormat(KeyError):
    """We don't have a valid format choice from configuration"""

    pass


class InvalidDigestFormat(Exception):
    """We don't have a valid digest choice from configuration"""

    pass


def get_format_value(format: str) -> SimpleFormat:
    try:
        return SimpleFormat[format.upper()]
    except KeyError:
        valid_formats = sorted([v.name for v in SimpleFormat])
        raise InvalidSimpleFormat(
            f"{format.upper()} is not a valid Simple API format. "
            + f"Valid Options: {valid_formats}"
        )


def get_digest_value(digest: str) -> str:
    normalized = (
        digest.strip().lower()
    )  # pep452 guarantees all hashlib digest keys will be lowercase
    if normalized in supported_digests():
        return normalized
    raise InvalidDigestFormat(
        f"{digest} is not a valid Simple API file hash digest. "
        + f"Valid Options: {sorted(supported_digests())}"
    )


class SimpleAPI:
    """Handle all Simple API file generation"""

    # PEP620 Simple API Version
    pypi_repository_version = "1.0"
    # PEP691 Simple API Version 1.0
    # PEP700 defines 1.1
    pypi_simple_api_version = "1.1"

    def __init__(
        self,
        storage_backend: "Storage",
        format: SimpleFormat | str,
        diff_file_list: list[Path],
        digest_name: str,
        hash_index: bool,
        root_uri: str | None,
        core_metadata: bool = True,
    ) -> None:
        self.diff_file_list = diff_file_list
        self.digest_name = get_digest_value(digest_name)
        self.format = get_format_value(format) if isinstance(format, str) else format
        self.hash_index = hash_index
        self.root_uri = root_uri
        self.storage_backend = storage_backend
        # Advertise PEP 658/714 core metadata files in generated index pages
        self.core_metadata = core_metadata

    def html_enabled(self) -> bool:
        return self.format in {SimpleFormat.ALL, SimpleFormat.HTML}

    def json_enabled(self) -> bool:
        return self.format in {SimpleFormat.ALL, SimpleFormat.JSON}

    def find_packages_in_dir(self, simple_dir: Path) -> list[str]:
        """Given a directory that contains simple packages indexes, return
        a sorted list of normalized package names.  This presumes every
        directory within is a simple package index directory."""
        return sorted({
            str(x.name) for x in self.storage_backend.scandir(simple_dir) if x.is_dir()
        })

    def gen_html_file_tags(self, release: dict) -> str:
        file_tags = ""

        # data-requires-python: requires_python
        if "requires_python" in release and release["requires_python"] is not None:
            file_tags += (
                f' data-requires-python="{html.escape(release["requires_python"])}"'
            )

        # data-core-metadata (PEP 714) + legacy data-dist-info-metadata (PEP 658)
        # which MUST match the data-core-metadata value when emitted
        if self.core_metadata:
            metadata_digest = find_core_metadata_digest(release, self.digest_name)
            if metadata_digest:
                metadata_attr = "=".join(metadata_digest)
                file_tags += (
                    f' data-core-metadata="{metadata_attr}"'
                    f' data-dist-info-metadata="{metadata_attr}"'
                )

        # data-yanked: yanked_reason
        if "yanked" in release and release["yanked"]:
            if "yanked_reason" in release and release["yanked_reason"]:
                file_tags += f' data-yanked="{html.escape(release["yanked_reason"])}"'
            else:
                file_tags += ' data-yanked=""'

        return file_tags

    # TODO: This can return SwiftPath types now
    def get_simple_dirs(self, simple_dir: Path) -> list[Path]:
        """Return a list of simple index directories that should be searched
        for package indexes when compiling the main index page."""
        if self.hash_index:
            # We are using index page directory hashing, so the directory
            # format is /simple/f/foo/.  We want to return a list of dirs
            # like "simple/f".
            subdirs = sorted(
                simple_dir / str(x.name)
                for x in self.storage_backend.scandir(simple_dir)
                if x.is_dir()
            )
        else:
            # This is the traditional layout of /simple/foo/.  We should
            # return a single directory, "simple".
            subdirs = [simple_dir]
        return subdirs

    def _file_url_to_local_url(self, url: str) -> str:
        parsed = urlparse(url)
        if not parsed.path.startswith("/packages"):
            raise RuntimeError(f"Got invalid download URL: {url}")
        # parsed.path starts with a slash, so drop a trailing one here
        prefix = self.root_uri.rstrip("/") if self.root_uri else "../.."
        return prefix + parsed.path

    def validate_digest_availability(self, package: Package) -> None:
        for f in package.release_files:
            if self.digest_name not in f["digests"]:
                configurable = sorted(
                    k for k in f["digests"].keys() if k in supported_digests()
                )
                raise InvalidDigestFormat(
                    f"Configured digest {self.digest_name!r} is not provided for "
                    f"{f['filename']} in {package.name}. "
                    f"Valid configurable digests for this source: {configurable}. "
                )

    def generate_html_simple_page(self, package: Package) -> str:
        # Generate the header of our simple page.
        simple_page_content = (
            "<!DOCTYPE html>\n"
            "<html>\n"
            "  <head>\n"
            '    <meta name="pypi:repository-version" content="{0}">\n'
            "    <title>Links for {1}</title>\n"
            "  </head>\n"
            "  <body>\n"
            "    <h1>Links for {1}</h1>\n"
        ).format(self.pypi_repository_version, package.raw_name)

        release_files = package.release_files
        logger.debug(f"There are {len(release_files)} releases for {package.name}")
        # Lets sort based on the filename rather than the whole URL
        release_files.sort(key=lambda x: x["filename"])

        digest_name = self.digest_name

        simple_page_content += "\n".join([
            '    <a href="{}#{}={}"{}>{}</a><br/>'.format(
                self._file_url_to_local_url(r["url"]),
                digest_name,
                r["digests"][digest_name],
                self.gen_html_file_tags(r),
                r["filename"],
            )
            for r in release_files
        ])

        simple_page_content += (
            f"\n  </body>\n</html>\n<!--SERIAL {package.last_serial}-->"
        )

        return simple_page_content

    def generate_json_simple_page(
        self, package: Package, *, pretty: bool = False
    ) -> str:
        package_json: dict[str, Any] = {
            "files": [],
            "meta": {
                "api-version": self.pypi_simple_api_version,
                "_last-serial": str(package.last_serial),
            },
            "name": package.name,
            # TODO: Just sorting by default sort - Maybe specify order in future PEP
            "versions": sorted(package.releases.keys()),
        }

        release_files = package.release_files
        release_files.sort(key=lambda x: x["filename"])

        # Add release files into the JSON dict
        for r in release_files:
            file_json: dict[str, Any] = {
                "filename": r["filename"],
                "hashes": {
                    self.digest_name: r["digests"][self.digest_name],
                },
                "requires-python": r.get("requires_python"),
                "size": r["size"],
                "upload-time": r.get("upload_time_iso_8601"),
                "url": self._file_url_to_local_url(r["url"]),
                # PEP 691: the reason, or true for a file yanked without one
                "yanked": bool(r.get("yanked")) and (r.get("yanked_reason") or True),
            }
            # Both keys are optional strings (PEP 691, PEP 700), so leave them out
            # without a value. uv rejects the whole page if upload-time is null or
            # empty, as neither is a timestamp.
            for key in ("requires-python", "upload-time"):
                if not file_json[key]:
                    del file_json[key]
            # PEP 714 only emits the core-metadata key - never the
            # legacy dist-info-metadata key which older pip mis-parses
            if self.core_metadata:
                metadata_digest = find_core_metadata_digest(r, self.digest_name)
                if metadata_digest:
                    file_json["core-metadata"] = {
                        metadata_digest[0]: metadata_digest[1]
                    }
                elif r.get("core-metadata") is False:
                    file_json["core-metadata"] = False
            package_json["files"].append(file_json)

        if pretty:
            return json.dumps(package_json, indent=4)
        return json.dumps(package_json)

    def generate_simple_pages(self, package: Package) -> SimpleFormats:
        simple_html_content = ""
        simple_json_content = ""
        if self.format in {SimpleFormat.ALL, SimpleFormat.HTML}:
            simple_html_content = self.generate_html_simple_page(package)
            logger.debug(f"Generated simple HTML format for {package.name}")
        if self.format in {SimpleFormat.ALL, SimpleFormat.JSON}:
            simple_json_content = self.generate_json_simple_page(package)
            logger.debug(f"Generated simple JSON format for {package.name}")
        assert simple_html_content or simple_json_content
        return SimpleFormats(simple_html_content, simple_json_content)

    def sync_index_page(
        self, need_index_sync: bool, webdir: Path, serial: int, *, pretty: bool = False
    ) -> None:
        if not need_index_sync:
            return

        logger.info("Generating global index page.")
        simple_dir = webdir / "simple"
        simple_html_path = simple_dir / "index.html"
        simple_html_version_path = simple_dir / "index.v1_html"
        simple_json_path = simple_dir / "index.v1_json"

        simple_json: dict[str, Any] = {
            "meta": {
                "_last-serial": serial,
                "api-version": self.pypi_simple_api_version,
            },
            "projects": [],
        }

        with self.storage_backend.rewrite(str(simple_html_path)) as f:
            f.write("<!DOCTYPE html>\n")
            f.write("<html>\n")
            f.write("  <head>\n")
            f.write(
                '    <meta name="pypi:repository-version" content='
                f'"{self.pypi_repository_version}">\n'
            )
            f.write("    <title>Simple Index</title>\n")
            f.write("  </head>\n")
            f.write("  <body>\n")
            # This will either be the simple dir, or if we are using index
            # directory hashing, a list of subdirs to process.
            for subdir in self.get_simple_dirs(simple_dir):
                for pkg in self.find_packages_in_dir(subdir):
                    # We're really trusty that this is all encoded in UTF-8. :/
                    f.write(f'    <a href="{pkg}/">{pkg}</a><br/>\n')
                    if self.json_enabled():
                        simple_json["projects"].append({"name": pkg})
            f.write("  </body>\n</html>")

        if self.html_enabled():
            self.diff_file_list.append(simple_html_path)
            self.storage_backend.copy_file(simple_html_path, simple_html_version_path)
            self.diff_file_list.append(simple_html_version_path)
        else:
            self.storage_backend.delete_file(simple_html_path)
            logger.debug(
                f"Deleting simple {simple_html_path} as HTML format is disabled"
            )

        # TODO: If memory usage gets to high we can write out json as we go like HTML
        if self.json_enabled():
            with self.storage_backend.rewrite(str(simple_json_path)) as f:
                if pretty:
                    json.dump(simple_json, f, indent=4)
                else:
                    f.write(json.dumps(simple_json))
            self.diff_file_list.append(simple_json_path)
