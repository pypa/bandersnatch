#!/usr/bin/env python

"""
bandersnatch CI run script - Will either drive `tox` or run an Integration Test
- Rewritten in Python for easier dev contributions + Windows support

Integration Tests will go off and hit PyPI + pull allowlisted packages
then check for expected outputs to exist
"""

import json
from configparser import ConfigParser
from os import environ
from pathlib import Path
from shutil import rmtree, which
from subprocess import PIPE, STDOUT, run
from sys import exit
from tempfile import gettempdir

from src.bandersnatch.utils import hash

BANDERSNATCH_EXE = Path(
    which("bandersnatch") or which("bandersnatch.exe") or "bandersnatch"
)
EOP = "[CI ERROR]:"
MIRROR_ROOT = Path(f"{gettempdir()}/pypi")
MIRROR_BASE = MIRROR_ROOT / "web"
TGZ_SHA256 = "b6114554fb312f9b0bdeaf6a7498f7da05fc17b9250c0449ed796fac9ab663e2"
# sha256 PyPI advertises for ACMPlus-0.0.3-py3-none-any.whl's PEP 658/714
# core metadata file (immutable once published, like the release file)
ACMPLUS_WHL_METADATA_SHA256 = (
    "ee27f74bc59940133830219a8986550e444e685f7346ef2235e9489fa382aafb"
)
TOX_EXE = Path(which("tox") or "tox")

# Make Global so we can check exists before delete
A_BLACK_WHL = (
    MIRROR_BASE
    / "packages"
    / "98"
    / "87"
    / "0edf98916640efa5d0696e1abb0a8357b52e69e82322628f25bf14d263d1"
    / "black-25.1.0-cp313-cp313-macosx_10_13_x86_64.whl"
)
A_BLACK_WHL_METADATA = A_BLACK_WHL.parent / f"{A_BLACK_WHL.name}.metadata"

# Recursive allowlist dependency resolution (#2441) is a first class, tested
# feature: ci.conf doesn't list httpx's dependencies, and CI checks that uv found
# them on real PyPI and that they were mirrored too. This shares one run with the
# other checks to save GitHub Actions resources.
RESOLVER_EXPLICIT = {"httpx": "0.28.1"}
# httpx's dependency tree. Its versions float, but resolver_pin_versions
# keeps each one to the versions resolved for python 3.12 - 3.14.
RESOLVER_DEPS = ("anyio", "certifi", "h11", "httpcore", "idna")
# Added to the allowlist of the existing mirror, with a dependency of its own
RESOLVER_NEW, RESOLVER_NEW_DEP = "outcome==1.3.0.post0", "attrs"
RESOLVER_OUTPUT = MIRROR_ROOT / "resolved-allowlist.txt"
RESOLVER_CACHE = MIRROR_ROOT / "allowlist-resolved.json"


def check_ci(suppress_errors: bool = False) -> int:
    black_index = MIRROR_BASE / "simple/b/black/index.html"
    pyaib_index = MIRROR_BASE / "simple/p/pyaib/index.html"
    pyaib_json_index = MIRROR_BASE / "simple/p/pyaib/index.v1_json"
    pyaib_json = MIRROR_BASE / "json/pyaib"
    pyaib_tgz = (
        MIRROR_BASE
        / "packages"
        / "0c"
        / "af"
        / "0389466685844d95c6f1f857008d4931d14c7937ac8dba689639ccf0cc54"
        / "pyaib-2.1.0.tar.gz"
    )

    if not suppress_errors and not pyaib_index.exists():
        print(f"{EOP} No pyaib simple API index exists @ {pyaib_index}")
        return 69

    if not suppress_errors and not pyaib_json.exists():
        print(f"{EOP} No pyaib JSON API file exists @ {pyaib_json}")
        return 70

    if not suppress_errors and not pyaib_tgz.exists():
        print(f"{EOP} No pyaib tgz file exists @ {pyaib_tgz}")
        return 71

    pyaib_tgz_sha256 = hash(pyaib_tgz)
    if not suppress_errors and pyaib_tgz_sha256 != TGZ_SHA256:
        print(f"{EOP} Bad pyaib 1.0.0 sha256: {pyaib_tgz_sha256} != {TGZ_SHA256}")
        return 72

    if not suppress_errors and black_index.exists():
        print(f"{EOP} {black_index} exists ... delete failed?")
        return 73

    if not suppress_errors and A_BLACK_WHL.exists():
        print(f"{EOP} {A_BLACK_WHL} exists ... delete failed?")
        return 74

    if not suppress_errors and not pyaib_json_index.exists():
        print(f"{EOP} {pyaib_json_index} does not exist ...")
        return 75
    else:
        with pyaib_json_index.open("r") as fp:
            json.load(fp)  # Check it's valid JSON

    # PEP 658/714 core metadata checks - mirrored, checksum verified
    # and advertised in both simple index formats
    acmplus_whl_metadata = (
        MIRROR_BASE
        / "packages"
        / "8e"
        / "3c"
        / "5a7b892a2a92e8045b2e2662b5a7debb265c52964730676a31a59cd1ec56"
        / "ACMPlus-0.0.3-py3-none-any.whl.metadata"
    )
    acmplus_index_html = MIRROR_BASE / "simple/a/acmplus/index.html"
    acmplus_index_json = MIRROR_BASE / "simple/a/acmplus/index.v1_json"

    if not suppress_errors and not acmplus_whl_metadata.exists():
        print(f"{EOP} No ACMPlus core metadata file exists @ {acmplus_whl_metadata}")
        return 76

    if not suppress_errors:
        acmplus_metadata_sha256 = hash(acmplus_whl_metadata)
        if acmplus_metadata_sha256 != ACMPLUS_WHL_METADATA_SHA256:
            print(
                f"{EOP} Bad ACMPlus core metadata sha256: "
                f"{acmplus_metadata_sha256} != {ACMPLUS_WHL_METADATA_SHA256}"
            )
            return 77

        expected_html_attr = (
            f'data-core-metadata="sha256={ACMPLUS_WHL_METADATA_SHA256}"'
        )
        if expected_html_attr not in acmplus_index_html.read_text():
            print(f"{EOP} {acmplus_index_html} does not advertise core metadata")
            return 78

        with acmplus_index_json.open("r") as fp:
            acmplus_index_files = json.load(fp)["files"]
        whl_entry: dict = next(
            (
                f
                for f in acmplus_index_files
                if f["filename"] == "ACMPlus-0.0.3-py3-none-any.whl"
            ),
            {},
        )
        if whl_entry.get("core-metadata") != {"sha256": ACMPLUS_WHL_METADATA_SHA256}:
            print(f"{EOP} {acmplus_index_json} does not advertise core metadata")
            return 79

    if not suppress_errors and A_BLACK_WHL_METADATA.exists():
        print(f"{EOP} {A_BLACK_WHL_METADATA} exists ... delete failed?")
        return 80

    rmtree(MIRROR_ROOT)

    print("Bandersnatch PyPI CI finished successfully!")
    return 0


def do_ci(conf: Path, suppress_errors: bool = False) -> int:
    if not conf.exists():
        print(f"CI config {conf} does not exist for bandersnatch run")
        return 2

    returncode = check_resolver_ci(conf, suppress_errors)
    if returncode:
        return returncode

    print(f"Checking if {A_BLACK_WHL} exists")
    if not A_BLACK_WHL.exists():
        print(f"{EOP} {A_BLACK_WHL} does not exist after mirroring ...")
        if not suppress_errors:
            return 68

    print(f"Checking if {A_BLACK_WHL_METADATA} exists")
    if not A_BLACK_WHL_METADATA.exists():
        print(f"{EOP} {A_BLACK_WHL_METADATA} does not exist after mirroring ...")
        if not suppress_errors:
            return 67

    if not suppress_errors:
        returncode = check_verify_ci(conf)
        if returncode:
            return returncode

    print("Starting to deleting black from mirror ...")
    del_cmds = (
        str(BANDERSNATCH_EXE),
        "--config",
        str(conf),
        "--debug",
        "delete",
        "black",
    )
    print(f"bandersnatch delete cmd: {' '.join(del_cmds)}")
    run(del_cmds, check=not suppress_errors)

    return check_ci(suppress_errors)


def _simple_json(name: str) -> Path:
    return MIRROR_BASE / "simple" / name[0] / name / "index.v1_json"


def _run_logged(cmds: tuple[str, ...], suppress_errors: bool) -> tuple[int, str]:
    """Run bandersnatch, echo its output for the CI log and return it."""
    print(f"bandersnatch cmd: {' '.join(cmds)}")
    proc = run(cmds, stdout=PIPE, stderr=STDOUT, text=True)
    print(proc.stdout)
    if proc.returncode and not suppress_errors:
        print(f"{EOP} bandersnatch exited {proc.returncode}")
    return proc.returncode, proc.stdout


def check_verify_ci(conf: Path) -> int:
    """Tighten the platform filter on a mirror that already has Windows wheels."""
    wheels = sorted((MIRROR_BASE / "packages").rglob("black-*-win_amd64.whl"))
    if not wheels:
        print(f"{EOP} No Windows wheels for black after mirroring")
        return 95
    excluded = wheels + [wheel.with_suffix(".whl.metadata") for wheel in wheels]

    cp = ConfigParser()
    cp.read(conf)
    cp["plugins"]["enabled"] += "\nexclude_platform"
    cp["blocklist"] = {"platforms": "windows"}
    verify_conf = MIRROR_ROOT / "verify.conf"
    with verify_conf.open("w") as fp:
        cp.write(fp)

    cmds = (str(BANDERSNATCH_EXE), "--config", str(verify_conf), "verify", "--delete")
    returncode, preview = _run_logged((*cmds, "--dry-run"), False)
    if returncode or "No files would be downloaded" not in preview:
        print(f"{EOP} Expected a successful verify preview with no downloads")
        return 96
    for path in excluded:
        # Match the space after the path so the .metadata line can't match the wheel.
        if f"{path} " not in preview or not path.is_file():
            print(f"{EOP} Expected verify --dry-run to list and keep {path}")
            return 97

    kept = (A_BLACK_WHL, A_BLACK_WHL_METADATA)
    for path in kept:
        if str(path) in preview or not path.is_file():
            print(f"{EOP} Unexpected macOS file in the deletion preview: {path}")
            return 98

    returncode, _ = _run_logged(cmds, False)
    if returncode:
        return 99
    for path in excluded:
        if path.exists():
            print(f"{EOP} verify --delete kept excluded file {path}")
            return 100
    for path in kept:
        if not path.is_file():
            print(f"{EOP} verify --delete removed macOS file {path}")
            return 101
    return 0


def check_resolver_ci(conf: Path, suppress_errors: bool = False) -> int:  # noqa: C901
    """Mirror the allowlist and check that its dependencies came with it."""
    print("Starting CI bandersnatch mirror ...")
    cmds = (str(BANDERSNATCH_EXE), "--config", str(conf), "--debug", "mirror")
    returncode, output = _run_logged(cmds, suppress_errors)
    if suppress_errors:
        return 0
    if returncode:
        return 81

    for name, version in RESOLVER_EXPLICIT.items():
        index = _simple_json(name)
        if not index.exists():
            print(f"{EOP} Explicit allowlist package {name} not mirrored @ {index}")
            return 82
        with index.open() as fp:
            versions = json.load(fp)["versions"]
        if versions != [version]:
            print(f"{EOP} {name}: mirrored {versions}, expected only {version}")
            return 83

    for name in RESOLVER_DEPS:
        index = _simple_json(name)
        if not index.exists():
            print(f"{EOP} Resolved dependency {name} not mirrored @ {index}")
            return 84
        with index.open() as fp:
            simple = json.load(fp)
        # Pinned: at most one version per resolved python version
        if not 1 <= len(simple["versions"]) <= 3 or not simple["files"]:
            print(
                f"{EOP} {name}: expected 1-3 pinned versions with files, got "
                f"{simple['versions']}"
            )
            return 85
        # INFO logging must say which packages came from resolution, and why
        if f"Resolved dependency '{name}'" not in output:
            print(f"{EOP} No INFO log line for resolved dependency {name}")
            return 86

    for expected in (
        "Allowlisted explicitly in [allowlist] packages (4): acmplus, black, httpx, pyaib",
        "'pyaib' has no usable wheels",
        "required by httpx -> httpcore -> h11",
    ):
        if expected not in output:
            print(f"{EOP} Expected {expected!r} in the bandersnatch log")
            return 87

    if not RESOLVER_OUTPUT.exists() or "h11==" not in RESOLVER_OUTPUT.read_text():
        print(f"{EOP} resolver_output_file {RESOLVER_OUTPUT} missing or incomplete")
        return 88

    if not RESOLVER_CACHE.exists():
        print(f"{EOP} No resolver cache written @ {RESOLVER_CACHE}")
        return 89

    # A second run within resolver_cache_ttl must reuse the cached resolution
    # rather than fetch dependency metadata again
    cache_mtime = RESOLVER_CACHE.stat().st_mtime_ns
    print("Running bandersnatch mirror again to check the resolver cache ...")
    returncode, output = _run_logged(cmds, suppress_errors)
    if returncode:
        return 90
    if (
        RESOLVER_CACHE.stat().st_mtime_ns != cache_mtime
        or "Using cached dependency resolution" not in output
    ):
        print(f"{EOP} Second run did not use the resolver cache {RESOLVER_CACHE}")
        return 91

    # Newly allowlisted packages and their dependencies must reach a mirror
    # that is already synced, though they didn't change upstream since
    cp = ConfigParser()
    cp.read(str(conf))
    cp["allowlist"]["packages"] += f"\n{RESOLVER_NEW}"
    with conf.open("w") as fp:
        cp.write(fp)
    print(f"Running bandersnatch mirror again with {RESOLVER_NEW} added ...")
    returncode, output = _run_logged(cmds, suppress_errors)
    if returncode:
        return 92
    for name in (RESOLVER_NEW.partition("==")[0], RESOLVER_NEW_DEP):
        if not _simple_json(name).exists():
            print(f"{EOP} {name} was not added to the existing mirror")
            return 93
    if "Syncing based on changelog." not in output:
        print(f"{EOP} Expected an incremental sync")
        return 94

    print("Recursive dependency resolution checks passed")
    return 0


def platform_config(ci_config: Path) -> Path:
    """Ensure the CI_CONFIG is correct for the platform we're running on"""
    platform_ci_conf = MIRROR_ROOT / ci_config.name
    cp = ConfigParser()
    cp.read(str(ci_config))
    print(f"Setting CI directory={MIRROR_ROOT} in {platform_ci_conf}")
    cp["mirror"]["directory"] = str(MIRROR_ROOT)
    cp["allowlist"]["resolver_output_file"] = str(RESOLVER_OUTPUT)

    with platform_ci_conf.open("w") as pccfp:
        cp.write(pccfp)

    return platform_ci_conf


def main() -> int:
    if "TOXENV" not in environ:
        print("No TOXENV set. Exiting!")
        return 1

    # GitHub Actions does not have a nice way to ignore failures
    # like TravisCI has. So will start with ignoring all 3.10-dev failures
    # and maybe remove this once we get everything to pass
    suppress_errors = bool(environ.get("SUPPRESS_ERRORS", False))

    if environ["TOXENV"] != "INTEGRATION":
        returncode = run((str(TOX_EXE),)).returncode
        if not suppress_errors:
            return returncode
        return 0
    else:
        ci_config = Path("src/bandersnatch/tests/ci.conf")
        print("Running Integration tests due to TOXENV set to INTEGRATION")
        MIRROR_ROOT.mkdir(exist_ok=True)
        return do_ci(platform_config(ci_config), suppress_errors)


if __name__ == "__main__":
    exit(main())
