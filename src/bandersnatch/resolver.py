"""
Recursive dependency resolution for the allowlist filter plugins.

With ``resolve_dependencies = true`` in ``[allowlist]``, the allowlist plugins
expand their explicit allowlist with every transitive dependency of the listed
packages, so the mirror can install what it carries. See issue #2441.

bandersnatch does not resolve dependencies itself. It hands the work to an
existing resolver behind the small ``Resolver`` protocol. The only backend is
uv. bandersnatch runs the uv CLI (``uv pip compile``) as a subprocess, because
uv has no Python API. The ``uv`` wheel, installed by the ``resolver`` extra,
only ships the binary.

Resolution runs once, when the plugins initialize, outside the sync fast path.
Its result is cached on disk and reused until ``resolver_cache_ttl`` expires
(a day by default) or its inputs change, so a sync does not refresh dependency
metadata every run.
"""

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from configparser import ConfigParser
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from .config.exceptions import ConfigError
from .config.proxy import proxy_address_from_env
from .master import FIVE_HOURS_FLOAT
from .requirements import names_whole_project, parse_requirement, requirement_lines

logger = logging.getLogger("bandersnatch")

SECTION = "allowlist"
# Oldest uv tested against PyPI with the full flag set in `UvResolver._command`
# and the sdist-only retry. 0.6.13 is the first `uv pip compile` that honours
# --no-config (older ones warn it "has no effect"), and from 0.5.31 the
# --no-build error carries the "Wheels are required for `pkg`" hint. Keep it in
# step with the `resolver` extra in setup.cfg and the docs.
MIN_UV_VERSION = Version("0.7.0")
INSTALL_HINT = 'pip install "bandersnatch[resolver]"'
UNIVERSAL = "universal"
DEFAULT_PYTHON_VERSION = f"{sys.version_info.major}.{sys.version_info.minor}"
# A day, so a sync doesn't re-fetch dependency metadata every run
DEFAULT_CACHE_TTL = 86_400
CACHE_FILENAME = "allowlist-resolved.json"
CACHE_FORMAT = 1
# A marker that is never true. Overriding a requirement with it removes the
# package from the resolution, which is how a package with no wheels is skipped.
NEVER_MARKER = 'python_version < "0"'
# Upper bound on retries that each drop one sdist-only package
MAX_SDIST_ONLY_SKIPS = 100
# The same range BandersnatchMirror allows for [mirror] workers
MAX_WORKERS = 10

_UV_VERSION_RE = re.compile(r"^uv (\S+)")
_NAME = r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?"
# uv explains a `--no-build` failure two ways. Match the hint first, as it
# names the package on its own.
_NO_WHEELS_RES = (
    re.compile(rf"Wheels are required for `({_NAME})`"),
    re.compile(
        rf"(?:all versions of )?({_NAME})(?:[<>=!~]\S*)? (?:has|have) no usable wheels"
    ),
)
# How uv starts its report when the requirements can't all be met at once
_CONFLICT = "No solution found"
_URL_CREDENTIALS_RE = re.compile(r"(://)[^/\s]+@")
_PROXY_VARIABLES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")
# The uv settings taken from our own environment: how uv connects and caches.
# uv reads UV_* even with --no-config, and most of them (extra indexes,
# UV_EXCLUDE_NEWER, UV_PRERELEASE, UV_CONSTRAINT...) change the resolution
# without the resolver cache noticing, so all others are dropped.
_UV_VARIABLES = frozenset({
    "UV_CACHE_DIR",
    "UV_CREDENTIALS_DIR",
    "UV_HTTP_CONNECT_TIMEOUT",
    "UV_HTTP_RETRIES",
    "UV_HTTP_TIMEOUT",
    "UV_INSECURE_HOST",
    "UV_KEYRING_PROVIDER",
    "UV_NATIVE_TLS",
    "UV_NO_CACHE",
    "UV_REQUEST_TIMEOUT",
    "UV_SYSTEM_CERTS",
})


def _redact(text: str) -> str:
    """Hide the credentials of any URL in text, so they stay out of the logs."""
    return _URL_CREDENTIALS_RE.sub(r"\1***@", text)


class ResolverError(Exception):
    """Dependency resolution failed. The sync stops rather than mirror an
    allowlist whose packages cannot install."""


class ResolverConflict(ResolverError):
    """The requirements can't all be installed together. Splitting them up may
    still resolve them, see `_resolve_groups`."""


@dataclass(frozen=True)
class ResolvedDep:
    """One package in a resolution.

    ``version`` is None when it could not be resolved (sdist only, see
    ``ResolutionResult.sdist_only``). ``required_by`` names its direct
    dependents, and is empty for an explicit (root) requirement.
    """

    name: str
    version: str | None
    required_by: tuple[str, ...] = ()


@dataclass
class ResolutionResult:
    deps: list[ResolvedDep] = field(default_factory=list)
    # Packages left out of the resolution for at least one python version or
    # platform, because they have no wheel for it (`--no-build`). They are
    # still allowlisted, but their dependencies there are not resolved. One
    # that has wheels for another python version is in deps too.
    sdist_only: list[str] = field(default_factory=list)


class Resolver(Protocol):
    """What a resolver backend provides. To add one, implement this and
    register a factory for it in `_BACKENDS`. Caching, splitting up conflicting
    requirements, logging and the allowlist plugins don't depend on the
    backend."""

    def resolve(
        self,
        requirements: Sequence[Requirement],
        python_versions: Sequence[str],
        platforms: Sequence[str] | None,
    ) -> ResolutionResult:
        """Resolve requirements for every python version, and every platform
        in platforms (None means universal: all platforms and markers).

        Raises ResolverConflict when the requirements can't be met together,
        and ResolverError for any other failure."""
        ...


@dataclass(frozen=True)
class ResolverSettings:
    backend: str
    python_versions: tuple[str, ...]
    # None means universal resolution
    platforms: tuple[str, ...] | None
    pin_versions: bool
    index_url: str
    uv_path: str | None
    output_file: Path | None
    cache_file: Path | None
    cache_ttl: int
    concurrency: int
    timeout: float
    proxy: str | None

    @classmethod
    def from_config(cls, config: ConfigParser) -> "ResolverSettings | None":
        """Read the resolver options, or None when resolution is off."""
        if not config.has_section(SECTION):
            return None
        try:
            enabled = config.getboolean(SECTION, "resolve_dependencies", fallback=False)
        except ValueError as e:
            raise ConfigError(f"[{SECTION}] resolve_dependencies: {e}") from e
        if not enabled:
            return None

        def opt(name: str, default: str = "") -> str:
            return config.get(SECTION, name, fallback=default).strip()

        backend = opt("resolver", "uv").lower()
        if backend not in _BACKENDS:
            raise ConfigError(
                f"[{SECTION}] resolver = {backend} is not supported. "
                f"Supported: {', '.join(_BACKENDS)}"
            )

        python_versions = tuple(_lines(opt("resolver_python_versions"))) or (
            DEFAULT_PYTHON_VERSION,
        )
        for py in python_versions:
            try:
                Version(py)
            except InvalidVersion:
                raise ConfigError(
                    f"[{SECTION}] resolver_python_versions: {py!r} is not a "
                    "python version (for example 3.12)"
                ) from None

        platform_lines = _lines(opt("resolver_platforms", UNIVERSAL))
        if not platform_lines or platform_lines == [UNIVERSAL]:
            platforms = None
        elif UNIVERSAL in platform_lines:
            raise ConfigError(
                f"[{SECTION}] resolver_platforms: {UNIVERSAL!r} can't be "
                "combined with named platforms"
            )
        else:
            platforms = tuple(platform_lines)

        try:
            pin_versions = config.getboolean(
                SECTION, "resolver_pin_versions", fallback=False
            )
            cache_ttl = config.getint(
                SECTION, "resolver_cache_ttl", fallback=DEFAULT_CACHE_TTL
            )
        except ValueError as e:
            raise ConfigError(f"[{SECTION}] {e}") from e
        if cache_ttl < 0:
            raise ConfigError(f"[{SECTION}] resolver_cache_ttl must be >= 0")

        master = config.get("mirror", "master", fallback="https://pypi.org")
        index_url = opt("resolver_index_url") or f"{master.rstrip('/')}/simple"

        try:
            workers = config.getint("mirror", "workers", fallback=3)
            # Like Master: unset (or 0) means five hours
            timeout = (
                config.getfloat("mirror", "global-timeout", fallback=None)
                or FIVE_HOURS_FLOAT
            )
        except ValueError as e:
            raise ConfigError(f"[mirror] {e}") from e
        if not 1 <= workers <= MAX_WORKERS:
            raise ConfigError(
                f"[mirror] workers = {workers}: dependency resolution needs "
                f"1 - {MAX_WORKERS} workers"
            )

        output_file = opt("resolver_output_file")
        cache_file = opt("resolver_cache_file")
        return cls(
            backend=backend,
            python_versions=python_versions,
            platforms=platforms,
            pin_versions=pin_versions,
            index_url=index_url,
            uv_path=opt("resolver_uv_path") or None,
            output_file=Path(output_file) if output_file else None,
            cache_file=(
                Path(cache_file) if cache_file else _default_cache_file(config)
            ),
            cache_ttl=cache_ttl,
            # How many metadata requests uv makes at once: the same
            # parallelism as the sync itself.
            concurrency=workers,
            timeout=timeout,
            # The proxy the sync uses, found the same way as in Master
            proxy=(
                config.get("mirror", "proxy", fallback=None) or proxy_address_from_env()
            ),
        )

    def describe_targets(self) -> str:
        platforms = ", ".join(self.platforms) if self.platforms else UNIVERSAL
        return f"python {', '.join(self.python_versions)} [{platforms}]"

    def cache_key(self, groups: Sequence[Sequence[Requirement]]) -> str:
        # Everything that changes the resolution. Pinning doesn't: it's
        # applied to the result afterwards.
        material = json.dumps(
            {
                "requirements": sorted(sorted(str(r) for r in g) for g in groups),
                "backend": self.backend,
                "python_versions": list(self.python_versions),
                "platforms": list(self.platforms or ()),
                "index_url": self.index_url,
            },
            sort_keys=True,
        )
        return hashlib.sha256(material.encode()).hexdigest()


def _lines(value: str) -> list[str]:
    out = []
    for line in value.splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            out.append(line)
    return out


def _default_cache_file(config: ConfigParser) -> Path | None:
    """Keep the cache next to the mirror's own state files (`status`,
    `todo`) on a filesystem mirror. Other storage backends need a local
    `resolver_cache_file`, else nothing is cached between runs."""
    backend = config.get("mirror", "storage-backend", fallback="filesystem")
    directory = config.get("mirror", "directory", fallback="")
    if backend == "filesystem" and directory:
        return Path(directory) / CACHE_FILENAME
    return None


# --- uv discovery ---


def find_uv(uv_path: str | None = None) -> tuple[Path, Version]:
    """Find a usable uv binary or raise ConfigError.

    Looks at ``resolver_uv_path`` when set, else the ``uv`` package in this
    environment, else ``uv`` on PATH. The binary must run and be at least
    MIN_UV_VERSION. There is no fallback to the unexpanded allowlist: that
    would give a mirror that looks fine but can't install its own packages.
    """
    looked_in: list[str] = []
    candidate: str | None = None
    if uv_path:
        looked_in.append(f"resolver_uv_path ({uv_path})")
        candidate = uv_path
    else:
        looked_in.append("uv package")
        try:
            import uv  # type: ignore[import-not-found,unused-ignore]

            candidate = uv.find_uv_bin()
            logger.debug(f"Found uv from the uv package: {candidate}")
        except (ImportError, FileNotFoundError) as e:
            logger.debug(f"No uv from the uv package: {e!r}")
        if not candidate:
            looked_in.append("PATH")
            candidate = shutil.which("uv")
            if candidate:
                logger.debug(f"Found uv on PATH: {candidate}")

    prefix = f"[{SECTION}] resolve_dependencies = true requires uv >= {MIN_UV_VERSION}"
    if not candidate:
        raise ConfigError(
            f"{prefix}, but no usable uv was found in this bandersnatch "
            f"environment (looked in: {', '.join(looked_in)}). "
            f"Install it with: {INSTALL_HINT}"
        )

    uv_bin = Path(candidate)
    try:
        proc = subprocess.run(
            [str(uv_bin), "--version"],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as e:
        raise ConfigError(
            f"{prefix}, but {uv_bin} won't execute ({e}). Install it with: "
            f"{INSTALL_HINT}"
        ) from e
    match = _UV_VERSION_RE.match(proc.stdout.strip())
    version: Version | None = None
    if proc.returncode == 0 and match:
        try:
            version = Version(match.group(1))
        except InvalidVersion:
            pass
    if version is None:
        raise ConfigError(
            f"{prefix}, but `{uv_bin} --version` failed "
            f"(exit {proc.returncode}): {(proc.stdout + proc.stderr).strip()!r}"
        )
    if version < MIN_UV_VERSION:
        raise ConfigError(
            f"{prefix}, but found uv {version} at {uv_bin}. Upgrade it with: "
            f"{INSTALL_HINT}"
        )
    return uv_bin, version


# --- uv backend ---


class UvResolver:
    """Resolver backed by `uv pip compile`."""

    def __init__(
        self,
        uv_bin: Path,
        index_url: str,
        concurrency: int = 3,
        timeout: float = 1800,
        proxy: str | None = None,
    ) -> None:
        self.uv_bin = uv_bin
        self.index_url = index_url
        self.concurrency = concurrency
        self.timeout = timeout
        self.proxy = proxy

    def resolve(
        self,
        requirements: Sequence[Requirement],
        python_versions: Sequence[str],
        platforms: Sequence[str] | None,
    ) -> ResolutionResult:
        versions: dict[str, set[str]] = {}
        parents: dict[str, set[str]] = {}
        sdist_only: set[str] = set()
        for python_version in python_versions:
            for platform in platforms or (None,):
                # Each target finds its own packages without wheels: one may
                # have wheels for python 3.12 and none yet for 3.14.
                stdout, skipped = self._compile(requirements, python_version, platform)
                sdist_only |= skipped
                for name, version, via in parse_uv_output(stdout):
                    versions.setdefault(name, set()).add(version)
                    parents.setdefault(name, set()).update(via)

        deps = [
            ResolvedDep(name, version, tuple(sorted(parents[name])))
            for name in sorted(versions)
            for version in sorted(versions[name], key=_version_key)
        ]
        return ResolutionResult(deps=deps, sdist_only=sorted(sdist_only))

    def _command(
        self, python_version: str, platform: str | None, overrides: Path | None
    ) -> list[str]:
        cmd = [
            str(self.uv_bin),
            "pip",
            "compile",
            "-",  # requirements come in on stdin
            "--python-version",
            python_version,
            "--no-header",
            "--annotate",
            "--annotation-style",
            "line",
            # Never run a package's build backend to read its metadata
            "--no-build",
            # Ignore any uv.toml/pyproject.toml around the mirror host
            "--no-config",
            # Run with this interpreter. Never download one.
            "--python",
            sys.executable,
            "--no-python-downloads",
        ]
        cmd += ["--python-platform", platform] if platform else ["--universal"]
        if overrides:
            cmd += ["--override", str(overrides)]
        return cmd

    def _environment(self) -> dict[str, str]:
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.upper().startswith("UV_") or k.upper() in _UV_VARIABLES
        }
        # Not an argument, as it may hold credentials: other users can see the
        # command line, and a TimeoutExpired traceback prints it
        env["UV_INDEX_URL"] = self.index_url
        if self.proxy:
            # Drop lowercase spellings too: they would win over ours
            env = {k: v for k, v in env.items() if k.upper() not in _PROXY_VARIABLES}
            env.update(dict.fromkeys(_PROXY_VARIABLES, self.proxy))
        env["UV_CONCURRENT_DOWNLOADS"] = str(self.concurrency)
        env["UV_NO_PROGRESS"] = "1"
        return env

    def _compile(
        self,
        requirements: Sequence[Requirement],
        python_version: str,
        platform: str | None,
    ) -> tuple[str, set[str]]:
        """Run one `uv pip compile` and return its stdout and the packages
        skipped for having no wheels.

        Under --no-build uv can't read metadata from a package that has only
        an sdist, and fails the whole resolution. When that happens, drop that
        package with an override and retry, so one old sdist-only package
        doesn't block resolving everything else.
        """
        stdin = "".join(f"{r}\n" for r in sorted(requirements, key=str))
        env = self._environment()
        skipped: set[str] = set()
        target = f"python {python_version} [{platform or UNIVERSAL}]"
        with tempfile.TemporaryDirectory(prefix="bandersnatch-uv-") as tmp:
            overrides_file = Path(tmp) / "overrides.txt"
            for _ in range(MAX_SDIST_ONLY_SKIPS + 1):
                overrides = None
                if skipped:
                    overrides_file.write_text(
                        "".join(f"{n} ; {NEVER_MARKER}\n" for n in sorted(skipped))
                    )
                    overrides = overrides_file
                cmd = self._command(python_version, platform, overrides)
                logger.debug(
                    f"Resolving for {target}: UV_CONCURRENT_DOWNLOADS="
                    f"{self.concurrency} UV_INDEX_URL={_redact(self.index_url)} "
                    f"{' '.join(cmd)}"
                )
                logger.debug(f"Resolver input for {target}:\n{_redact(stdin.rstrip())}")
                start = time.monotonic()
                try:
                    proc = subprocess.run(
                        cmd,
                        input=stdin,
                        capture_output=True,
                        # uv writes UTF-8, whatever the locale says
                        encoding="utf-8",
                        errors="replace",
                        env=env,
                        timeout=self.timeout,
                    )
                except subprocess.TimeoutExpired as e:
                    raise ResolverError(
                        f"uv took longer than {self.timeout:.0f}s "
                        f"(global-timeout) to resolve for {target}"
                    ) from e
                except OSError as e:
                    raise ResolverError(f"Could not run uv ({e})") from e
                logger.debug(
                    f"uv exited {proc.returncode} in "
                    f"{time.monotonic() - start:.2f}s for {target}"
                )
                if proc.stdout:
                    logger.debug(f"uv stdout:\n{_redact(proc.stdout.rstrip())}")
                if proc.stderr:
                    logger.debug(f"uv stderr:\n{_redact(proc.stderr.rstrip())}")
                if proc.returncode == 0:
                    return proc.stdout, skipped

                no_wheels = _find_no_wheels(proc.stderr)
                if no_wheels is None or no_wheels in skipped:
                    error = (
                        ResolverConflict if _CONFLICT in proc.stderr else ResolverError
                    )
                    raise error(
                        f"uv could not resolve the allowlist for {target}:\n"
                        f"{_redact(proc.stderr.strip())}"
                    )
                logger.debug(f"{no_wheels!r} has no usable wheels for {target}")
                skipped.add(no_wheels)
        raise ResolverError(
            f"Gave up after skipping {MAX_SDIST_ONLY_SKIPS} sdist-only packages "
            f"for {target}"
        )


def _uv_backend(settings: ResolverSettings) -> Resolver:
    uv_bin, uv_version = find_uv(settings.uv_path)
    logger.debug(f"Using uv {uv_version} at {uv_bin}")
    return UvResolver(
        uv_bin,
        settings.index_url,
        settings.concurrency,
        settings.timeout,
        settings.proxy,
    )


# The values of `resolver`. A factory raises ConfigError when its backend can't
# run. It is called even when the cache is fresh.
_BACKENDS: Mapping[str, Callable[[ResolverSettings], Resolver]] = {"uv": _uv_backend}


def _find_no_wheels(stderr: str) -> str | None:
    for regex in _NO_WHEELS_RES:
        if match := regex.search(stderr):
            return str(canonicalize_name(str(match.group(1))))
    return None


def _version_key(version: str) -> tuple[int, Version | str]:
    try:
        return (0, Version(version))
    except InvalidVersion:
        return (1, version)


def parse_uv_output(stdout: str) -> list[tuple[str, str, set[str]]]:
    """Parse `uv pip compile --annotation-style line` output into
    (name, version, direct dependents) tuples, for example::

        anyio==4.16.0             # via httpx
        httpx==0.28.1
        tomli==2.5.0 ; python_full_version < '3.11'  # via black
    """
    parsed = []
    for raw in stdout.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        spec, _, comment = line.partition("#")
        try:
            req = Requirement(spec.strip())
        except InvalidRequirement as e:
            raise ResolverError(f"Unexpected line in uv output: {raw!r}") from e
        pins = [s for s in req.specifier if s.operator in ("==", "===")]
        if len(pins) != 1:
            raise ResolverError(f"Unpinned requirement in uv output: {raw!r}")
        via: set[str] = set()
        comment = comment.strip()
        if comment.startswith("via"):
            for entry in comment.removeprefix("via").split(","):
                entry = entry.strip()
                # `-r file` / `-c file` mean "listed in the input": a root
                if entry and not entry.startswith("-"):
                    via.add(canonicalize_name(entry))
        parsed.append((canonicalize_name(req.name), pins[0].version, via))
    return parsed


# --- Allowlists that can't be installed together ---


def _split_groups(
    groups: Sequence[Sequence[Requirement]],
) -> list[Sequence[Requirement]]:
    """Split requirements that conflict into parts to resolve on their own.

    Several requirements files split into one part per file. One file (or
    `packages`) splits when it lists a package more than once: each of those
    entries becomes a part, and the packages listed once stay together.
    """
    if len(groups) > 1:
        return list(groups)
    by_name: dict[str, list[Requirement]] = {}
    for req in groups[0]:
        by_name.setdefault(canonicalize_name(req.name), []).append(req)
    parts: list[Sequence[Requirement]] = [
        [req] for reqs in by_name.values() if len(reqs) > 1 for req in reqs
    ]
    once = [reqs[0] for reqs in by_name.values() if len(reqs) == 1]
    return [once, *parts] if once else parts


def _resolve_groups(
    resolver: Resolver,
    groups: Sequence[Sequence[Requirement]],
    settings: ResolverSettings,
) -> ResolutionResult:
    """Resolve all the requirements together, or in parts if they conflict.

    An allowlist is not one environment: `idna==3.9` and `idna==3.10` in it
    mean "mirror both". A conflict that is left after splitting, between
    different packages of one list, is an error.
    """
    together = sorted({req for group in groups for req in group}, key=str)
    try:
        return resolver.resolve(together, settings.python_versions, settings.platforms)
    except ResolverConflict as e:
        parts = _split_groups(groups)
        if len(parts) < 2:
            raise
        logger.info(
            "The allowlist can't be resolved as a whole, because some entries "
            f"conflict. Resolving it in {len(parts)} parts"
        )
        logger.debug(f"The conflict: {e}")
    results = [_resolve_groups(resolver, [part], settings) for part in parts]
    required_by: dict[tuple[str, str | None], set[str]] = {}
    for dep in (dep for result in results for dep in result.deps):
        required_by.setdefault((dep.name, dep.version), set()).update(dep.required_by)
    return ResolutionResult(
        deps=[
            ResolvedDep(name, version, tuple(sorted(parents)))
            for (name, version), parents in sorted(
                required_by.items(),
                key=lambda item: (item[0][0], _version_key(item[0][1] or "")),
            )
        ],
        sdist_only=sorted({name for result in results for name in result.sdist_only}),
    )


# --- Expanding the allowlist ---


@dataclass(frozen=True)
class AddedDep:
    name: str
    # Empty when unresolved (sdist only)
    versions: tuple[str, ...]
    # Shortest chain from an explicit package, ending with this package
    chain: tuple[str, ...]
    # No wheels for at least one python version or platform. With versions, it
    # did resolve for another one.
    sdist_only: bool = False

    @property
    def chain_text(self) -> str:
        return " -> ".join(self.chain) if self.chain else "(unknown)"


@dataclass(frozen=True)
class AllowlistExpansion:
    """An explicit allowlist and the dependencies resolution added to it."""

    roots: tuple[Requirement, ...]
    added: tuple[AddedDep, ...]
    pin_versions: bool
    # Versions of explicit packages that their own specifiers exclude, but
    # another entry needs: `app==1` needs `shared==2`, and `shared==1` is
    # listed in another requirements file.
    extra_versions: tuple[AddedDep, ...] = ()

    @property
    def explicit(self) -> frozenset[str]:
        return frozenset(canonicalize_name(r.name) for r in self.roots)

    @property
    def added_names(self) -> set[str]:
        return {dep.name for dep in self.added}

    def requirements(self) -> list[Requirement]:
        """Release-filter requirements for the added dependencies: pinned to
        the resolved versions with resolver_pin_versions, else name only (all
        versions). One that didn't resolve everywhere is never pinned, as the
        version needed there is unknown. extra_versions are always pinned, to
        widen an explicit entry no more than needed."""
        reqs = [
            Requirement(f"{dep.name}=={v}")
            for dep in self.extra_versions
            for v in dep.versions
        ]
        for dep in self.added:
            if self.pin_versions and dep.versions and not dep.sdist_only:
                reqs += [Requirement(f"{dep.name}=={v}") for v in dep.versions]
            else:
                reqs.append(Requirement(dep.name))
        return reqs


def build_expansion(
    roots: Sequence[Requirement],
    result: ResolutionResult,
    pin_versions: bool,
) -> AllowlistExpansion:
    explicit = frozenset(canonicalize_name(r.name) for r in roots)
    versions: dict[str, list[str]] = {}
    parents: dict[str, set[str]] = {}
    for dep in result.deps:
        versions.setdefault(dep.name, [])
        if dep.version and dep.version not in versions[dep.name]:
            versions[dep.name].append(dep.version)
        parents.setdefault(dep.name, set()).update(dep.required_by)

    # Breadth-first from the explicit packages, so each dependency gets the
    # shortest chain that pulls it in. Sorted for stable logs.
    children: dict[str, set[str]] = {}
    for child, ps in parents.items():
        for p in ps:
            children.setdefault(p, set()).add(child)
    chains: dict[str, tuple[str, ...]] = {r: (r,) for r in sorted(explicit)}
    queue = deque(sorted(explicit))
    while queue:
        node = queue.popleft()
        for child in sorted(children.get(node, ())):
            if child not in chains:
                chains[child] = chains[node] + (child,)
                queue.append(child)

    added = [
        AddedDep(
            name,
            tuple(versions[name]),
            chains.get(name, ()),
            sdist_only=name in result.sdist_only,
        )
        for name in sorted(versions)
        if name not in explicit
    ]
    added += [
        AddedDep(name, (), (), sdist_only=True)
        for name in result.sdist_only
        if name not in explicit and name not in versions
    ]
    added.sort(key=lambda d: d.name)

    specifiers: dict[str, list[SpecifierSet]] = {}
    for root in roots:
        specifiers.setdefault(canonicalize_name(root.name), []).append(root.specifier)
    extra_versions = [
        AddedDep(dep.name, (dep.version,), chains.get(parent, (parent,)) + (dep.name,))
        for dep in result.deps
        if dep.version and dep.name in explicit
        # The same check as the release filter plugins
        if not any(
            s.contains(dep.version, prereleases=True) for s in specifiers[dep.name]
        )
        for parent in dep.required_by[:1]
    ]
    return AllowlistExpansion(
        tuple(sorted(set(roots), key=str)),
        tuple(added),
        pin_versions,
        tuple(extra_versions),
    )


# Resolutions already done in this process, by cache key. The project and
# release plugins resolve the same allowlist, and `verify` loads the filters
# once per package: resolve and log once. The memo holds the resolution, not
# the expansion, so options applied afterwards (pinning, the output file) are
# honoured on every call.
_RESOLVED: dict[str, ResolutionResult] = {}
# What each resolver_output_file holds: every allowlist resolved this run
_OUTPUTS: dict[Path, dict[str, AllowlistExpansion]] = {}
# Set while a `--dry-run` command loads its filters: resolve in memory only
_DRY_RUN = False


def clear_memo() -> None:
    _RESOLVED.clear()
    _OUTPUTS.clear()


@contextmanager
def dry_run() -> Iterator[None]:
    """Resolve without writing the resolver cache or resolver_output_file,
    for `mirror --dry-run` and `verify --dry-run`. A preview reads a fresh
    cache but leaves no files behind."""
    global _DRY_RUN
    previous, _DRY_RUN = _DRY_RUN, True
    try:
        yield
    finally:
        _DRY_RUN = previous


def expand_allowlist(
    config: ConfigParser,
    roots: Iterable[Requirement],
    source: str,
    resolver: Resolver | None = None,
    groups: Iterable[Iterable[Requirement]] | None = None,
) -> AllowlistExpansion | None:
    """Resolve the dependencies of roots, or return None when
    resolve_dependencies is off.

    source names the allowlist for the logs, for example
    "[allowlist] packages". resolver replaces the configured backend in tests.
    groups are the same roots by requirements file: if the files conflict with
    each other, each is resolved on its own.
    """
    settings = ResolverSettings.from_config(config)
    if settings is None:
        return None
    roots = sorted(set(roots), key=str)
    if not roots:
        logger.info(
            f"Recursive allowlist resolution: {source} is empty, nothing " "to resolve"
        )
        return None

    grouped = [sorted(set(group), key=str) for group in groups or [roots]]
    grouped = [group for group in grouped if group]
    key = settings.cache_key(grouped)
    result = _RESOLVED.get(key)
    if result is not None:
        logger.debug(f"Reusing this run's dependency resolution for {source}")
        expansion = build_expansion(roots, result, settings.pin_versions)
        # `verify` gets here for every package: say it's a dry run only once
        if not _DRY_RUN:
            _record_output(settings, expansion, source)
        return expansion

    # Fail fast on a missing or old uv even when the cache is fresh, so a
    # broken install is caught on the first run, not on the next refresh.
    if resolver is None:
        resolver = _BACKENDS[settings.backend](settings)

    result = _read_cache(settings, key, source)
    if result is None:
        logger.info(
            f"Resolving dependencies of {len(roots)} packages from {source} "
            f"for {settings.describe_targets()} via "
            f"{_redact(settings.index_url)}"
        )
        start = time.monotonic()
        result = _resolve_groups(resolver, grouped, settings)
        logger.debug(
            f"Dependency resolution for {source} took "
            f"{time.monotonic() - start:.2f}s"
        )
        if _DRY_RUN:
            logger.info("Dry run: not writing the resolver cache")
        else:
            _write_cache(settings, key, result)

    expansion = build_expansion(roots, result, settings.pin_versions)
    _log_expansion(config, settings, expansion, source)
    _warn_no_wheels(result)
    _record_output(settings, expansion, source)
    _RESOLVED[key] = result
    return expansion


def _record_output(
    settings: ResolverSettings, expansion: AllowlistExpansion, source: str
) -> None:
    if not settings.output_file:
        return
    if _DRY_RUN:
        logger.info(f"Dry run: not writing resolver_output_file {settings.output_file}")
        return
    outputs = _OUTPUTS.setdefault(settings.output_file, {})
    if outputs.get(source) == expansion:
        return
    outputs[source] = expansion
    _write_output_file(settings.output_file, outputs)


def _read_cache(
    settings: ResolverSettings, key: str, source: str
) -> ResolutionResult | None:
    cache_file = settings.cache_file
    if cache_file is None:
        logger.debug(
            "No resolver cache file (set resolver_cache_file for non-"
            "filesystem storage). Resolving every run"
        )
        return None
    if settings.cache_ttl == 0:
        logger.debug("resolver_cache_ttl = 0: resolving every run")
        return None
    try:
        data = json.loads(cache_file.read_text())
        entry = data["entries"][key]
        if data.get("format") != CACHE_FORMAT:
            raise ValueError(f"cache format {data.get('format')}")
    except FileNotFoundError:
        logger.debug(f"No resolver cache at {cache_file} yet")
        return None
    except KeyError:
        logger.info(
            f"Resolving {source} again: its inputs changed since the cache at "
            f"{cache_file} was written"
        )
        return None
    except (OSError, ValueError, TypeError) as e:
        logger.warning(f"Ignoring unreadable resolver cache {cache_file}: {e}")
        return None

    try:
        resolved_at = entry["resolved_at"]
        if isinstance(resolved_at, bool) or not isinstance(resolved_at, (int, float)):
            raise TypeError(f"resolved_at is {resolved_at!r}")
        cached = ResolutionResult(
            deps=[
                ResolvedDep(
                    str(d["name"]),
                    None if d["version"] is None else str(d["version"]),
                    tuple(str(p) for p in d["required_by"]),
                )
                for d in entry["deps"]
            ],
            sdist_only=[str(n) for n in entry["sdist_only"]],
        )
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        logger.warning(
            f"Ignoring malformed resolver cache entry in {cache_file}: {e!r}"
        )
        return None

    age = time.time() - resolved_at
    if age < 0 or age >= settings.cache_ttl:
        logger.info(
            f"Resolving {source} again: the cached resolution is "
            f"{_duration(age)} old (resolver_cache_ttl = "
            f"{_duration(settings.cache_ttl)})"
        )
        return None
    logger.info(
        f"Using cached dependency resolution for {source} from {cache_file}, "
        f"{_duration(age)} old. It is refreshed after "
        f"{_duration(settings.cache_ttl)} (resolver_cache_ttl) or when the "
        "allowlist or resolver options change"
    )
    return cached


def _write_cache(
    settings: ResolverSettings, key: str, result: ResolutionResult
) -> None:
    cache_file = settings.cache_file
    if cache_file is None:
        return
    entries: object = {}
    try:
        data = json.loads(cache_file.read_text())
        if data.get("format") == CACHE_FORMAT:
            entries = data["entries"]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    if not isinstance(entries, dict):
        entries = {}
    # Drop entries past their TTL, and malformed ones, so stale allowlists
    # don't pile up
    now = time.time()
    ttl = max(settings.cache_ttl, 1)

    def fresh(entry: object) -> bool:
        if not isinstance(entry, dict):
            return False
        resolved_at = entry.get("resolved_at")
        return (
            isinstance(resolved_at, (int, float))
            and not isinstance(resolved_at, bool)
            and 0 <= now - resolved_at < ttl
        )

    entries = {k: v for k, v in entries.items() if fresh(v)}
    entries[key] = {
        "resolved_at": now,
        "deps": [
            {"name": d.name, "version": d.version, "required_by": list(d.required_by)}
            for d in result.deps
        ],
        "sdist_only": result.sdist_only,
    }
    try:
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache_file.with_name(f".{cache_file.name}.tmp")
        tmp.write_text(json.dumps({"format": CACHE_FORMAT, "entries": entries}))
        os.replace(tmp, cache_file)
        logger.debug(f"Wrote resolver cache {cache_file}")
    except OSError as e:
        logger.warning(f"Could not write resolver cache {cache_file}: {e}")


def _log_expansion(
    config: ConfigParser,
    settings: ResolverSettings,
    expansion: AllowlistExpansion,
    source: str,
) -> None:
    explicit = sorted(expansion.explicit)
    logger.info(
        f"Allowlisted explicitly in {source} ({len(explicit)}): "
        f"{', '.join(explicit)}"
    )
    for dep in expansion.extra_versions:
        logger.info(
            f"Version {dep.versions[0]} of {dep.name!r} also allowlisted: "
            f"required by {dep.chain_text}, but excluded by the explicit entries"
        )
    for dep in expansion.added:
        if not dep.versions:
            logger.info(
                f"Resolved dependency {dep.name!r} (version not resolved: no "
                f"wheels) added to allowlist, its own dependencies not resolved"
            )
            continue
        versions = ", ".join(dep.versions)
        logger.info(
            f"Resolved dependency {dep.name!r} ({versions}) added to "
            f"allowlist: required by {dep.chain_text}"
            + (
                ". Not pinned: it has no wheels for some targets"
                if settings.pin_versions and dep.sdist_only
                else ""
            )
        )
    total = len(explicit) + len(expansion.added)
    mode = (
        "pinned to the resolved versions"
        if settings.pin_versions
        else "all versions, subject to the other filters"
    )
    logger.info(
        f"Recursive allowlist resolution: {len(explicit)} explicit packages "
        f"expanded to {total} ({len(expansion.added)} added via dependencies, "
        f"{mode}) for {settings.describe_targets()}"
    )
    if expansion.added:
        logger.info(
            "Added via dependency resolution: "
            + ", ".join(d.name for d in expansion.added)
        )

    blocked = _blocklisted_names(config) & expansion.added_names
    for dep in expansion.added:
        if dep.name in blocked:
            logger.warning(
                f"Resolved dependency {dep.name!r} (required by "
                f"{dep.chain_text}) is in [blocklist] packages. The blocklist "
                "wins: it will NOT be mirrored, so packages that need it may "
                "not install from this mirror"
            )


def _warn_no_wheels(result: ResolutionResult) -> None:
    resolved = {dep.name for dep in result.deps}
    for name in result.sdist_only:
        where = "some" if name in resolved else "any"
        logger.warning(
            f"Dependency resolution: {name!r} has no usable wheels for {where} of "
            "the python versions and platforms resolved for, so bandersnatch "
            "can't read its dependencies there without building it (resolution "
            "runs with --no-build). It is still allowlisted. List its "
            "dependencies in the allowlist if you need them."
        )


def _blocklisted_names(config: ConfigParser) -> set[str]:
    """Project names the blocklist_project plugin would block."""
    enabled = config.get("plugins", "enabled", fallback="").split()
    if "all" not in enabled and "blocklist_project" not in enabled:
        return set()
    names = set()
    package_lines = config.get("blocklist", "packages", fallback="").splitlines()
    for line in requirement_lines(package_lines):
        try:
            requirement = parse_requirement(line)
        except InvalidRequirement:
            continue
        # Like the plugin: a line with a specifier is for blocklist_release
        if names_whole_project(requirement):
            names.add(requirement.name)
    return names


def _write_output_file(path: Path, expansions: dict[str, AllowlistExpansion]) -> None:
    lines = []
    for source, expansion in sorted(expansions.items()):
        lines += [
            f"# Allowlist after recursive dependency resolution of {source}",
            "# Explicit:",
            *(_redact(str(root)) for root in expansion.roots),
            "# Added via dependency resolution:",
        ]
        for dep in (*expansion.extra_versions, *expansion.added):
            if not dep.versions:
                lines.append(f"{dep.name}  # no wheels: version and deps not resolved")
            elif dep.sdist_only and expansion.pin_versions:
                lines.append(
                    f"{dep.name}  # no wheels for some targets, so not pinned. "
                    f"Resolved to {', '.join(dep.versions)} via {dep.chain_text}"
                )
            else:
                lines += [
                    f"{dep.name}=={v}  # via {dep.chain_text}" for v in dep.versions
                ]
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        logger.info(f"Wrote the resolved allowlist to {path}")
    except OSError as e:
        logger.warning(f"Could not write resolver_output_file {path}: {e}")


def _duration(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    hours, rest = divmod(seconds, 3600)
    return f"{hours}h{rest // 60:02d}m" if rest >= 60 else f"{hours}h"
