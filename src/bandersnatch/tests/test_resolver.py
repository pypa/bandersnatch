"""Tests for recursive allowlist dependency resolution (bandersnatch.resolver).

The uv subprocess is always mocked: no network, and no uv install needed. The
uv output below was captured from `uv pip compile --annotation-style line`.
"""

import json
import logging
import subprocess
import sys
import time
import traceback
from argparse import Namespace
from collections.abc import Iterator, Sequence
from configparser import ConfigParser
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from packaging.requirements import Requirement

import bandersnatch.filter
from bandersnatch import resolver
from bandersnatch.config.exceptions import ConfigError
from bandersnatch.configuration import Singleton
from bandersnatch.resolver import (
    MIN_UV_VERSION,
    ResolutionResult,
    ResolvedDep,
    ResolverConflict,
    ResolverError,
    ResolverSettings,
    UvResolver,
    build_expansion,
    expand_allowlist,
    find_uv,
    parse_uv_output,
)
from bandersnatch.tests.mock_config import mock_config
from bandersnatch.verify import load_package

# uv 0.14.0: printf 'httpx==0.28.1\n' | uv pip compile - --universal ...
UV_HTTPX_UNIVERSAL = """\
anyio==4.16.0             # via httpx
certifi==2026.11.20       # via httpcore, httpx
h11==0.16.0               # via httpcore
httpcore==1.0.9           # via httpx
httpx==0.28.1
idna==3.22                # via anyio, httpx
typing-extensions==4.16.0 ; python_full_version < '3.15'  # via anyio
"""

# uv 0.14.0, universal for python >= 3.10: a package forked by markers
UV_FORKED = """\
black==26.10.1 ; python_full_version < '3.11'
black==26.12.0 ; python_full_version >= '3.11'
click==8.5.1              # via black
platformdirs==4.12.4 ; python_full_version < '3.11'  # via black
platformdirs==4.16.0 ; python_full_version >= '3.11'  # via black
"""

# uv 0.14.0 stderr when --no-build meets a package with only an sdist
UV_NO_WHEELS_STDERR = """\
error: No solution found when resolving dependencies
  cause: Because all versions of pyaib have no usable wheels and you require \
pyaib, we can conclude that your requirements are unsatisfiable.

hint: Wheels are required for `pyaib` because building from source is \
disabled for all packages (i.e., with `--no-build`)
"""

UV_SCIPY_NO_WHEELS_STDERR = UV_NO_WHEELS_STDERR.replace("pyaib", "scipy")

# uv 0.7.0 (the minimum) reports the same failure in its fancy, wrapped style
UV_0_7_NO_WHEELS_STDERR = """\
  × No solution found when resolving dependencies:
  ╰─▶ Because pyaib==2.1.0 has no usable wheels and you require pyaib==2.1.0,
      we can conclude that your requirements are unsatisfiable.

      hint: Wheels are required for `pyaib` because building from source is
      disabled for all packages (i.e., with `--no-build`)
"""

# uv 0.5.0 (below the minimum) has no hint line: the fallback regex still works
UV_0_5_NO_WHEELS_STDERR = """\
  × No solution found when resolving dependencies:
  ╰─▶ Because pyaib==2.1.0 has no usable wheels and building from source
      is disabled and you require pyaib==2.1.0, we can conclude that your
      requirements are unsatisfiable.
"""

# uv 0.14.0: requests[socks] follows the extra to pysocks
UV_REQUESTS_SOCKS = """\
certifi==2026.11.20       # via requests
charset-normalizer==3.5.3  # via requests
idna==3.22                # via requests
pysocks==1.7.1            # via requests
requests==2.32.3
urllib3==2.8.1            # via requests
"""

RESOLVE_CONFIG = """\
[mirror]
directory = {directory}
master = https://pypi.example.com
workers = 7
storage-backend = filesystem

[plugins]
enabled =
    allowlist_project
    allowlist_release

[allowlist]
packages =
    httpx==0.28.1
resolve_dependencies = true
resolver_python_versions =
    3.12
    3.13
{extra}
"""


@pytest.fixture(autouse=True)
def clear_resolver_memo(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    # Don't leave this file's config behind for other tests
    monkeypatch.setattr(Singleton, "_instances", {})
    resolver.clear_memo()
    yield
    resolver.clear_memo()


def resolve_config(tmp_path: Path, extra: str = "") -> ConfigParser:
    return mock_config(RESOLVE_CONFIG.format(directory=tmp_path, extra=extra))


class FakeResolver:
    """A Resolver that returns a fixed result and counts its calls."""

    def __init__(
        self, stdout: str = UV_HTTPX_UNIVERSAL, sdist_only: Sequence[str] = ()
    ) -> None:
        self.calls: list[tuple[list[str], tuple[str, ...], Any]] = []
        self.stdout = stdout
        self.sdist_only = list(sdist_only)

    def resolve(
        self,
        requirements: Sequence[Requirement],
        python_versions: Sequence[str],
        platforms: Sequence[str] | None,
    ) -> ResolutionResult:
        self.calls.append(
            ([str(r) for r in requirements], tuple(python_versions), platforms)
        )
        return ResolutionResult(
            deps=[
                ResolvedDep(name, version, tuple(sorted(via)))
                for name, version, via in parse_uv_output(self.stdout)
            ],
            sdist_only=self.sdist_only,
        )


@pytest.fixture
def fake_uv(monkeypatch: pytest.MonkeyPatch) -> FakeResolver:
    """Stand in for uv discovery and the uv backend."""
    fake = FakeResolver()
    monkeypatch.setattr(
        resolver, "find_uv", lambda path=None: (Path("/fake/uv"), MIN_UV_VERSION)
    )
    monkeypatch.setattr(resolver, "UvResolver", lambda *a, **kw: fake)
    return fake


# --- parsing uv output ---


def test_parse_uv_output_universal() -> None:
    parsed = {name: (v, via) for name, v, via in parse_uv_output(UV_HTTPX_UNIVERSAL)}
    assert parsed["httpx"] == ("0.28.1", set())
    assert parsed["certifi"] == ("2026.11.20", {"httpcore", "httpx"})
    assert parsed["typing-extensions"] == ("4.16.0", {"anyio"})
    assert len(parsed) == 7


def test_parse_uv_output_forked_versions() -> None:
    parsed = parse_uv_output(UV_FORKED)
    assert ("black", "26.10.1", set()) in parsed
    assert ("black", "26.12.0", set()) in parsed
    assert ("platformdirs", "4.12.4", {"black"}) in parsed


def test_parse_uv_output_ignores_comments_and_input_refs() -> None:
    out = "# a comment\n\nidna==3.22  # via -r -, httpx\nHTTPX==0.28.1\n"
    assert parse_uv_output(out) == [
        ("idna", "3.22", {"httpx"}),
        ("httpx", "0.28.1", set()),
    ]


@pytest.mark.parametrize("line", ["not a requirement!!", "idna>=3"])
def test_parse_uv_output_rejects_unexpected_lines(line: str) -> None:
    with pytest.raises(ResolverError):
        parse_uv_output(line)


# --- settings ---


def test_settings_off_by_default(tmp_path: Path) -> None:
    config = mock_config("[allowlist]\npackages =\n    httpx\n")
    assert ResolverSettings.from_config(config) is None
    assert ResolverSettings.from_config(mock_config("[mirror]\n")) is None


def test_settings_defaults(tmp_path: Path) -> None:
    settings = ResolverSettings.from_config(resolve_config(tmp_path))
    assert settings is not None
    assert settings.backend == "uv"
    assert settings.python_versions == ("3.12", "3.13")
    assert settings.platforms is None
    assert settings.pin_versions is False
    assert settings.index_url == "https://pypi.example.com/simple"
    assert settings.cache_ttl == 86_400
    assert settings.cache_file == tmp_path / "allowlist-resolved.json"
    assert settings.concurrency == 7
    assert settings.describe_targets() == "python 3.12, 3.13 [universal]"


def test_settings_default_python_version(tmp_path: Path) -> None:
    config = mock_config("[allowlist]\nresolve_dependencies = true\n")
    settings = ResolverSettings.from_config(config)
    assert settings is not None
    assert settings.python_versions == (
        f"{sys.version_info.major}.{sys.version_info.minor}",
    )


def test_settings_overrides(tmp_path: Path) -> None:
    extra = (
        "resolver_platforms =\n    x86_64-manylinux_2_28\n    aarch64-apple-darwin\n"
        "resolver_pin_versions = true\n"
        "resolver_index_url = https://mirror.example.com/simple\n"
        "resolver_cache_ttl = 0\n"
        f"resolver_cache_file = {tmp_path / 'c.json'}\n"
        f"resolver_output_file = {tmp_path / 'out.txt'}\n"
        "resolver_uv_path = /opt/uv\n"
    )
    settings = ResolverSettings.from_config(resolve_config(tmp_path, extra))
    assert settings is not None
    assert settings.platforms == ("x86_64-manylinux_2_28", "aarch64-apple-darwin")
    assert settings.pin_versions is True
    assert settings.index_url == "https://mirror.example.com/simple"
    assert settings.cache_ttl == 0
    assert settings.cache_file == tmp_path / "c.json"
    assert settings.output_file == tmp_path / "out.txt"
    assert settings.uv_path == "/opt/uv"


@pytest.mark.parametrize("workers", [0, -1, 11, 99])
def test_settings_workers_out_of_range(tmp_path: Path, workers: int) -> None:
    config = resolve_config(tmp_path)
    config["mirror"]["workers"] = str(workers)
    with pytest.raises(ConfigError, match=rf"\[mirror\] workers = {workers}"):
        ResolverSettings.from_config(config)


@pytest.mark.parametrize("workers", [1, 10])
def test_settings_workers_in_range(tmp_path: Path, workers: int) -> None:
    config = resolve_config(tmp_path)
    config["mirror"]["workers"] = str(workers)
    settings = ResolverSettings.from_config(config)
    assert settings is not None and settings.concurrency == workers


def test_settings_global_timeout(tmp_path: Path) -> None:
    config = resolve_config(tmp_path)
    settings = ResolverSettings.from_config(config)
    # defaults.conf sets 1800
    assert settings is not None and settings.timeout == 1800
    # Unset or 0 means five hours, as for Master
    config["mirror"]["global-timeout"] = "0"
    settings = ResolverSettings.from_config(config)
    assert settings is not None and settings.timeout == 5 * 60 * 60
    config.remove_option("mirror", "global-timeout")
    settings = ResolverSettings.from_config(config)
    assert settings is not None and settings.timeout == 5 * 60 * 60


def test_settings_no_default_cache_for_s3(tmp_path: Path) -> None:
    config = resolve_config(tmp_path)
    config["mirror"]["storage-backend"] = "s3"
    settings = ResolverSettings.from_config(config)
    assert settings is not None
    assert settings.cache_file is None


@pytest.mark.parametrize(
    "extra, message",
    [
        ("resolver = pip", "not supported"),
        ("resolver_python_versions = three", "not a python version"),
        ("resolver_platforms =\n    universal\n    linux", "can't be combined"),
        ("resolver_cache_ttl = -1", "must be >= 0"),
        ("resolver_cache_ttl = daily", "invalid literal"),
        ("resolver_pin_versions = maybe", "Not a boolean"),
    ],
)
def test_settings_invalid(tmp_path: Path, extra: str, message: str) -> None:
    # A duplicate key is a configparser error, so drop the default python
    # versions when the case sets its own.
    text = RESOLVE_CONFIG.format(directory=tmp_path, extra=extra)
    if extra.startswith("resolver_python_versions"):
        text = text.replace("resolver_python_versions =\n    3.12\n    3.13\n", "")
    with pytest.raises(ConfigError, match=message):
        ResolverSettings.from_config(mock_config(text))


# --- uv discovery (fail fast) ---


def _completed(stdout: str = "", returncode: int = 0, stderr: str = "") -> Any:
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


@pytest.fixture
def no_uv_package(monkeypatch: pytest.MonkeyPatch) -> None:
    # A None entry in sys.modules makes `import uv` raise ImportError
    monkeypatch.setitem(sys.modules, "uv", None)


def test_find_uv_missing_everywhere(
    no_uv_package: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(resolver.shutil, "which", lambda name: None)
    with pytest.raises(ConfigError) as exc:
        find_uv()
    message = str(exc.value)
    assert "no usable uv was found" in message
    assert "looked in: uv package, PATH" in message
    assert 'pip install "bandersnatch[resolver]"' in message


def test_find_uv_from_path(
    no_uv_package: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(resolver.shutil, "which", lambda name: "/usr/bin/uv")
    run = MagicMock(return_value=_completed("uv 0.14.0 (abc 2026-12-01)\n"))
    monkeypatch.setattr(resolver.subprocess, "run", run)
    path, version = find_uv()
    assert path == Path("/usr/bin/uv")
    assert str(version) == "0.14.0"
    assert run.call_args.args[0] == [str(Path("/usr/bin/uv")), "--version"]


def test_find_uv_prefers_uv_package(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_uv_module = MagicMock()
    fake_uv_module.find_uv_bin.return_value = "/venv/bin/uv"
    monkeypatch.setitem(sys.modules, "uv", fake_uv_module)
    which = MagicMock(return_value="/usr/bin/uv")
    monkeypatch.setattr(resolver.shutil, "which", which)
    monkeypatch.setattr(
        resolver.subprocess, "run", MagicMock(return_value=_completed("uv 1.0.0"))
    )
    assert find_uv()[0] == Path("/venv/bin/uv")
    which.assert_not_called()


def test_find_uv_package_without_binary_falls_back_to_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_uv_module = MagicMock()
    fake_uv_module.find_uv_bin.side_effect = FileNotFoundError("no uv binary")
    monkeypatch.setitem(sys.modules, "uv", fake_uv_module)
    monkeypatch.setattr(resolver.shutil, "which", lambda name: "/usr/bin/uv")
    monkeypatch.setattr(
        resolver.subprocess, "run", MagicMock(return_value=_completed("uv 1.0.0"))
    )
    assert find_uv()[0] == Path("/usr/bin/uv")


def test_find_uv_config_path_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    which = MagicMock()
    monkeypatch.setattr(resolver.shutil, "which", which)
    monkeypatch.setattr(
        resolver.subprocess, "run", MagicMock(return_value=_completed("uv 1.0.0"))
    )
    assert find_uv("/opt/uv")[0] == Path("/opt/uv")
    which.assert_not_called()


def test_find_uv_too_old(no_uv_package: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(resolver.shutil, "which", lambda name: "/usr/bin/uv")
    monkeypatch.setattr(
        resolver.subprocess, "run", MagicMock(return_value=_completed("uv 0.1.0"))
    )
    with pytest.raises(ConfigError, match=r"found uv 0\.1\.0 at .*uv"):
        find_uv()


def test_find_uv_wont_execute(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        resolver.subprocess, "run", MagicMock(side_effect=PermissionError("denied"))
    )
    with pytest.raises(ConfigError, match="won't execute"):
        find_uv("/opt/uv")


@pytest.mark.parametrize(
    "proc", [_completed("", returncode=2, stderr="boom"), _completed("hello")]
)
def test_find_uv_bad_version_output(proc: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(resolver.subprocess, "run", MagicMock(return_value=proc))
    with pytest.raises(ConfigError, match="--version` failed"):
        find_uv("/opt/uv")


def test_plugin_init_fails_fast_without_uv(
    tmp_path: Path, no_uv_package: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    resolve_config(tmp_path)
    monkeypatch.setattr(resolver.shutil, "which", lambda name: None)
    with pytest.raises(ConfigError, match="no usable uv"):
        bandersnatch.filter.LoadedFilters().filter_project_plugins()


# --- uv backend (subprocess mocked) ---


def test_uv_resolver_command_and_union(monkeypatch: pytest.MonkeyPatch) -> None:
    outputs = iter([UV_HTTPX_UNIVERSAL, UV_HTTPX_UNIVERSAL.replace("4.16.0", "4.9.0")])
    run = MagicMock(side_effect=lambda *a, **kw: _completed(next(outputs)))
    monkeypatch.setattr(resolver.subprocess, "run", run)
    uv = UvResolver(Path("/fake/uv"), "https://pypi.example.com/simple", 5)

    result = uv.resolve([Requirement("httpx==0.28.1")], ["3.12", "3.13"], None)

    assert run.call_count == 2
    cmd = run.call_args_list[0].args[0]
    assert cmd[:4] == [str(Path("/fake/uv")), "pip", "compile", "-"]
    for flag in ("--universal", "--no-build", "--no-config", "--no-python-downloads"):
        assert flag in cmd
    assert cmd[cmd.index("--python-version") + 1] == "3.12"
    assert cmd[cmd.index("--python") + 1] == sys.executable
    assert run.call_args_list[1].args[0][cmd.index("--python-version") + 1] == "3.13"
    kwargs = run.call_args.kwargs
    assert kwargs["input"] == "httpx==0.28.1\n"
    assert kwargs["env"]["UV_INDEX_URL"] == "https://pypi.example.com/simple"
    # The [mirror] workers setting caps how many requests uv makes at once
    assert kwargs["env"]["UV_CONCURRENT_DOWNLOADS"] == "5"

    anyio = [d for d in result.deps if d.name == "anyio"]
    assert [d.version for d in anyio] == ["4.9.0", "4.16.0"]
    assert anyio[0].required_by == ("httpx",)
    assert result.sdist_only == []


def test_uv_resolver_platforms(monkeypatch: pytest.MonkeyPatch) -> None:
    run = MagicMock(return_value=_completed(UV_HTTPX_UNIVERSAL))
    monkeypatch.setattr(resolver.subprocess, "run", run)
    uv = UvResolver(Path("/fake/uv"), "https://pypi.example.com/simple")
    uv.resolve([Requirement("httpx")], ["3.12"], ["linux", "windows"])
    assert run.call_count == 2
    for call, platform in zip(run.call_args_list, ["linux", "windows"]):
        cmd = call.args[0]
        assert "--universal" not in cmd
        assert cmd[cmd.index("--python-platform") + 1] == platform


def test_uv_resolver_skips_sdist_only(monkeypatch: pytest.MonkeyPatch) -> None:
    overrides_seen = []

    def run(cmd: list[str], **kwargs: Any) -> Any:
        if "--override" not in cmd:
            return _completed(returncode=1, stderr=UV_NO_WHEELS_STDERR)
        overrides_seen.append(Path(cmd[cmd.index("--override") + 1]).read_text())
        return _completed(UV_HTTPX_UNIVERSAL)

    monkeypatch.setattr(resolver.subprocess, "run", run)
    uv = UvResolver(Path("/fake/uv"), "https://pypi.example.com/simple")
    result = uv.resolve(
        [Requirement("httpx"), Requirement("pyaib")], ["3.12", "3.13"], None
    )
    assert result.sdist_only == ["pyaib"]
    assert overrides_seen == ['pyaib ; python_version < "0"\n'] * 2


@pytest.mark.parametrize("pythons", [["3.12", "3.14"], ["3.14", "3.12"]])
def test_uv_resolver_wheels_for_some_pythons(
    monkeypatch: pytest.MonkeyPatch, pythons: list[str]
) -> None:
    """A package without wheels for one python keeps the dependencies found
    for another, whatever order they are resolved in."""

    def run(cmd: list[str], **kwargs: Any) -> Any:
        if "--override" in cmd:
            return _completed("")
        if cmd[cmd.index("--python-version") + 1] == "3.14":
            return _completed(returncode=1, stderr=UV_SCIPY_NO_WHEELS_STDERR)
        return _completed("numpy==2.2.6  # via scipy\nscipy==1.13.1\n")

    monkeypatch.setattr(resolver.subprocess, "run", run)
    uv = UvResolver(Path("/fake/uv"), "https://pypi.example.com/simple")
    result = uv.resolve([Requirement("scipy==1.13.1")], pythons, None)
    assert [d.name for d in result.deps] == ["numpy", "scipy"]
    assert result.sdist_only == ["scipy"]


@pytest.mark.parametrize("resolved, where", [(True, "some"), (False, "any")])
def test_no_wheels_warning(
    tmp_path: Path,
    fake_uv: FakeResolver,
    caplog: pytest.LogCaptureFixture,
    resolved: bool,
    where: str,
) -> None:
    fake_uv.sdist_only = ["httpx"]
    if not resolved:
        fake_uv.stdout = ""
    expand_allowlist(resolve_config(tmp_path), [Requirement("httpx")], "x")
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1
    assert f"'httpx' has no usable wheels for {where} of" in warnings[0]


@pytest.mark.parametrize("name", ["https_proxy", "ALL_PROXY"])
def test_uv_resolver_proxy(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """uv gets the proxy the sync uses, over one in the environment."""
    run = MagicMock(return_value=_completed(UV_HTTPX_UNIVERSAL))
    monkeypatch.setattr(resolver.subprocess, "run", run)
    monkeypatch.setenv(name, "http://other:1")
    uv = UvResolver(Path("/fake/uv"), "https://x/simple", proxy="socks5://p:1080")
    uv.resolve([Requirement("httpx")], ["3.12"], None)
    env = run.call_args.kwargs["env"]
    assert (
        {k: v for k, v in env.items() if k.upper().endswith("S_PROXY")}
        == {"HTTPS_PROXY": "socks5://p:1080"}
    )
    assert env["HTTP_PROXY"] == env["ALL_PROXY"] == "socks5://p:1080"


def test_settings_proxy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(resolver, "proxy_address_from_env", lambda: "http://env:1")
    config = resolve_config(tmp_path)
    settings = ResolverSettings.from_config(config)
    assert settings is not None and settings.proxy == "http://env:1"
    config["mirror"]["proxy"] = "http://conf:2"
    settings = ResolverSettings.from_config(config)
    assert settings is not None and settings.proxy == "http://conf:2"


def test_index_credentials_are_not_logged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    url = "https://user:s3cret@idx.example.com/simple"
    monkeypatch.setattr(
        resolver, "find_uv", lambda path=None: (Path("/fake/uv"), MIN_UV_VERSION)
    )
    run = MagicMock(return_value=_completed(returncode=1, stderr=f"failed: {url}"))
    monkeypatch.setattr(resolver.subprocess, "run", run)
    config = resolve_config(tmp_path, f"resolver_index_url = {url}")
    with caplog.at_level(logging.DEBUG), pytest.raises(ResolverError) as e:
        expand_allowlist(config, [Requirement("httpx")], "x")
    # uv itself still gets them, but not on its command line
    assert run.call_args.kwargs["env"]["UV_INDEX_URL"] == url
    assert "s3cret" not in " ".join(run.call_args.args[0])
    assert "s3cret" not in caplog.text + str(e.value)
    assert "https://***@idx.example.com/simple" in caplog.text


def test_index_credentials_not_in_timeout_traceback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def run(cmd: list[str], **kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd, 1)

    monkeypatch.setattr(resolver.subprocess, "run", run)
    uv = UvResolver(Path("/fake/uv"), "https://user:s3cret@x/simple", timeout=1)
    with pytest.raises(ResolverError) as e:
        uv.resolve([Requirement("httpx")], ["3.12"], None)
    text = "".join(traceback.format_exception(e.value))
    assert "TimeoutExpired" in text
    assert "s3cret" not in text


def test_uv_environment_drops_resolution_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dropped = (
        "UV_DEFAULT_INDEX",
        "UV_INDEX",
        "UV_EXTRA_INDEX_URL",
        "UV_FIND_LINKS",
        "UV_EXCLUDE_NEWER",
        "UV_CONSTRAINT",
        "UV_PRERELEASE",
    )
    for name in (*dropped, "UV_INDEX_URL", "UV_CACHE_DIR", "SSL_CERT_FILE"):
        monkeypatch.setenv(name, "inherited")
    env = UvResolver(Path("/fake/uv"), "https://x/simple")._environment()
    assert not set(dropped) & set(env)
    assert env["UV_INDEX_URL"] == "https://x/simple"
    assert env["UV_CACHE_DIR"] == env["SSL_CERT_FILE"] == "inherited"


def test_uv_output_is_decoded_as_utf8(monkeypatch: pytest.MonkeyPatch) -> None:
    """Whatever the locale, and even with invalid bytes."""
    real_run = subprocess.run
    script = (
        "import sys; sys.stderr.buffer.write('╰─▶'.encode() + b'\\xff'); sys.exit(1)"
    )

    def run(cmd: list[str], **kwargs: Any) -> Any:
        return real_run([sys.executable, "-c", script], **kwargs)

    monkeypatch.setattr(resolver.subprocess, "run", run)
    uv = UvResolver(Path("/fake/uv"), "https://x/simple")
    with pytest.raises(ResolverError, match="╰─▶\ufffd"):
        uv.resolve([Requirement("httpx")], ["3.12"], None)


# --- allowlists that conflict ---


class ConflictResolver(FakeResolver):
    """Conflicts when asked for two versions of one package."""

    def resolve(
        self,
        requirements: Sequence[Requirement],
        python_versions: Sequence[str],
        platforms: Sequence[str] | None,
    ) -> ResolutionResult:
        self.calls.append(([str(r) for r in requirements], (), platforms))
        names = [r.name for r in requirements]
        if len(names) != len(set(names)) or "bad" in names:
            raise ResolverConflict("No solution found")
        return ResolutionResult(
            [ResolvedDep(f"dep-of-{r}".replace("==", "-"), "1") for r in requirements]
            + [ResolvedDep("shared", "1", tuple(names))]
        )


def _expand_conflicting(tmp_path: Path, *groups: str) -> tuple[Any, list[list[str]]]:
    fake = ConflictResolver()
    parsed = [[Requirement(r) for r in group.split()] for group in groups]
    expansion = expand_allowlist(
        resolve_config(tmp_path),
        [r for group in parsed for r in group],
        "x",
        resolver=fake,
        groups=parsed,
    )
    return expansion, [call[0] for call in fake.calls]


def test_conflicting_pins_resolve_separately(tmp_path: Path) -> None:
    expansion, calls = _expand_conflicting(tmp_path, "idna==3.9 idna==3.10 six")
    assert calls == [
        ["idna==3.10", "idna==3.9", "six"],
        ["six"],
        ["idna==3.10"],
        ["idna==3.9"],
    ]
    assert expansion.added_names == {
        "dep-of-idna-3.9",
        "dep-of-idna-3.10",
        "dep-of-six",
        "shared",
    }


def test_conflicting_files_resolve_per_file(tmp_path: Path) -> None:
    _, calls = _expand_conflicting(tmp_path, "a==1 b==1", "a==2 b==2")
    # Pins from different files are never mixed
    assert calls[1:] == [["a==1", "b==1"], ["a==2", "b==2"]]


def test_files_needing_an_excluded_version(tmp_path: Path) -> None:
    """app needs shared 2, while another file lists shared==1: mirror both,
    but nothing else of shared."""

    class AppResolver(FakeResolver):
        def resolve(self, requirements: Any, *args: Any) -> ResolutionResult:
            names = {r.name for r in requirements}
            if names == {"app", "shared"}:
                raise ResolverConflict("No solution found")
            if names == {"app"}:
                return ResolutionResult(
                    [ResolvedDep("app", "1"), ResolvedDep("shared", "2", ("app",))]
                )
            return ResolutionResult([ResolvedDep("shared", "1")])

    out = tmp_path / "resolved.txt"
    groups = [[Requirement("app==1")], [Requirement("shared==1")]]
    expansion = expand_allowlist(
        resolve_config(tmp_path, f"resolver_output_file = {out}"),
        [r for group in groups for r in group],
        "x",
        resolver=AppResolver(),
        groups=groups,
    )
    assert expansion is not None
    assert expansion.added == ()
    # Pinned, even without resolver_pin_versions
    assert [str(r) for r in expansion.requirements()] == ["shared==2"]
    assert "shared==2  # via app -> shared" in out.read_text()


def test_compatible_files_resolve_together(tmp_path: Path) -> None:
    _, calls = _expand_conflicting(tmp_path, "a==1", "b==2")
    assert calls == [["a==1", "b==2"]]


def test_remaining_conflict_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(ResolverConflict):
        _expand_conflicting(tmp_path, "bad six")


def test_uv_conflict_is_detected(monkeypatch: pytest.MonkeyPatch) -> None:
    stderr = (
        "error: No solution found when resolving dependencies\n"
        "  cause: Because you require idna==3.9 and idna==3.10, we can conclude "
        "that your requirements are unsatisfiable.\n"
    )
    run = MagicMock(return_value=_completed(returncode=1, stderr=stderr))
    monkeypatch.setattr(resolver.subprocess, "run", run)
    uv = UvResolver(Path("/fake/uv"), "https://x/simple")
    with pytest.raises(ResolverConflict):
        uv.resolve([Requirement("idna==3.9"), Requirement("idna==3.10")], ["3"], None)


@pytest.mark.parametrize(
    "stderr", [UV_NO_WHEELS_STDERR, UV_0_7_NO_WHEELS_STDERR, UV_0_5_NO_WHEELS_STDERR]
)
def test_find_no_wheels_across_uv_versions(stderr: str) -> None:
    assert resolver._find_no_wheels(stderr) == "pyaib"


def test_find_no_wheels_other_errors() -> None:
    assert resolver._find_no_wheels("error: no version of nope==9") is None


def test_uv_resolver_skips_sdist_only_min_uv(monkeypatch: pytest.MonkeyPatch) -> None:
    def run(cmd: list[str], **kwargs: Any) -> Any:
        if "--override" not in cmd:
            return _completed(returncode=1, stderr=UV_0_7_NO_WHEELS_STDERR)
        return _completed(UV_HTTPX_UNIVERSAL)

    monkeypatch.setattr(resolver.subprocess, "run", run)
    uv = UvResolver(Path("/fake/uv"), "https://pypi.example.com/simple")
    result = uv.resolve([Requirement("pyaib==2.1.0")], ["3.12"], None)
    assert result.sdist_only == ["pyaib"]


def test_extras_root_follows_the_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    """An extra named in the allowlist reaches uv as written, and the packages
    it adds are allowlisted as requests' dependencies."""
    run = MagicMock(return_value=_completed(UV_REQUESTS_SOCKS))
    monkeypatch.setattr(resolver.subprocess, "run", run)
    roots = [Requirement("requests[socks]==2.32.3")]
    uv = UvResolver(Path("/fake/uv"), "https://pypi.example.com/simple")
    result = uv.resolve(roots, ["3.12"], None)
    assert run.call_args.kwargs["input"] == "requests[socks]==2.32.3\n"
    expansion = build_expansion(roots, result, pin_versions=False)
    assert expansion.explicit == {"requests"}
    added = {d.name: d.chain_text for d in expansion.added}
    assert added["pysocks"] == "requests -> pysocks"


def test_uv_resolver_unresolvable(monkeypatch: pytest.MonkeyPatch) -> None:
    stderr = "error: Because there is no version of nope==9 ... unsatisfiable."
    monkeypatch.setattr(
        resolver.subprocess,
        "run",
        MagicMock(return_value=_completed(returncode=1, stderr=stderr)),
    )
    uv = UvResolver(Path("/fake/uv"), "https://pypi.example.com/simple")
    with pytest.raises(ResolverError, match="no version of nope"):
        uv.resolve([Requirement("nope==9")], ["3.12"], None)


def test_uv_resolver_same_sdist_twice_is_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        resolver.subprocess,
        "run",
        MagicMock(return_value=_completed(returncode=1, stderr=UV_NO_WHEELS_STDERR)),
    )
    uv = UvResolver(Path("/fake/uv"), "https://pypi.example.com/simple")
    with pytest.raises(ResolverError, match="could not resolve"):
        uv.resolve([Requirement("pyaib")], ["3.12"], None)


def test_uv_resolver_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        resolver.subprocess,
        "run",
        MagicMock(side_effect=subprocess.TimeoutExpired("uv", 1)),
    )
    uv = UvResolver(Path("/fake/uv"), "https://x/simple", timeout=1)
    with pytest.raises(ResolverError, match="longer than 1s"):
        uv.resolve([Requirement("httpx")], ["3.12"], None)


# --- expansion ---


def test_build_expansion_chains_and_pins() -> None:
    result = ResolutionResult(
        deps=[
            ResolvedDep("httpx", "0.28.1"),
            ResolvedDep("httpcore", "1.0.9", ("httpx",)),
            ResolvedDep("h11", "0.16.0", ("httpcore",)),
            ResolvedDep("certifi", "2026.11.20", ("httpcore", "httpx")),
        ],
        sdist_only=["oldpkg"],
    )
    roots = [Requirement("httpx==0.28.1")]
    expansion = build_expansion(roots, result, pin_versions=True)
    added = {d.name: d for d in expansion.added}
    assert expansion.explicit == {"httpx"}
    assert added["h11"].chain_text == "httpx -> httpcore -> h11"
    # The shortest chain wins
    assert added["certifi"].chain_text == "httpx -> certifi"
    assert added["oldpkg"].sdist_only
    assert sorted(str(r) for r in expansion.requirements()) == [
        "certifi==2026.11.20",
        "h11==0.16.0",
        "httpcore==1.0.9",
        "oldpkg",
    ]
    unpinned = build_expansion(roots, result, pin_versions=False)
    assert sorted(str(r) for r in unpinned.requirements()) == [
        "certifi",
        "h11",
        "httpcore",
        "oldpkg",
    ]


def test_dep_without_wheels_for_a_target_is_not_pinned() -> None:
    """The version needed where it has no wheels is unknown."""
    result = ResolutionResult(
        deps=[
            ResolvedDep("app", "1"),
            ResolvedDep("dep", "2", ("app",)),
            ResolvedDep("other", "3", ("app",)),
        ],
        sdist_only=["dep"],
    )
    expansion = build_expansion([Requirement("app")], result, pin_versions=True)
    assert [str(r) for r in expansion.requirements()] == ["dep", "other==3"]
    dep = expansion.added[0]
    assert (dep.versions, dep.sdist_only) == (("2",), True)


def test_partly_resolved_dep_in_output(
    tmp_path: Path, fake_uv: FakeResolver, caplog: pytest.LogCaptureFixture
) -> None:
    out = tmp_path / "resolved.txt"
    fake_uv.sdist_only = ["h11"]
    config = resolve_config(
        tmp_path, f"resolver_output_file = {out}\nresolver_pin_versions = true"
    )
    with caplog.at_level(logging.INFO):
        expand_allowlist(config, [Requirement("httpx")], "x")
    assert "h11  # no wheels for some targets, so not pinned" in out.read_text()
    assert "Not pinned: it has no wheels for some targets" in caplog.text


def test_expand_allowlist_off_returns_none(fake_uv: FakeResolver) -> None:
    config = mock_config("[allowlist]\npackages =\n    httpx\n")
    assert expand_allowlist(config, [Requirement("httpx")], "x") is None
    assert fake_uv.calls == []


def test_expand_allowlist_empty_roots(tmp_path: Path, fake_uv: FakeResolver) -> None:
    assert expand_allowlist(resolve_config(tmp_path), [], "x") is None
    assert fake_uv.calls == []


def test_expand_allowlist_logs_explicit_vs_resolved(
    tmp_path: Path, fake_uv: FakeResolver, caplog: pytest.LogCaptureFixture
) -> None:
    config = resolve_config(tmp_path)
    with caplog.at_level(logging.INFO, logger="bandersnatch"):
        expansion = expand_allowlist(
            config, [Requirement("httpx==0.28.1")], "[allowlist] packages"
        )
    assert expansion is not None
    assert fake_uv.calls == [(["httpx==0.28.1"], ("3.12", "3.13"), None)]
    text = caplog.text
    assert "Allowlisted explicitly in [allowlist] packages (1): httpx" in text
    assert (
        "Resolved dependency 'h11' (0.16.0) added to allowlist: required by "
        "httpx -> httpcore -> h11"
    ) in text
    assert (
        "Recursive allowlist resolution: 1 explicit packages expanded to 7 "
        "(6 added via dependencies, all versions, subject to the other filters) "
        "for python 3.12, 3.13 [universal]"
    ) in text
    assert (
        "Added via dependency resolution: anyio, certifi, h11, httpcore, idna, "
        "typing-extensions"
    ) in text


def test_expand_allowlist_memo_resolves_once(
    tmp_path: Path, fake_uv: FakeResolver
) -> None:
    config = resolve_config(tmp_path, "resolver_cache_ttl = 0")
    first = expand_allowlist(config, [Requirement("httpx==0.28.1")], "x")
    second = expand_allowlist(config, [Requirement("httpx==0.28.1")], "x")
    assert first == second
    assert len(fake_uv.calls) == 1


def test_expand_allowlist_memo_honours_pinning_and_output(
    tmp_path: Path, fake_uv: FakeResolver
) -> None:
    """The memo shares the resolution, not the expansion: options applied
    after resolving still take effect on a memo hit."""
    roots = [Requirement("httpx==0.28.1")]
    unpinned = expand_allowlist(resolve_config(tmp_path), roots, "x")
    out = tmp_path / "out.txt"
    pinned = expand_allowlist(
        resolve_config(
            tmp_path, f"resolver_pin_versions = true\nresolver_output_file = {out}"
        ),
        roots,
        "x",
    )
    assert len(fake_uv.calls) == 1
    assert unpinned is not None and pinned is not None
    assert Requirement("h11") in unpinned.requirements()
    assert "h11==0.16.0" in [str(r) for r in pinned.requirements()]
    assert "h11==0.16.0  # via httpx -> httpcore -> h11" in out.read_text()


def test_expand_allowlist_dry_run_writes_nothing(
    tmp_path: Path, fake_uv: FakeResolver, caplog: pytest.LogCaptureFixture
) -> None:
    out = tmp_path / "out.txt"
    config = resolve_config(tmp_path, f"resolver_output_file = {out}")
    with caplog.at_level(logging.INFO, logger="bandersnatch"):
        with resolver.dry_run():
            expansion = expand_allowlist(config, [Requirement("httpx")], "x")
    assert expansion is not None and "h11" in expansion.added_names
    assert not (tmp_path / "allowlist-resolved.json").exists()
    assert not out.exists()
    assert "Dry run: not writing the resolver cache" in caplog.text
    assert f"Dry run: not writing resolver_output_file {out}" in caplog.text
    assert resolver._DRY_RUN is False


def test_expand_allowlist_dry_run_reads_fresh_cache(
    tmp_path: Path, fake_uv: FakeResolver
) -> None:
    config = resolve_config(tmp_path)
    expand_allowlist(config, [Requirement("httpx")], "x")
    resolver.clear_memo()
    with resolver.dry_run():
        expand_allowlist(config, [Requirement("httpx")], "x")
    assert len(fake_uv.calls) == 1


def test_expand_allowlist_cache(
    tmp_path: Path,
    fake_uv: FakeResolver,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = resolve_config(tmp_path)
    roots = [Requirement("httpx==0.28.1")]
    cache_file = tmp_path / "allowlist-resolved.json"

    expand_allowlist(config, roots, "x")
    assert len(fake_uv.calls) == 1
    assert len(json.loads(cache_file.read_text())["entries"]) == 1

    # A new run within the TTL uses the cache
    resolver.clear_memo()
    with caplog.at_level(logging.INFO, logger="bandersnatch"):
        cached = expand_allowlist(config, roots, "x")
    assert len(fake_uv.calls) == 1
    assert "Using cached dependency resolution" in caplog.text
    assert cached is not None and "h11" in cached.added_names

    # A day later it resolves again
    resolver.clear_memo()
    now = time.time()
    monkeypatch.setattr(resolver.time, "time", lambda: now + 86_401)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="bandersnatch"):
        expand_allowlist(config, roots, "x")
    assert len(fake_uv.calls) == 2
    assert "the cached resolution is 24h old" in caplog.text


def test_expand_allowlist_cache_misses_on_changed_inputs(
    tmp_path: Path, fake_uv: FakeResolver
) -> None:
    config = resolve_config(tmp_path)
    expand_allowlist(config, [Requirement("httpx==0.28.1")], "x")
    resolver.clear_memo()
    expand_allowlist(config, [Requirement("httpx>=0.28")], "x")
    assert len(fake_uv.calls) == 2


def test_expand_allowlist_ttl_zero_always_resolves(
    tmp_path: Path, fake_uv: FakeResolver
) -> None:
    config = resolve_config(tmp_path, "resolver_cache_ttl = 0")
    for _ in range(2):
        resolver.clear_memo()
        expand_allowlist(config, [Requirement("httpx")], "x")
    assert len(fake_uv.calls) == 2


def test_expand_allowlist_ignores_corrupt_cache(
    tmp_path: Path, fake_uv: FakeResolver, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "allowlist-resolved.json").write_text("{not json")
    with caplog.at_level(logging.WARNING, logger="bandersnatch"):
        expand_allowlist(resolve_config(tmp_path), [Requirement("httpx")], "x")
    assert "Ignoring unreadable resolver cache" in caplog.text
    assert len(fake_uv.calls) == 1
    assert json.loads((tmp_path / "allowlist-resolved.json").read_text())


@pytest.mark.parametrize(
    "entry",
    [
        {"deps": [], "sdist_only": []},
        {"resolved_at": "soon", "deps": [], "sdist_only": []},
        {"resolved_at": True, "deps": [], "sdist_only": []},
        {"resolved_at": 0, "deps": "h11", "sdist_only": []},
        {"resolved_at": 0, "deps": [{"name": "h11"}], "sdist_only": []},
        {"resolved_at": 0, "deps": []},
        "not a dict",
    ],
)
def test_expand_allowlist_ignores_malformed_cache_entry(
    tmp_path: Path,
    fake_uv: FakeResolver,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    entry: Any,
) -> None:
    config = resolve_config(tmp_path)
    settings = ResolverSettings.from_config(config)
    assert settings is not None
    key = settings.cache_key([[Requirement("httpx")]])
    cache_file = tmp_path / "allowlist-resolved.json"
    other = {"resolved_at": "bad", "deps": [], "sdist_only": []}
    cache_file.write_text(
        json.dumps({"format": 1, "entries": {key: entry, "other": other}})
    )
    # Every entry above counts as fresh if it parses, wherever time stands
    monkeypatch.setattr(resolver.time, "time", lambda: 1.0)
    with caplog.at_level(logging.WARNING, logger="bandersnatch"):
        expansion = expand_allowlist(config, [Requirement("httpx")], "x")
    assert expansion is not None and "h11" in expansion.added_names
    assert len(fake_uv.calls) == 1
    assert "Ignoring malformed resolver cache entry" in caplog.text
    # The rewrite keeps the new entry and drops the malformed ones
    entries = json.loads(cache_file.read_text())["entries"]
    assert list(entries) == [key]
    assert entries[key]["resolved_at"] == 1.0


def test_expand_allowlist_rewrites_cache_with_bad_entries_table(
    tmp_path: Path, fake_uv: FakeResolver
) -> None:
    cache_file = tmp_path / "allowlist-resolved.json"
    cache_file.write_text(json.dumps({"format": 1, "entries": ["oops"]}))
    expand_allowlist(resolve_config(tmp_path), [Requirement("httpx")], "x")
    assert len(json.loads(cache_file.read_text())["entries"]) == 1


@pytest.mark.parametrize("line", ["h11", "H11  # a note", "h11 --hash=sha256:0123"])
def test_expand_allowlist_blocklist_warning(
    tmp_path: Path, fake_uv: FakeResolver, caplog: pytest.LogCaptureFixture, line: str
) -> None:
    config = resolve_config(tmp_path)
    config["plugins"]["enabled"] += "\nblocklist_project"
    config["blocklist"] = {"packages": f"\n{line}\n"}
    with caplog.at_level(logging.WARNING, logger="bandersnatch"):
        expand_allowlist(config, [Requirement("httpx")], "x")
    assert (
        "Resolved dependency 'h11' (required by httpx -> httpcore -> h11) is in "
        "[blocklist] packages"
    ) in caplog.text


def test_expand_allowlist_blocklisted_version_is_not_a_blocked_project(
    tmp_path: Path, fake_uv: FakeResolver, caplog: pytest.LogCaptureFixture
) -> None:
    config = resolve_config(tmp_path)
    config["plugins"]["enabled"] += "\nblocklist_project"
    config["blocklist"] = {"packages": "\nh11==0.9.0\n"}
    expand_allowlist(config, [Requirement("httpx")], "x")
    assert "[blocklist] packages" not in caplog.text


def test_expand_allowlist_output_file(tmp_path: Path, fake_uv: FakeResolver) -> None:
    out = tmp_path / "resolved.txt"
    fake_uv.sdist_only = ["oldpkg"]
    config = resolve_config(tmp_path, f"resolver_output_file = {out}")
    roots = [Requirement('httpx[http2]==0.28.1 ; python_version > "3"')]
    expand_allowlist(config, roots, "[allowlist] packages")
    expand_allowlist(config, [Requirement("pyaib")], "[allowlist] requirements")
    text = out.read_text()
    # Explicit entries are written in full, so a changed pin shows in a diff
    assert f"# Explicit:\n{roots[0]}\n#" in text
    # Both allowlists are in the file: the second doesn't overwrite the first
    assert "resolution of [allowlist] packages" in text
    assert "resolution of [allowlist] requirements" in text
    assert "h11==0.16.0  # via httpx -> httpcore -> h11" in text
    assert "oldpkg  # no wheels" in text


# --- the allowlist plugins ---


def test_plugins_allowlist_resolved_names(
    tmp_path: Path, fake_uv: FakeResolver
) -> None:
    resolve_config(tmp_path)
    filters = bandersnatch.filter.LoadedFilters()
    project = filters.filter_project_plugins()[0]
    release = filters.filter_release_plugins()[0]
    # One resolution serves both plugins
    assert len(fake_uv.calls) == 1

    # filter() is True for a project that is kept
    assert project.filter({"info": {"name": "h11"}})
    assert project.filter({"info": {"name": "Typing_Extensions"}})
    assert not project.filter({"info": {"name": "requests"}})

    def release_kept(name: str, version: str) -> bool:
        return release.filter({"info": {"name": name}, "version": version})

    # The explicit requirement keeps its specifier
    assert release_kept("httpx", "0.28.1")
    assert not release_kept("httpx", "0.27.0")
    # Unpinned (default): every version of a resolved dependency passes
    assert release_kept("h11", "0.16.0")
    assert release_kept("h11", "0.9.0")


def test_plugins_pin_resolved_versions(tmp_path: Path, fake_uv: FakeResolver) -> None:
    resolve_config(tmp_path, "resolver_pin_versions = true")
    release = bandersnatch.filter.LoadedFilters().filter_release_plugins()[0]

    def release_kept(name: str, version: str) -> bool:
        return release.filter({"info": {"name": name}, "version": version})

    assert release_kept("h11", "0.16.0")
    assert not release_kept("h11", "0.9.0")


@pytest.mark.parametrize(
    "requirement",
    [
        "httpx==0.28.1",
        'httpx @ https://example.com/src.zip#subdirectory=httpx ; python_version < "3.10"',
    ],
)
def test_requirements_plugins_resolve_requirement_files(
    tmp_path: Path, fake_uv: FakeResolver, requirement: str
) -> None:
    (tmp_path / "requirements.txt").write_text(f"{requirement}  # a note\n")
    mock_config(f"""\
[mirror]
directory = {tmp_path}
storage-backend = filesystem

[plugins]
enabled =
    project_requirements
    project_requirements_pinned

[allowlist]
requirements_path = {tmp_path}
requirements =
    requirements.txt
resolve_dependencies = true
resolver_pin_versions = true
""")
    filters = bandersnatch.filter.LoadedFilters()
    project = filters.filter_project_plugins()[0]
    release = filters.filter_release_plugins()[0]
    assert len(fake_uv.calls) == 1
    assert fake_uv.calls[0][0] == [requirement]
    assert project.filter({"info": {"name": "anyio"}})
    assert release.filter({"info": {"name": "anyio"}, "version": "4.16.0"})
    assert not release.filter({"info": {"name": "anyio"}, "version": "4.0.0"})


def test_plugins_unchanged_when_resolution_off(
    tmp_path: Path, fake_uv: FakeResolver
) -> None:
    mock_config("""\
[plugins]
enabled =
    allowlist_project

[allowlist]
packages =
    httpx
""")
    project = bandersnatch.filter.LoadedFilters().filter_project_plugins()[0]
    assert project.filter({"info": {"name": "httpx"}})
    assert not project.filter({"info": {"name": "h11"}})
    assert fake_uv.calls == []


def test_requirements_files_with_different_pins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_uv: FakeResolver
) -> None:
    fake = ConflictResolver()
    monkeypatch.setattr(resolver, "UvResolver", lambda *a, **kw: fake)
    (tmp_path / "requirements-a.txt").write_text("idna==3.9\n")
    (tmp_path / "requirements-b.txt").write_text("idna==3.10\n")
    mock_config(f"""\
[mirror]
directory = {tmp_path}
storage-backend = filesystem

[plugins]
enabled =
    project_requirements
    project_requirements_pinned

[allowlist]
requirements_path = {tmp_path}
requirements =
    requirements-*.txt
resolve_dependencies = true
""")
    filters = bandersnatch.filter.LoadedFilters()
    assert filters.filter_project_plugins()
    release = filters.filter_release_plugins()[0]
    # Both plugins share one resolution: together, then once per file
    assert [c[0] for c in fake.calls][1:] == [["idna==3.9"], ["idna==3.10"]]
    for version, kept in (("3.9", True), ("3.10", True), ("3.8", False)):
        assert release.filter({"info": {"name": "idna"}, "version": version}) is kept


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [True, False])
async def test_verify_dry_run_writes_nothing(
    tmp_path: Path,
    fake_uv: FakeResolver,
    caplog: pytest.LogCaptureFixture,
    dry_run: bool,
) -> None:
    out = tmp_path / "resolved.txt"
    resolve_config(tmp_path, f"resolver_output_file = {out}")
    json_dir = tmp_path / "web" / "json"
    json_dir.mkdir(parents=True)
    for name in ("h11", "idna"):
        metadata = {"info": {"name": name}, "last_serial": 1, "releases": {}}
        (json_dir / name).write_text(json.dumps(metadata))
    storage = MagicMock()
    storage.exists.side_effect = Path.exists
    storage.open_file.side_effect = lambda path, text: path.open()
    args = Namespace(json_update=False, dry_run=dry_run, delete=False)
    with caplog.at_level(logging.INFO):
        for name in ("h11", "idna"):
            assert await load_package(MagicMock(), storage, name, tmp_path, args)
    assert len(fake_uv.calls) == 1
    assert out.exists() is not dry_run
    assert (tmp_path / resolver.CACHE_FILENAME).exists() is not dry_run
    # Said once, not once per package
    assert caplog.text.count("not writing resolver_output_file") == int(dry_run)
