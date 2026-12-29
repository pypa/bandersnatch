from configparser import ConfigParser
from os import sep
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import pytest

from bandersnatch import utils
from bandersnatch.configuration import BandersnatchConfig, validate_config_values
from bandersnatch.package import Package
from bandersnatch.simple import (
    InvalidDigestFormat,
    InvalidSimpleFormat,
    SimpleAPI,
    SimpleFormat,
    get_digest_value,
)
from bandersnatch.storage import Storage
from bandersnatch.tests.test_simple_fixtures import (
    EXPECTED_SIMPLE_GLOBAL_JSON_COMPACT,
    EXPECTED_SIMPLE_GLOBAL_JSON_PRETTY,
    EXPECTED_SIMPLE_SIXTYNINE_JSON_1_1,
    EXPECTED_SIMPLE_SIXTYNINE_JSON_PRETTY_1_1,
    SIXTYNINE_METADATA,
)
from bandersnatch_storage_plugins.filesystem import FilesystemStorage


def test_format_invalid() -> None:
    with pytest.raises(InvalidSimpleFormat):
        SimpleAPI(Storage(), "l33t", [], "sha256", False, None)


def test_format_valid() -> None:
    s = SimpleAPI(Storage(), "ALL", [], "sha256", False, None)
    assert s.format == SimpleFormat.ALL


def test_digest_invalid() -> None:
    with pytest.raises(InvalidDigestFormat):
        SimpleAPI(Storage(), "ALL", [], "digest", False, None)


def test_digest_valid() -> None:
    s = SimpleAPI(Storage(), "ALL", [], "md5", False, None)
    assert s.digest_name == "md5"


@pytest.mark.parametrize("digest", ["sha256", "sha512", "sha3_256", " SHA512 "])
def test_get_digest_value_supported(digest: str) -> None:
    assert get_digest_value(digest) == digest.strip().lower()


@pytest.mark.parametrize(
    "digest", ["shake_128", "shake_256", "md5-sha1", "ripemd160", "digest"]
)
def test_get_digest_value_unsupported(digest: str) -> None:
    with pytest.raises(InvalidDigestFormat) as exc_info:
        get_digest_value(digest)
    valid_options = str(exc_info.value).split("Valid Options: ")[1]
    assert "shake_128" not in valid_options
    assert "shake_256" not in valid_options


def test_digest_not_provided_by_source() -> None:
    s = SimpleAPI(Storage(), SimpleFormat.JSON, [], "sha512", False, None)
    p = Package("69")
    p._metadata = SIXTYNINE_METADATA  # only has md5 and sha256
    with pytest.raises(InvalidDigestFormat, match="sha512.*not provided") as exc_info:
        s.validate_digest_availability(p)
    valid_options = str(exc_info.value).split(
        "Valid configurable digests for this source: "
    )[1]
    assert "shake_128" not in valid_options
    assert "shake_256" not in valid_options


def test_digest_config_default() -> None:
    c = BandersnatchConfig(load_defaults=True)
    config = validate_config_values(c)
    s = SimpleAPI(Storage(), "ALL", [], config.digest_name, False, None)
    assert config.digest_name in utils.supported_digests()
    assert s.digest_name == "sha256"


def test_json_package_page() -> None:
    s = SimpleAPI(Storage(), SimpleFormat.JSON, [], "sha256", False, None)
    p = Package("69")
    p._metadata = SIXTYNINE_METADATA
    assert EXPECTED_SIMPLE_SIXTYNINE_JSON_1_1 == s.generate_json_simple_page(p)
    # Only testing pretty so it's easier for humans ...
    assert EXPECTED_SIMPLE_SIXTYNINE_JSON_PRETTY_1_1 == s.generate_json_simple_page(
        p, pretty=True
    )


def test_json_package_page_core_metadata() -> None:
    from copy import deepcopy
    from json import loads
    from typing import Any

    metadata: dict[str, Any] = deepcopy(SIXTYNINE_METADATA)
    metadata["releases"]["0.69"][0]["core-metadata"] = False
    metadata["releases"]["6.9"][0]["core-metadata"] = {"sha256": "69" * 32}
    p = Package("69")
    p._metadata = metadata

    s = SimpleAPI(Storage(), SimpleFormat.JSON, [], "sha256", False, None)
    files = {f["filename"]: f for f in loads(s.generate_json_simple_page(p))["files"]}
    assert files["69-0.69.tar.gz"]["core-metadata"] is False
    assert files["69-6.9.tar.gz"]["core-metadata"] == {"sha256": "69" * 32}

    # PEP 714 also allows true (metadata exists without a checksum) - we
    # deliberately don't advertise files we could not verify + mirror
    metadata["releases"]["0.69"][0]["core-metadata"] = True
    files = {f["filename"]: f for f in loads(s.generate_json_simple_page(p))["files"]}
    assert "core-metadata" not in files["69-0.69.tar.gz"]

    # Disabling core-metadata emits no keys at all
    s = SimpleAPI(Storage(), SimpleFormat.JSON, [], "sha256", False, None, False)
    files = {f["filename"]: f for f in loads(s.generate_json_simple_page(p))["files"]}
    assert all("core-metadata" not in f for f in files.values())


def test_simple_pages_with_configured_digest() -> None:
    from copy import deepcopy
    from json import loads

    metadata: dict[str, Any] = deepcopy(SIXTYNINE_METADATA)
    metadata["releases"]["6.9"][0]["core-metadata"] = {"sha512": "69" * 64}
    for release in metadata["releases"].values():
        for release_file in release:
            release_file["digests"]["sha512"] = "69" * 64

    p = Package("69")
    p._metadata = metadata
    s = SimpleAPI(Storage(), SimpleFormat.ALL, [], "sha512", False, None)
    files = {f["filename"]: f for f in loads(s.generate_json_simple_page(p))["files"]}
    assert all(f["hashes"] == {"sha512": "69" * 64} for f in files.values())
    assert files["69-6.9.tar.gz"]["core-metadata"] == {"sha512": "69" * 64}
    assert f"#sha512={'69' * 64}" in s.generate_html_simple_page(p)


@pytest.mark.parametrize(
    ("pretty", "expected"),
    [
        (False, EXPECTED_SIMPLE_GLOBAL_JSON_COMPACT),
        (True, EXPECTED_SIMPLE_GLOBAL_JSON_PRETTY),
    ],
)
@pytest.mark.asyncio
async def test_json_index_page(pretty: bool, expected: str) -> None:
    c = ConfigParser()
    c.add_section("mirror")
    c["mirror"]["workers"] = "1"
    c["mirror"]["storage-filesystem-manage-permissions"] = "true"
    s = SimpleAPI(
        FilesystemStorage(config=c), SimpleFormat.ALL, [], "sha256", False, None
    )
    with TemporaryDirectory() as td:
        td_path = Path(td)
        simple_dir = td_path / "simple"
        sixtynine_dir = simple_dir / "69"
        foo_dir = simple_dir / "foo"
        for a_dir in (sixtynine_dir, foo_dir):
            a_dir.mkdir(parents=True)

        sixtynine_html = sixtynine_dir / "index.html"
        foo_html = foo_dir / "index.html"
        for a_file in (sixtynine_html, foo_html):
            a_file.touch()

        s.sync_index_page(True, td_path, 12345, pretty=pretty)
        # See we get the files we expect on the file system
        # index.html is needed to trigger the global index finding the package
        assert """\
simple
simple{0}69
simple{0}69{0}index.html
simple{0}foo
simple{0}foo{0}index.html
simple{0}index.html
simple{0}index.v1_html
simple{0}index.v1_json""".format(sep) == utils.find(td_path)
        # Check format of JSON
        assert (simple_dir / "index.v1_json").open("r").read() == expected


@pytest.mark.parametrize("value", [None, "", "missing"])
def test_json_package_page_no_requires_python_or_upload_time(
    value: str | None,
) -> None:
    from copy import deepcopy
    from json import loads
    from typing import Any

    # PyPI's JSON API reports a file with no Requires-Python as null.
    metadata: dict[str, Any] = deepcopy(SIXTYNINE_METADATA)
    for release in metadata["releases"].values():
        for release_file in release:
            for key in ("requires_python", "upload_time_iso_8601"):
                if value == "missing":
                    del release_file[key]
                else:
                    release_file[key] = value
    p = Package("69")
    p._metadata = metadata

    s = SimpleAPI(Storage(), SimpleFormat.JSON, [], "sha256", False, None)
    files = {f["filename"]: f for f in loads(s.generate_json_simple_page(p))["files"]}
    assert files
    # Both keys are optional, and an empty upload-time is not a valid timestamp.
    for name, page_file in files.items():
        assert "requires-python" not in page_file, name
        assert "upload-time" not in page_file, name


@pytest.mark.parametrize(
    ("yanked", "reason", "expected"),
    [
        (True, "Broken release", "Broken release"),
        (True, None, True),
        (True, "", True),
        (False, None, False),
    ],
)
def test_json_package_page_yanked(
    yanked: bool, reason: str | None, expected: str | bool
) -> None:
    from copy import deepcopy
    from json import loads

    metadata: dict[str, Any] = deepcopy(SIXTYNINE_METADATA)
    metadata["releases"]["6.9"][0].update(yanked=yanked, yanked_reason=reason)
    p = Package("69")
    p._metadata = metadata

    s = SimpleAPI(Storage(), SimpleFormat.JSON, [], "sha256", False, None)
    files = {f["filename"]: f for f in loads(s.generate_json_simple_page(p))["files"]}
    assert files["69-6.9.tar.gz"]["yanked"] == expected
    assert files["69-0.69.tar.gz"]["yanked"] is False
