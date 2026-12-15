"""Conan and GitHub CLI operations with private, short-lived credentials."""

import fnmatch
import json
import ntpath
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

from ashiba.errors import AshibaError

if os.name != "nt":
    import pwd

__all__ = ["Conan", "checked_conan", "build_environment"]

_WINDOWS = os.name == "nt"
_GIT_VARIABLES = {
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_CEILING_DIRECTORIES",
}

_GITHUB_ASSET = re.compile(
    r"https://api\.github\.com/repos/[^/]+/[^/]+/releases/assets/[0-9]+"
)
_TOKEN_VARIABLES = {
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
}
_FETCH_ACTION = "check gh authentication, archive access and network, then retry"
# The whole line the pinned importer writes when the declared catalog digest
# differs. Only the two digests are taken from the importer's diagnostics.
_CATALOG_MISMATCH = re.compile(
    r"Binary cache restore failed: catalog SHA-256 mismatch: "
    r"expected ([0-9a-fA-F]{64}), actual ([0-9a-fA-F]{64})"
)
_CONAN_LOGIN_VARIABLE = re.compile(
    r"(?:CONAN_LOGIN_USERNAME|CONAN_PASSWORD)(?:_.+)?", re.DOTALL
)
_CONAN_AUTH_FILES = (
    "source_credentials.json",
    "credentials.json",
    "extensions/plugins/auth_source.py",
    "extensions/plugins/auth_remote.py",
)
# "config home" must report one UTF-8 line. Surrogates cannot be encoded,
# and a replacement character can indicate a decoding error in _run.
_INVALID_HOME_CHARACTER = re.compile(r"[\r\n\0\ufffd\ud800-\udfff]")


def _run(
    command: list[str] | str,
    environment: Mapping[str, str],
    *,
    timeout: int | None = 300,
    **run_options,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        command,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=timeout,
        **run_options,
    )


def _query_conan_home(
    executable: str, environment: Mapping[str, str], *, cwd: str | Path | None
) -> Path | None:
    # Probe diagnostics stay out of both user-facing errors and failure logs.
    try:
        result = _run([executable, "config", "home"], environment, cwd=cwd)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    location = result.stdout.removesuffix("\n")
    if result.returncode or _INVALID_HOME_CHARACTER.search(location):
        return None
    home = Path(location)
    return home if home.is_absolute() else None


def _expand_conan_home(value: str, environment: Mapping[str, str]) -> str:
    if _WINDOWS:
        # Python's Windows expanduser uses USERPROFILE or HOMEDRIVE/HOMEPATH.
        profile = environment.get("USERPROFILE")
        if profile is None:
            if "HOMEPATH" not in environment:
                return value
            profile = ntpath.join(
                environment.get("HOMEDRIVE", ""), environment["HOMEPATH"]
            )
        user, *suffix = re.split(r"(?=[\\/])", value[1:], maxsplit=1)
        current_user = environment.get("USERNAME")
        if user and user != current_user:
            if current_user != ntpath.basename(profile):
                return value
            profile = ntpath.join(ntpath.dirname(profile), user)
        return profile + "".join(suffix)

    user, separator, suffix = value.partition("/")
    if user != "~":
        return os.path.expanduser(value)
    home = environment.get("HOME")
    if home is None:
        try:
            home = pwd.getpwuid(os.getuid()).pw_dir
        except KeyError:
            return value
    return (home.rstrip("/") + separator + suffix) or "/"


def _conan_home_entry_exists(path: Path) -> bool:
    try:
        path.stat()
    except FileNotFoundError:
        return False
    return True


def _can_log_conan_failure(
    command: list[str], environment: Mapping[str, str], *, cwd: str | Path | None
) -> bool:
    if any(
        _CONAN_LOGIN_VARIABLE.fullmatch(key.upper() if _WINDOWS else key)
        for key in environment
    ):
        return False
    executable = command[0]
    home = _query_conan_home(executable, environment, cwd=cwd)
    try:
        if home is None or not stat.S_ISDIR(home.stat().st_mode):
            return False
        if any(_conan_home_entry_exists(home / entry) for entry in _CONAN_AUTH_FILES):
            return False
        if "--no-remote" in command[1:] or not _conan_home_entry_exists(
            home / ".conan.db"
        ):
            return True
        users = _run(
            [executable, "remote", "list-users", "--format=json"], environment, cwd=cwd
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    if users.returncode:
        return False
    try:
        remotes = json.loads(users.stdout)
    except (ValueError, RecursionError):
        return False
    return (
        isinstance(remotes, list)
        and bool(remotes)
        and all(
            isinstance(remote, dict)
            and isinstance(remote.get("name"), str)
            and bool(remote["name"])
            and remote.get("authenticated") is False
            and "user_name" in remote
            and remote["user_name"] is None
            for remote in remotes
        )
    )


def _execute(
    command: list[str] | str,
    environment: Mapping[str, str],
    operation: str,
    next_action: str,
    *,
    check: bool = True,
    timeout: int | None = 300,
    failure_log: Path | None = None,
    **run_options,
) -> subprocess.CompletedProcess:
    try:
        result = _run(command, environment, timeout=timeout, **run_options)
    except (OSError, subprocess.SubprocessError):
        raise AshibaError(
            operation, "external command could not complete", next_action
        ) from None
    if check and result.returncode:
        if (
            failure_log is not None
            and isinstance(command, list)
            and _can_log_conan_failure(command, environment, cwd=run_options.get("cwd"))
        ):
            try:
                failure_log.parent.mkdir(parents=True, exist_ok=True)
                failure_log.write_text(
                    result.stdout + "\n" + result.stderr, encoding="utf-8"
                )
            except OSError:
                raise AshibaError(
                    operation,
                    f"external command failed; cannot write log {failure_log}",
                    f"make the log directory writable, then {next_action}",
                ) from None
            raise AshibaError(
                operation,
                f"external command failed; Conan output is in {failure_log}",
                f"read the Conan log, then {next_action}",
            )
        # Authentication output, including error bodies, must remain private.
        raise AshibaError(operation, "external command failed", next_action)
    return result


def _dependency_environment(environ: Mapping[str, str]) -> dict[str, str]:
    return {
        k: v for k, v in environ.items() if k not in _TOKEN_VARIABLES | _GIT_VARIABLES
    }


def _storage_action(home: Path) -> str:
    return (
        f"check {home / 'global.conf'} and correct or remove core.cache:storage_path "
        "if it is unusable, or select another Conan home"
    )


def _json_result(result, operation: str, action: str):
    try:
        return json.loads(result.stdout)
    except (ValueError, TypeError):
        raise AshibaError(
            operation, "external command returned invalid JSON", action
        ) from None


def build_environment(
    output: Path | None,
    *,
    kind: str = "build",
    environ: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Activate a Conan environment in a child without changing the caller.

    With no output, return only the safe base environment for a supplied toolchain.
    Windows uses the aggregate batch script, including MSVC once for builds.
    """
    if kind not in ("build", "run"):
        raise AshibaError(
            "select Conan environment",
            "unsupported environment kind",
            'set kind to "build" or "run"',
        )
    environment = _dependency_environment(os.environ if environ is None else environ)
    if output is None:
        return environment
    dump = "import json, os; print(json.dumps(dict(os.environ)))"
    operation = f"read {kind} environment"
    action = (
        f"check Conan's generated conan{kind} script, then regenerate the directory "
        "with conan install or ashiba prepare"
    )
    if _WINDOWS:
        command = (
            f'call "{output / f"conan{kind}.bat"}" >nul && '
            + subprocess.list2cmdline([sys.executable, "-c", dump])
        )
        result = _execute(
            command,
            environment,
            operation,
            action,
            shell=True,
        )
    else:
        activate = f". {shlex.quote(str(output / f'conan{kind}.sh'))} >/dev/null"
        result = _execute(
            [
                "/bin/sh",
                "-c",
                f"{activate} && {shlex.quote(sys.executable)} -c {shlex.quote(dump)}",
            ],
            environment,
            operation,
            action,
        )
    value = _json_result(result, operation, action)
    if not isinstance(value, dict) or any(
        not isinstance(k, str) or not isinstance(v, str) for k, v in value.items()
    ):
        raise AshibaError(
            operation, "activation returned no environment mapping", action
        )
    return _dependency_environment(value)


def _absolute_path_entry(entry: str) -> str:
    path = Path(entry)
    if path.is_absolute():
        return entry
    # Windows resolves drive-relative entries against that drive's cwd.
    # On POSIX, collapsing ".." after a symlink can change the search directory.
    return os.path.abspath(entry) if _WINDOWS else str(path.absolute())


def _requires_token(location: str) -> bool:
    return _GITHUB_ASSET.fullmatch(location) is not None


def _restoration_failure(stderr: str, action: str) -> AshibaError:
    """Name a catalog digest mismatch without repeating the importer's text."""
    for line in stderr.splitlines():
        mismatch = _CATALOG_MISMATCH.fullmatch(line)
        if mismatch:
            declared, actual = mismatch.groups()
            return AshibaError(
                "restore dependency binaries",
                "catalog SHA-256 differs from binaries.catalog-sha256 "
                f"(declared {declared}, actual {actual})",
                "set binaries.catalog-tag and binaries.catalog-sha256 to values "
                "of the same binary generation, then retry ashiba prepare",
            )
    # Other importer diagnostics may carry GitHub responses and stay private.
    return AshibaError("restore dependency binaries", "external command failed", action)


@dataclass(frozen=True)
class Conan:
    """Operations on one checked CLI and its token-free process environment.

    Obtain this value with ``checked_conan``. Reuse it for later preparation
    steps so they operate on the same Conan home and package storage.
    """

    executable: str
    environment: Mapping[str, str]
    _output: Path

    @staticmethod
    def validate_home(home: str | Path, source: str) -> None:
        """Reject an unverifiable home before even --version can create it."""
        value = str(home)
        if _INVALID_HOME_CHARACTER.search(value):
            raise AshibaError(
                "select Conan home",
                f"cannot verify the Conan home from {source} ({value!a})",
                f"set {source} to a single-line UTF-8 path without NUL or U+FFFD",
            )

    @staticmethod
    def home_from_environment(
        environment: Mapping[str, str], *, allow_invalid: bool = False
    ) -> str | None:
        """Expand and validate CONAN_HOME while preserving its path spelling."""
        value = environment.get("CONAN_HOME")
        if value is None:
            return None
        if value.startswith("~"):
            value = _expand_conan_home(value, environment)
        if Path(value).is_absolute():
            if not allow_invalid:
                Conan.validate_home(value, "CONAN_HOME")
            return value
        if allow_invalid:
            return None
        raise AshibaError(
            "select Conan home",
            "CONAN_HOME is empty or does not expand to an absolute path",
            "set CONAN_HOME to an absolute path or a path beginning with ~",
        )

    def effective_home(self) -> Path | None:
        """Ask this CLI which Conan home it uses in the current directory."""
        return _query_conan_home(self.executable, self.environment, cwd=None)

    def restore_binaries(
        self,
        graph: tuple[str, ...],
        output: Path,
        *,
        repository: str,
        catalog_tag: str,
        catalog_sha256: str,
        tool_commit: str,
        baseline: Path,
        environ: Mapping[str, str] | None = None,
    ) -> dict:
        """Delegate binary selection and verification to the pinned public tool.

        GitHub credentials live only in a dedicated directory for this operation.
        The importer and its Conan children receive no token environment variables.
        """
        action = (
            "check binaries.repository, catalog-tag, catalog-sha256, tool-commit, "
            "baseline and gh authentication; retry ashiba prepare"
        )
        if not re.fullmatch(
            r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository
        ) or not re.fullmatch(r"[0-9a-f]{40}", tool_commit):
            raise AshibaError(
                "fetch binary tool", "repository or full tool commit is invalid", action
            )
        if not re.fullmatch(r"[0-9a-fA-F]{64}", catalog_sha256):
            raise AshibaError("fetch binary tool", "catalog SHA-256 is invalid", action)
        try:
            with tempfile.TemporaryDirectory(
                prefix=".binary-download-", dir=output
            ) as temporary:
                work = Path(temporary)
                credentials = work / "gh"
                credentials.mkdir(mode=0o700)
                authentication = _execute(
                    ["gh", "auth", "token"],
                    os.environ if environ is None else environ,
                    "fetch binary tool",
                    action,
                    timeout=30,
                )
                token = authentication.stdout.strip()
                if not token:
                    raise AshibaError(
                        "fetch binary tool",
                        "gh returned no authentication token",
                        action,
                    )
                descriptor = os.open(
                    credentials / "hosts.yml",
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                    0o600,
                )
                with os.fdopen(descriptor, "w", encoding="utf-8") as destination:
                    json.dump(
                        {"github.com": {"oauth_token": token, "git_protocol": "https"}},
                        destination,
                    )
                environment = {
                    **self.environment,
                    "GH_CONFIG_DIR": str(credentials),
                    "GH_PROMPT_DISABLED": "1",
                }
                downloaded = _execute(
                    [
                        "gh",
                        "api",
                        "-H",
                        "Accept: application/vnd.github.raw+json",
                        f"repos/{repository}/contents/tools/binary_cache.py?ref={tool_commit}",
                    ],
                    environment,
                    "fetch binary tool",
                    action,
                )
                importer = work / "binary_cache.py"
                importer.write_text(downloaded.stdout, encoding="utf-8")
                result = _execute(
                    [
                        sys.executable,
                        str(importer),
                        "restore",
                        "--conan",
                        self.executable,
                        "--conan-home",
                        self.environment["CONAN_HOME"],
                        "--repository",
                        repository,
                        "--baseline",
                        str(baseline),
                        "--catalog-tag",
                        catalog_tag,
                        "--catalog-sha256",
                        catalog_sha256.lower(),
                        "--tool-commit",
                        tool_commit,
                        "--",
                        *graph,
                    ],
                    environment,
                    "restore dependency binaries",
                    action,
                    check=False,
                    timeout=None,
                )
                if result.returncode:
                    raise _restoration_failure(result.stderr, action)
                if token in result.stdout:
                    raise AshibaError(
                        "restore dependency binaries",
                        "importer returned credential-bearing output",
                        action,
                    )
                report = _json_result(result, "restore dependency binaries", action)
                if (
                    not isinstance(report, dict)
                    or report.get("schema") != 1
                    or not isinstance(report.get("restored"), list)
                    or not isinstance(report.get("misses"), list)
                ):
                    raise AshibaError(
                        "restore dependency binaries",
                        "importer returned no restoration report",
                        action,
                    )
                return report
        except OSError:
            raise AshibaError(
                "restore dependency binaries",
                "cannot write temporary restoration files",
                action,
            ) from None

    def _effective_storage(self, home: Path) -> Path:
        operation = "check Conan package storage"
        action = _storage_action(home)
        result = _execute(
            [
                self.executable,
                "config",
                "show",
                "core.cache:storage_path",
                "--format=json",
            ],
            self.environment,
            operation,
            action,
        )
        configuration = _json_result(result, operation, action)
        if not isinstance(configuration, dict) or not isinstance(
            configuration.get("core.cache:storage_path"), (str, type(None))
        ):
            raise AshibaError(operation, "Conan returned no package storage", action)
        return Path(
            configuration.get("core.cache:storage_path") or home / "p"
        ).resolve()

    def configure_cache(
        self,
        storage: Path | None,
        *,
        remote_binaries: bool | None,
        remotes: tuple[str, ...] = (),
    ) -> Path:
        """Configure the cache and return its effective package storage.

        With no storage path, keep the one Conan already uses. With no remote
        policy, leave remote settings alone for offline and recipe-only stages.
        Otherwise Conan must select exactly the declared, enabled remotes before
        any recipe retrieval or remote policy changes.
        """
        action = "make the selected Conan home and package storage writable"
        try:
            home = Path(self.environment["CONAN_HOME"])
            current = self._effective_storage(home)
            storage = current if storage is None else storage.resolve()
            storage.mkdir(parents=True, exist_ok=True)
            if current != storage:
                conf = home / "global.conf"
                lines = (
                    conf.read_text(encoding="utf-8").splitlines()
                    if conf.exists()
                    else []
                )
                lines = [
                    line
                    for line in lines
                    if not re.match(r"\s*core\.cache:storage_path\s*=", line)
                ]
                conf.write_text(
                    "\n".join([*lines, f"core.cache:storage_path={storage}"]) + "\n",
                    encoding="utf-8",
                )
                current = self._effective_storage(home)
                if current != storage:
                    raise AshibaError(
                        "configure Conan package storage",
                        f"Conan uses {current} instead of the requested {storage}",
                        "correct or remove core.cache:storage_path in the overriding "
                        f"Conan configuration, such as {home / 'global_user.conf'}, "
                        "or select another Conan home",
                    )
        except (OSError, ValueError, KeyError):
            raise AshibaError(
                "configure Conan cache", "cannot configure package storage", action
            ) from None
        if remote_binaries is None:
            return storage
        operation = "configure Conan remotes"
        action = (
            "check the remotes in the selected Conan home, then retry ashiba prepare"
        )
        result = _execute(
            [self.executable, "remote", "list", "--format=json"],
            self.environment,
            operation,
            action,
        )
        available = _json_result(result, operation, action)
        if not isinstance(available, list) or any(
            not isinstance(r, dict) or not isinstance(r.get("name"), str)
            for r in available
        ):
            raise AshibaError(operation, "Conan returned no remote list", action)
        by_name = {remote["name"]: remote for remote in available}
        for name in remotes:
            remote = by_name.get(name)
            if remote is None or not remote.get("enabled", True):
                reason = "not configured" if remote is None else "disabled"
                raise AshibaError(
                    "check Conan remotes",
                    f"declared remote {name} is {reason}",
                    "add or enable the named remote with conan remote in the selected "
                    "Conan home, then retry ashiba prepare",
                )
        enabled = [r["name"] for r in available if r.get("enabled", True)]
        selected = set()
        unmatched = []
        for name in remotes:
            matches = {remote for remote in enabled if fnmatch.fnmatch(remote, name)}
            selected.update(matches)
            if not matches:
                unmatched.append(name)
        declared = set(remotes)
        if unmatched or selected != declared:
            raise AshibaError(
                "check Conan remotes",
                "Conan remote selection does not match the declaration; "
                f"declared names: {', '.join(remotes)}; "
                "unexpected matches: "
                f"{', '.join(sorted(selected - declared)) or 'none'}; "
                "unselected names: "
                f"{', '.join(sorted(declared - selected)) or 'none'}; "
                f"unmatched declarations: {', '.join(unmatched) or 'none'}",
                "rename remote registrations with conan remote rename or disable "
                "unintended remotes with conan remote disable in the selected Conan "
                "home, then retry ashiba prepare",
            )
        default_home = (
            Path(
                self.environment.get("HOME")
                or self.environment.get("USERPROFILE")
                or Path.home()
            )
            / ".conan2"
        )
        updates = [
            name
            for name in remotes
            if by_name[name].get("recipes_only", False) != (not remote_binaries)
        ]
        if home.resolve() == default_home.resolve() and updates:
            print(f"Updating remote binary settings in the default Conan home: {home}")
        for name in updates:
            _execute(
                [
                    self.executable,
                    "remote",
                    "update",
                    f"--recipes-only={not remote_binaries}",
                    "--",
                    name,
                ],
                self.environment,
                operation,
                action,
            )
        return storage

    def require_cached_tools(self, graph: tuple[str, ...]) -> None:
        """Reject missing CMake/Ninja binaries before dependency installation."""
        operation = "check build tool binaries"
        action = (
            "prepare compatible CMake/Ninja binary archives or cache entries "
            "with ashiba prepare"
        )
        result = _execute(
            [
                self.executable,
                "graph",
                "info",
                *graph,
                "--build=missing",
                "-c:a",
                "tools.graph:skip_binaries=False",
                "--format=json",
            ],
            self.environment,
            operation,
            action,
            failure_log=self._output / "logs" / "check-build-tool-binaries.log",
        )
        try:
            nodes = _json_result(result, operation, action)["graph"]["nodes"].values()
            missing = [
                str(n.get("ref"))
                for n in nodes
                if str(n.get("ref")).split("/", 1)[0] in ("cmake", "ninja")
                and n.get("binary") != "Cache"
            ]
        except (KeyError, TypeError, AttributeError):
            raise AshibaError(
                operation, "Conan returned no dependency graph", action
            ) from None
        if missing:
            raise AshibaError(
                operation,
                "required tool binaries are missing: " + ", ".join(missing),
                action,
            )

    def install(
        self, graph: tuple[str, ...], output: Path, *, offline: bool
    ) -> tuple[Path, Path, tuple[str, ...]]:
        """Return generators, the recorded graph and source-built package references."""
        operation = "install dependencies"
        action = (
            "prepare the cache with ashiba prepare --stage all, then retry the build"
        )
        # missing:<pattern> skips compatible binaries of the packages it may build.
        policy = "--build=never" if offline else "--build=missing"
        result = _execute(
            [
                self.executable,
                "install",
                *graph,
                "--output-folder",
                str(output),
                policy,
                "--format=json",
            ],
            self.environment,
            operation,
            action,
            timeout=None,
            failure_log=output / "logs" / "install-dependencies.log",
        )
        try:
            nodes = _json_result(result, operation, action)["graph"]["nodes"]
            folder = nodes["0"]["generators_folder"]
            if not isinstance(folder, str) or not folder:
                raise ValueError
            built_packages = tuple(
                sorted(
                    {
                        f"{node['ref']}:{node['package_id']}"
                        for node in nodes.values()
                        if node.get("binary") == "Build"
                    }
                )
            )
        except (KeyError, TypeError, ValueError, AttributeError):
            raise AshibaError(
                operation, "Conan returned an incomplete install graph", action
            ) from None
        graph_path = output / "install-graph.json"
        try:
            graph_path.write_text(result.stdout, encoding="utf-8", newline="")
        except OSError:
            raise AshibaError(
                "record install graph",
                "cannot write install-graph.json",
                "make the preparation output directory writable, then retry",
            ) from None
        return Path(folder), graph_path, built_packages

    def recipe_cached(self, reference: str) -> bool:
        """Check the local cache for an exact recipe revision without remotes."""
        result = _execute(
            [self.executable, "cache", "path", reference],
            self.environment,
            "check recipe cache",
            "check the Conan home and locked recipe reference",
            check=False,
        )
        return result.returncode == 0

    def recipe_folder(self, reference: str) -> Path:
        """Return the cache export directory for the exact locked revision."""
        action = "prepare the locked recipe with ashiba prepare --stage recipes"
        result = _execute(
            [self.executable, "cache", "path", reference],
            self.environment,
            "locate recipe export",
            action,
        )
        folder = Path(result.stdout.strip())
        if not result.stdout.strip() or not (folder / "conanfile.py").is_file():
            raise AshibaError(
                "locate recipe export",
                "Conan returned no recipe export directory",
                action,
            )
        return folder

    def recipe_source_folder(self, reference: str) -> Path | None:
        """Return the locked export sources, or None for an absent or empty folder."""
        operation = "locate recipe export sources"
        action = "prepare the locked recipe with ashiba prepare --stage recipes"
        result = _execute(
            [
                self.executable,
                "cache",
                "path",
                reference,
                "--folder",
                "export_source",
            ],
            self.environment,
            operation,
            action,
            check=False,
        )
        if result.returncode:
            # Conan's missing-folder diagnostic omits the recipe revision.
            recipe = reference.split("#", 1)[0]
            if (
                f"'export_sources' folder does not exist for the reference {recipe}"
                in result.stderr
            ):
                return None
            raise AshibaError(operation, "external command failed", action)
        if not result.stdout.strip():
            raise AshibaError(
                operation, "Conan returned no export source directory", action
            )
        folder = Path(result.stdout.strip())
        try:
            return folder if folder.is_dir() and any(folder.iterdir()) else None
        except OSError:
            raise AshibaError(
                operation, "cannot read the recipe export sources", action
            ) from None

    def export_recipe(self, folder: Path, reference: str) -> str:
        """Export the locked name/version and return Conan's actual reference."""
        match = re.fullmatch(
            r"([^/@#%\s]+)/([^/@#%\s]+)(?:@([^/#%\s]+)(?:/([^/#%\s]+))?)?#[^#%\s]+",
            reference,
        )
        action = "check the recipe contents and the consumer's locked reference"
        if match is None:
            raise AshibaError(
                "export recipe", "invalid locked recipe reference", action
            )
        name, version, user, channel = match.groups()
        arguments = ["--name", name, "--version", version]
        if user is not None:
            arguments += ["--user", user]
        if channel is not None:
            arguments += ["--channel", channel]
        result = _execute(
            [
                self.executable,
                "export",
                str(folder),
                *arguments,
                "--format=json",
                "--no-remote",
            ],
            self.environment,
            "export recipe",
            action,
            failure_log=self._output / "logs" / "export-recipe.log",
        )
        try:
            exported = json.loads(result.stdout)["reference"]
            if not isinstance(exported, str) or not exported:
                raise ValueError
        except (ValueError, KeyError, TypeError):
            raise AshibaError(
                "export recipe", "Conan returned no recipe reference", action
            ) from None
        return exported

    def fetch_archive(
        self,
        location: str,
        destination: Path,
        *,
        environ: Mapping[str, str] | None = None,
    ) -> Path:
        """Download an archive, erasing its dedicated credential home on exit.

        Only GitHub Release asset API URLs use ``gh auth token``. Other HTTP
        URLs download anonymously. Callers verify the declared checksum.
        """
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(
                prefix=".recipe-download-", dir=destination.parent
            ) as temporary:
                stage = Path(temporary).absolute()
                home, source = stage / "home", stage / "source"
                home.mkdir(mode=0o700)
                source.mkdir()
                # Conan resolves ./ paths from the .conanrc directory.
                (stage / ".conanrc").write_text(
                    f"conan_home=./{home.name}\n", encoding="ascii"
                )
                if _requires_token(location):
                    authentication = _execute(
                        ["gh", "auth", "token"],
                        os.environ if environ is None else environ,
                        "fetch recipe archive",
                        _FETCH_ACTION,
                        timeout=30,
                    )
                    token = authentication.stdout.strip()
                    if not token:
                        raise AshibaError(
                            "fetch recipe archive",
                            "gh returned no authentication token",
                            _FETCH_ACTION,
                        )
                    credentials = {
                        "credentials": [
                            {
                                "url": location,
                                "token": token,
                                "headers": {"Accept": "application/octet-stream"},
                            }
                        ]
                    }
                    descriptor = os.open(
                        home / "source_credentials.json",
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                        0o600,
                    )
                    with os.fdopen(descriptor, "w", encoding="utf-8") as output:
                        json.dump(credentials, output)
                (source / "conanfile.py").write_text(
                    "from conan import ConanFile\n"
                    "from conan.tools.files import download\n"
                    "class Archive(ConanFile):\n"
                    "    def source(self):\n"
                    f"        download(self, {location!r}, 'archive', retry=0)\n",
                    encoding="utf-8",
                )
                environment = {**self.environment, "CONAN_HOME": str(home)}
                if "PATH" in environment:
                    # Wrappers must still find tools relative to the caller's cwd.
                    environment["PATH"] = os.pathsep.join(
                        _absolute_path_entry(entry)
                        for entry in environment["PATH"].split(os.pathsep)
                    )
                _execute(
                    [self.executable, "source", str(source), "-vwarning"],
                    environment,
                    "fetch recipe archive",
                    _FETCH_ACTION,
                    cwd=stage,
                )
                shutil.rmtree(home)
                shutil.copyfile(source / "archive", destination)
        except OSError:
            raise AshibaError(
                "fetch recipe archive",
                "cannot store the downloaded archive",
                _FETCH_ACTION,
            ) from None
        return destination


def checked_conan(
    version: str,
    output: Path,
    *,
    environ: Mapping[str, str] | None = None,
    executable: Path | None = None,
    executable_label: str = "conan-executable override",
) -> Conan:
    """Check the exact CLI pin, with an output-local home when HOME is unwritable."""
    environment = _dependency_environment(os.environ if environ is None else environ)
    environment["PYTHONIOENCODING"] = "utf-8"
    home = Conan.home_from_environment(environment)
    operation = "check Conan version"
    if executable is None:
        action = f"install the pinned CLI with: uv tool install conan=={version}"
        command = shutil.which("conan", path=environment.get("PATH", os.defpath))
        if command is None:
            raise AshibaError(operation, "Conan CLI is unavailable", action)
        command = str(Path(command).absolute())
    else:
        command = str(executable)
        action = (
            f"set the {executable_label} ({executable}) to the absolute path "
            f"of a working Conan {version} executable"
        )
        if not executable.is_absolute():
            raise AshibaError(operation, "Conan executable path is relative", action)
        try:
            available = executable.is_file()
        except OSError:
            available = False
        if not available:
            raise AshibaError(operation, "Conan executable file is unavailable", action)
    if _WINDOWS:
        # Wrappers such as Meson's meson.cmd start "python" from PATH. Put it first
        # because a Microsoft Store alias named python.exe may already be there.
        environment["PATH"] = os.pathsep.join(
            filter(None, (os.path.dirname(sys.executable), environment.get("PATH")))
        )
    if home is None:
        user_home = Path(
            environment.get("HOME") or environment.get("USERPROFILE") or Path.home()
        )
        selected = user_home / ".conan2"
        if not os.access(user_home, os.W_OK):
            selected = output.resolve() / "home"
            home = str(selected)
    else:
        selected = Path(home)
    if home is not None:
        environment["CONAN_HOME"] = home
    # Conan opens the home's package storage even to print its version.
    result = _execute(
        [command, "--version"],
        environment,
        operation,
        f"{_storage_action(selected)}; if the home configuration is valid, {action}",
    )
    if result.stdout.strip() != f"Conan version {version}":
        raise AshibaError(
            operation,
            f"Conan CLI does not match pinned version {version}",
            action,
        )
    return Conan(command, MappingProxyType(environment), output.resolve())
