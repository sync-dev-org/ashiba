"""Locate, read, and validate consumer settings."""

import json
import os
import platform
import re
import sys
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

from ashiba.errors import SettingsError

__all__ = [
    "Settings",
    "RecipeArchive",
    "BinaryRestore",
    "load_settings",
    "load_sdist_settings",
]

_RECIPE_DIRECTORY = "ashiba-recipes"
_PLATFORMS = ("linux-x86_64", "windows-x86_64", "macos-aarch64")
_SYSTEMS = {"linux": "linux", "win32": "windows", "darwin": "macos"}
# platform.machine() spellings, compared in lower case, to platform name CPUs.
_CPUS = {
    "x86_64": "x86_64",
    "amd64": "x86_64",
    "arm64": "aarch64",
    "aarch64": "aarch64",
}

_CHOICES = {
    "mode": ("development", "offline", "release"),
    "stage": ("recipes", "fetch", "install", "all"),
    "purpose": ("wheel", "cpp", "test"),
}
_BUILD_CHOICES = (
    "mode",
    "stage",
    "host-profile",
    "build-profile",
    "output",
    "baseline",
    "conan-home",
    "package-storage",
    "remote-binaries",
)
_KEYS = {
    "consumer",
    "lockfile",
    "host-profile",
    "build-profile",
    "output",
    "mode",
    "stage",
    "options",
    "conf",
    "recipes",
    "binaries",
    "conan-version",
    "baseline",
    "conan-home",
    "package-storage",
    "remote-binaries",
    "remotes",
}


@dataclass(frozen=True)
class RecipeArchive:
    """Named recipes, their archive, and the checksum required before extraction."""

    location: str | Path
    sha256: str
    names: tuple[str, ...]
    include_sdist: bool = False


@dataclass(frozen=True)
class BinaryRestore:
    """The consumer's binary catalog, its checksum, and the tool revision."""

    repository: str
    catalog_tag: str
    tool_commit: str
    catalog_sha256: str


@dataclass(frozen=True)
class Settings:
    """Validated inputs shared by the preparation and entry point modules."""

    config_file: Path
    purpose: str
    conan_version: str
    consumer: Path
    lockfile: Path
    host_profile: str
    build_profile: str
    options: Mapping[str, str]
    conf: Mapping[str, str]
    recipes: RecipeArchive | None
    binaries: BinaryRestore | None
    mode: str
    stage: str
    output: Path
    baseline: Path | None = None
    conan_home: Path | None = None
    package_storage: Path | None = None
    remote_binaries: bool = False
    remotes: tuple[str, ...] = ("conancenter",)

    @property
    def recipe_directory(self) -> Path:
        """The recipe location shared by sdist creation and extracted builds."""
        return self.config_file.parent / _RECIPE_DIRECTORY


def load_settings(
    project: str | Path,
    *,
    purpose: str = "wheel",
    overrides: Mapping[str, object] | None = None,
    environ: Mapping[str, str] | None = None,
) -> Settings:
    """Read a project directory or an explicit configuration file without writing.

    ``overrides`` uses the TOML key names for build choices. Relative paths,
    including environment and argument paths, are based on the config directory.
    External archive declarations instead use their own directory.
    """
    _choice(purpose, "purpose")
    file, document = _find_config(Path(project).resolve())
    is_python = file.name == "pyproject.toml"
    values = _project_values(file, document, purpose)
    version = _conan_version(document, values, is_python)

    environment = os.environ if environ is None else environ
    runtime_values = {}
    for key in _BUILD_CHOICES:
        name = "ASHIBA_" + key.upper().replace("-", "_")
        if name in environment:
            runtime_values[key] = environment[name]
    if overrides is not None:
        _known_keys(overrides, set(_BUILD_CHOICES))
        runtime_values.update(overrides)
    values.update(runtime_values)
    build_profile_key = "build-profile" if "build-profile" in values else "host-profile"

    root = file.parent
    from_sdist = _is_extracted_sdist(file)
    recipes = _recipes(values.get("recipes"), root, from_sdist=from_sdist)
    binaries = _binaries(values.get("binaries"), root, from_sdist=from_sdist)
    return Settings(
        config_file=file,
        purpose=purpose,
        conan_version=version,
        consumer=_path(
            _text(values, "consumer"),
            root,
            "consumer",
            required=True,
            from_sdist=from_sdist,
        ),
        lockfile=_path(
            _text(values, "lockfile"),
            root,
            "lockfile",
            required=True,
            kind="file",
            from_sdist=from_sdist,
        ),
        host_profile=_profile(
            _text(values, "host-profile"),
            root,
            "host-profile",
            from_sdist=from_sdist and "host-profile" not in runtime_values,
        ),
        build_profile=_profile(
            _text(values, build_profile_key),
            root,
            "build-profile",
            from_sdist=from_sdist and build_profile_key not in runtime_values,
        ),
        options=_conan_values(values.get("options", {}), "options"),
        conf=_conan_values(values.get("conf", {}), "conf"),
        recipes=recipes,
        binaries=binaries,
        mode=_choice(values.get("mode", "development"), "mode"),
        stage=_choice(values.get("stage", "all"), "stage"),
        output=_path(_text(values, "output"), root, "output", kind="directory"),
        baseline=_optional_path(
            values,
            "baseline",
            root,
            "file",
            from_sdist=from_sdist and "baseline" not in runtime_values,
        ),
        conan_home=_optional_path(values, "conan-home", root, "directory"),
        package_storage=_optional_path(values, "package-storage", root, "directory"),
        remote_binaries=_boolean(
            values.get("remote-binaries", False), "remote-binaries"
        ),
        remotes=_remote_names(values.get("remotes", ["conancenter"])),
    )


def load_sdist_settings(project: str | Path) -> Settings | None:
    """Load preparation inputs only when the project requests recipe inclusion."""
    found = _find_config(Path(project).resolve(), required=False)
    if found is None:
        return None
    file, document = found
    values = _project_values(file, document, "wheel")
    if values.get("recipes") is None:
        return None
    declaration, _ = _declaration(
        values["recipes"], file.parent, "recipes", from_sdist=_is_extracted_sdist(file)
    )
    return load_settings(file) if _include_sdist(declaration) else None


def _is_extracted_sdist(file: Path) -> bool:
    return file.name == "pyproject.toml" and (file.parent / "PKG-INFO").is_file()


def _project_values(file: Path, document: dict, purpose: str) -> dict:
    is_python = file.name == "pyproject.toml"
    if is_python:
        tool = _table(document.get("tool", {}), "tool")
        values = _table(tool.get("ashiba"), "tool.ashiba")
    else:
        values = document
    _known_keys(values, _KEYS | {"purposes", "platforms"})
    purposes = _table(values.get("purposes", {}), "purposes")
    _known_keys(purposes, set(_CHOICES["purpose"]))
    selected = _table(purposes.get(purpose, {}), f"purposes.{purpose}")
    _known_keys(selected, (_KEYS - {"conan-version"}) | {"platforms"})
    current = (
        _current_platform()
        if "platforms" in values or "platforms" in selected
        else None
    )
    prefix = "tool.ashiba." if is_python else ""
    base = {k: v for k, v in values.items() if k != "purposes"}
    return _platform_values(base, prefix, current) | _platform_values(
        selected, f"{prefix}purposes.{purpose}.", current
    )


def _current_platform() -> str:
    machine = platform.machine()
    name = f"{_SYSTEMS.get(sys.platform)}-{_CPUS.get(machine.lower())}"
    if name in _PLATFORMS:
        return name
    _fail(
        f"unsupported platform for platform settings: {sys.platform}/{machine}",
        f"use a supported platform: {', '.join(_PLATFORMS)}",
    )


def _platform_values(values: dict, prefix: str, current: str | None) -> dict:
    result = {k: v for k, v in values.items() if k != "platforms"}
    if "platforms" not in values:
        return result
    scope = f"{prefix}platforms"
    rows = _table(values["platforms"], scope)
    for name, row in rows.items():
        if name not in _PLATFORMS:
            _fail(
                f"unknown platform {name} in {scope}",
                f"use platform table names: {', '.join(_PLATFORMS)}",
            )
        _table(row, f"{scope}.{name}")
        for nested in ("platforms", "purposes"):
            if nested in row:
                _fail(
                    f"{scope}.{name} cannot contain {nested}",
                    "place platform rows only in the base or purpose table",
                )
        _known_keys(row, _KEYS - {"conan-version"})
    if current not in rows:
        _fail(
            f"{scope} has no row for the current platform {current}",
            f"add [{scope}.{current}]; leave it empty to inherit this scope's values",
        )
    return result | rows[current]


def _fail(reason: str, action: str = "correct the named setting in the input file"):
    raise SettingsError("read settings", reason, action)


def _boolean(value: object, key: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value in ("0", "1"):
        return value == "1"
    _fail(
        f"{key} must be a boolean",
        f"set {key} to true/false or ASHIBA_{key.upper().replace('-', '_')} to 1/0",
    )


def _remote_names(value: object) -> tuple[str, ...]:
    if not (
        isinstance(value, list)
        and value
        and all(isinstance(name, str) and name.strip() for name in value)
        and len(set(value)) == len(value)
    ):
        _fail(
            "remotes must be a nonempty list of distinct nonempty strings",
            "list the Conan remote names to use in remotes",
        )
    return tuple(value)


def _optional_path(
    values: dict, key: str, root: Path, kind: str, *, from_sdist: bool = False
) -> Path | None:
    if key not in values:
        return None
    return _path(
        _text(values, key),
        root,
        key,
        required=kind == "file",
        kind=kind,
        from_sdist=from_sdist,
    )


def _table(value: object, key: str) -> dict:
    if not isinstance(value, dict):
        _fail(f"{key} must be a table")
    return value


def _known_keys(values: Mapping, allowed: set[str]) -> None:
    for key in values:
        if key not in allowed:
            _fail(f"unknown setting {key}", "use a documented setting name")


def _text(values: Mapping, key: str) -> str:
    value = values.get(key)
    if not isinstance(value, str) or not value.strip():
        _fail(f"{key} must be a nonempty string")
    return value


def _choice(value: object, key: str) -> str:
    if value not in _CHOICES[key]:
        _fail(f"{key} is invalid", f"choose one {key}: {', '.join(_CHOICES[key])}")
    return value


def _read_document(file: Path) -> dict:
    suffix = file.suffix.lower()
    if suffix not in (".json", ".toml"):
        _fail(f"unsupported declaration format: {file}", "use a JSON or TOML file")
    try:
        contents = file.read_text(encoding="utf-8")
        value = json.loads(contents) if suffix == ".json" else tomllib.loads(contents)
    except (OSError, ValueError) as error:
        raise SettingsError(
            "read settings",
            f"cannot read input file: {file}",
            "make the file readable and correct its JSON or TOML syntax",
        ) from error
    return _table(value, str(file))


def _find_config(project: Path, *, required=True) -> tuple[Path, dict] | None:
    if not project.is_dir():
        return project, _read_document(project)
    pyproject = project / "pyproject.toml"
    if pyproject.is_file():
        document = _read_document(pyproject)
        tool = document.get("tool", {})
        if isinstance(tool, dict) and "ashiba" in tool:
            return pyproject, document
    standalone = project / "ashiba.toml"
    if standalone.is_file():
        return standalone, _read_document(standalone)
    if not required:
        return None
    _fail(
        f"no ashiba inputs in {pyproject} or {standalone}",
        "add [tool.ashiba] to pyproject.toml or create ashiba.toml",
    )


def _conan_version(document: dict, values: dict, is_python: bool) -> str:
    if not is_python:
        version = values.get("conan-version")
        if not isinstance(version, str) or not re.fullmatch(r"\d+\.\d+\.\d+", version):
            _fail("conan-version must be X.Y.Z", "set conan-version to an exact X.Y.Z")
        return version
    if "conan-version" in values:
        _fail(
            "conan-version belongs in build-system.requires for a Python project",
            "keep one conan==X.Y.Z pin in build-system.requires",
        )
    build = _table(document.get("build-system", {}), "build-system")
    requires = build.get("requires", [])
    if not isinstance(requires, list) or any(not isinstance(r, str) for r in requires):
        _fail("Conan build-system.requires must be a list of requirement strings")
    pins = [
        r.strip()
        for r in requires
        if re.match(r"(?i)^conan(?=\s*(?:\[|[<>=!~;@]|$))", r.strip())
    ]
    pin = (
        re.fullmatch(r"(?i)conan\s*==\s*(\d+\.\d+\.\d+)", pins[0])
        if len(pins) == 1
        else None
    )
    if pin is None:
        _fail(
            "one exact Conan version is required",
            "add one conan==X.Y.Z to build-system.requires",
        )
    return pin[1]


def _exists(path: Path) -> bool:
    # Path.exists() hides stat errors differently across Python versions; only a
    # missing entry or a non-directory component means the path is absent.
    try:
        os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    return True


def _path(
    value: str,
    root: Path,
    key: str,
    *,
    required: bool = False,
    kind: str | None = None,
    from_sdist: bool = False,
) -> Path:
    try:
        relative = Path(value)
        parts = relative.parts
        bundled = None
        if required and parts[:1] == ("..",):
            while parts[:1] == ("..",):
                parts = parts[1:]
            bundled = root.joinpath(*parts)
        if from_sdist and bundled is not None:
            resolved = bundled.resolve()
            if not resolved.is_relative_to(root):
                _fail(
                    f"{key} path leaves the sdist: {bundled}",
                    "include the input in the sdist",
                )
        else:
            resolved = (root / relative).resolve()
            if bundled is not None and not _exists(resolved):
                fallback = bundled.resolve()
                if _exists(fallback):
                    resolved = fallback
        if required and not _exists(resolved):
            _fail(
                f"{key} path does not exist: {resolved}",
                "include the input in the sdist"
                if from_sdist and bundled is not None
                else "provide the file at the declared path",
            )
        if _exists(resolved) and (
            (kind == "file" and not resolved.is_file())
            or (kind == "directory" and not resolved.is_dir())
        ):
            _fail(f"{key} must refer to a {kind}: {resolved}")
        if kind == "directory" and not _exists(resolved):
            parent = resolved.parent
            while not _exists(parent) and parent != parent.parent:
                parent = parent.parent
            if not parent.is_dir():
                _fail(
                    f"{key} parent is not a directory: {parent}",
                    f"set {key} to a path below an existing directory",
                )
        return resolved
    except (ValueError, OSError, RuntimeError) as error:
        raise SettingsError(
            "read settings",
            f"cannot resolve or inspect {key} path",
            f"set {key} to a valid path with accessible parent directories",
        ) from error


def _profile(value: str, root: Path, key: str, *, from_sdist: bool) -> str:
    if "/" in value or "\\" in value or value.startswith("."):
        return str(
            _path(value, root, key, required=True, kind="file", from_sdist=from_sdist)
        )
    return value


def _conan_values(value: object, key: str) -> Mapping[str, str]:
    table = _table(value, key)
    result = {}
    for name, scalar in table.items():
        if not name or not isinstance(scalar, (str, bool, int, float)):
            _fail(f"{key} must map nonempty names to scalar values")
        result[name] = str(scalar)
    return MappingProxyType(result)


def _declaration(
    value: object, root: Path, key: str, *, from_sdist: bool
) -> tuple[dict, Path]:
    if isinstance(value, str):
        file = _path(
            value, root, key, required=True, kind="file", from_sdist=from_sdist
        )
        return _read_document(file), file.parent
    return _table(value, key), root


def _recipes(value: object, root: Path, *, from_sdist: bool) -> RecipeArchive | None:
    if value is None:
        return None
    declaration, base = _declaration(value, root, "recipes", from_sdist=from_sdist)
    _known_keys(declaration, {"location", "sha256", "names", "include-sdist"})
    location = _text(declaration, "location")
    checksum = _text(declaration, "sha256")
    if not re.fullmatch(r"[0-9a-fA-F]{64}", checksum):
        _fail(
            "recipes.sha256 must be a SHA-256 hex digest",
            "record the archive's SHA-256 digest",
        )
    names = declaration.get("names")
    valid_names = (
        isinstance(names, list)
        and bool(names)
        and all(isinstance(name, str) and name.strip() for name in names)
        and len(set(names)) == len(names)
    )
    if not location.startswith(("https://", "http://")):
        bundled = valid_names and all(
            (root / _RECIPE_DIRECTORY / name / "conanfile.py").is_file()
            for name in names
        )
        location = _path(
            location, base, "recipes.location", required=not bundled, kind="file"
        )
    if not valid_names:
        _fail(
            "recipes.names must be a nonempty list of distinct nonempty names",
            "list the recipe names contained in the archive in recipes.names",
        )
    return RecipeArchive(
        location, checksum.lower(), tuple(names), _include_sdist(declaration)
    )


def _include_sdist(declaration: dict) -> bool:
    value = declaration.get("include-sdist", False)
    if not isinstance(value, bool):
        _fail(
            "recipes.include-sdist must be a boolean", "set include-sdist to true/false"
        )
    return value


def _binaries(value: object, root: Path, *, from_sdist: bool) -> BinaryRestore | None:
    if value is None:
        return None
    declaration, _ = _declaration(value, root, "binaries", from_sdist=from_sdist)
    _known_keys(
        declaration, {"repository", "catalog-tag", "tool-commit", "catalog-sha256"}
    )
    repository = _text(declaration, "repository")
    catalog_tag = _text(declaration, "catalog-tag")
    tool_commit = _text(declaration, "tool-commit")
    checksum = _text(declaration, "catalog-sha256")
    if not re.fullmatch(r"[0-9a-fA-F]{64}", checksum):
        _fail(
            "binaries.catalog-sha256 must be a SHA-256 hex digest",
            "record the catalog's SHA-256 digest",
        )
    return BinaryRestore(
        repository=repository,
        catalog_tag=catalog_tag,
        tool_commit=tool_commit,
        catalog_sha256=checksum.lower(),
    )
