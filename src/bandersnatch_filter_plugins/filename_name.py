import logging
import re

from packaging.utils import InvalidWheelFilename, parse_wheel_filename

from bandersnatch.filter import FilterReleaseFilePlugin
from bandersnatch.utils import parse_version

logger = logging.getLogger("bandersnatch")


class ExcludePlatformFilter(FilterReleaseFilePlugin):
    """
    Filters releases based on regex patterns defined by the user.
    """

    name = "exclude_platform"

    _patterns: list[str] = []
    _python_patterns: list[str] = []
    _packagetypes: list[str] = []
    _architectures_excluded: list[str] = []

    # Any major or minor version, so a new Python release needs no change here
    _python_version = re.compile(r"py\d(\.\d+)?")

    _windowsPlatformTypes = [
        ".win32",
        "-win32",
        "win_amd64",
        "win-amd64",
        "win_arm64",
        "win-arm64",
    ]

    _linuxPlatformTypes = [
        "linux-i686",  # PEP 425
        "linux-x86_64",  # PEP 425
        "linux_armv7l",  # https://github.com/pypa/warehouse/pull/2010
        "linux_armv6l",  # https://github.com/pypa/warehouse/pull/2012
        "manylinux1_i686",  # PEP 513
        "manylinux1_x86_64",  # PEP 513
        "manylinux2010_i686",  # PEP 571
        "manylinux2010_x86_64",  # PEP 571
        "manylinux2014_x86_64",  # PEP 599
        "manylinux2014_i686",  # PEP 599
        "manylinux2014_aarch64",  # PEP 599
        "manylinux2014_armv7l",  # PEP 599
        "manylinux2014_ppc64",  # PEP 599
        "manylinux2014_ppc64le",  # PEP 599
        "manylinux2014_s390x",  # PEP 599
        "-manylinux_",  # PEP 600 (manylinux_<glibc-major>_<glibc-minor>_<arch>)
        "musllinux",  # PEP 656
    ]

    # Architecture keywords, so that a single architecture can be excluded
    # without excluding every file of its platform (e.g. keep x86_64 manylinux
    # wheels but drop aarch64 ones). They match the architecture at the end of
    # a platform tag on any OS, never a substring of the filename, so e.g.
    # `ppc64` does not match `ppc64le` and a project named `aarch64-tools` is kept.
    _architectures = [
        "aarch64",
        "arm64",
        "armv7l",
        "armv6l",
        "amd64",
        "x86_64",
        "i686",
        "ppc64",
        "ppc64le",
        "s390x",
        "riscv64",
        "loongarch64",
        "universal2",
        "win32",
    ]

    def initialize_plugin(self) -> None:
        """
        Initialize the plugin reading patterns from the config.
        """
        if (
            self._patterns
            or self._python_patterns
            or self._packagetypes
            or self._architectures_excluded
        ):
            logger.debug(
                "Skipping initialization of Exclude Platform plugin. "
                + "Already initialized"
            )
            return

        try:
            lines = self.blocklist["platforms"].splitlines()
        except KeyError:
            logger.error(f"Plugin {self.name}: missing platforms= setting")
            return

        # Leave out inline comments, as [blocklist] packages does
        tags = " ".join(line.partition("#")[0] for line in lines).split()

        for platform in tags:
            lplatform = platform.lower()

            if lplatform in ("windows", "win"):
                # PEP 425
                # see also setuptools/package_index.py
                self._patterns.extend(self._windowsPlatformTypes)
                # PEP 527
                self._packagetypes.extend(["bdist_msi", "bdist_wininst"])

            elif lplatform in ("macos", "macosx"):
                self._patterns.extend(["macosx_", "macosx-"])
                self._packagetypes.extend(["bdist_dmg"])

            elif lplatform == "freebsd":
                # concerns only very few files
                self._patterns.extend([".freebsd", "-freebsd"])

            elif lplatform == "linux":
                self._patterns.extend(self._linuxPlatformTypes)
                self._packagetypes.extend(["bdist_rpm"])

            elif self._python_version.fullmatch(lplatform):
                lversion = lplatform
                self._python_patterns.extend(parse_version(lversion))

            # check for platform specific architectures
            elif lplatform in self._architectures:
                self._architectures_excluded.append(lplatform)

            elif lplatform in self._windowsPlatformTypes:
                self._patterns.extend([lplatform])

            elif lplatform in self._linuxPlatformTypes:
                self._patterns.extend([lplatform])

            else:
                logger.warning(
                    f"Plugin {self.name}: ignoring unknown platform {platform!r}"
                )

        logger.info(
            f"Initialized {self.name} plugin with "
            + f"{self._patterns + self._python_patterns!r}"
            + (
                f" and architectures {self._architectures_excluded!r}"
                if self._architectures_excluded
                else ""
            )
        )

    def filter(self, metadata: dict) -> bool:
        """
        Returns False if file matches any of the filename patterns
        """
        file = metadata["release_file"]
        return not self._check_match(file)

    def _check_match(self, file_desc: dict) -> bool:
        """
        Check if a release version matches any of the specified patterns.

        Parameters
        ==========
        file_desc: Dict
            file description entry

        Returns
        =======
        bool:
            True if it matches, False otherwise.
        """

        # source dist: never filter out
        pt = file_desc.get("packagetype")
        if pt == "sdist":
            return False

        # Windows installer
        if pt in self._packagetypes:
            return True

        fn = file_desc["filename"]
        for i in self._patterns:
            if i in fn:
                return True

        excluded_python = any(i in fn for i in self._python_patterns)
        if excluded_python and not self._runs_on_other_pythons(fn):
            return True

        return any(
            self._matches_architecture(fn, arch)
            for arch in self._architectures_excluded
        )

    def _runs_on_other_pythons(self, filename: str) -> bool:
        """
        Check whether a wheel for an excluded Python also runs on another one.

        A stable ABI wheel is tagged with the oldest CPython it supports, so
        ``cp37-abi3`` also runs on every later version. ``py2.py3`` wheels run
        on both. Other binary files are built for a single Python version.
        """
        try:
            _, _, _, tags = parse_wheel_filename(filename)
        except InvalidWheelFilename:
            return False
        return any(
            tag.abi in ("abi3", "abi3t")
            or f"-{tag.interpreter}-" not in self._python_patterns
            for tag in tags
        )

    @staticmethod
    def _matches_architecture(filename: str, arch: str) -> bool:
        """
        Check whether a release file is built for ``arch``.

        Wheels are matched on the architecture at the end of each platform tag
        (``manylinux_2_17_aarch64``, ``macosx_11_0_arm64``, ``win_amd64``,
        ``win32``). Other binary files (eggs, ``bdist_dumb``, installers) have
        no parseable tag, so the architecture must be a whole ``-``/``_``/``.``
        delimited token after the project name. A substring is never enough.
        """
        if filename.endswith(".whl"):
            try:
                _, _, _, tags = parse_wheel_filename(filename)
            except InvalidWheelFilename:
                pass
            else:
                return any(
                    tag.platform == arch or tag.platform.endswith(f"_{arch}")
                    for tag in tags
                )
        # Skip the project name, which comes before the first "-"
        _, _, rest = filename.partition("-")
        return re.search(rf"(?<=[-_.]){re.escape(arch)}(?=[-_.]|$)", rest) is not None
