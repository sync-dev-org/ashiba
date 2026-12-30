"""Locate, read, and validate consumer settings."""

import json
import os
import platform
import re
import sys
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from types import MappingProxyType
from typing import Self

from ashiba.errors import SettingsError

__all__ = [
    "Settings",
    "RecipeArchive",
    "BinaryRestore",
    "load_settings",
    "load_sdist_settings",
    "SdistRecipeSettings",
    "load_sdist_recipe_settings",
    "recipe_platform",
    "conan_home_for_process",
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
_OVERRIDE_KEYS = {
    *_BUILD_CHOICES,
    "lockfile",
    "recipes",
    "conan-executable",
    "host-profile-overlays",
    "build-profile-overlays",
}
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
class _RecipeDeclaration:
    value: object
    root: Path
    from_sdist: bool
    from_override: bool = False

    @cached_property
    def document(self) -> tuple[dict, Path]:
        return _declaration(
            self.value,
            self.root,
            "recipes",
            from_sdist=self.from_sdist,
            from_override=self.from_override,
        )

    @cached_property
    def include_sdist(self) -> bool:
        return _include_sdist(self.document[0])

    @cached_property
    def archive(self) -> RecipeArchive:
        return _recipes(self.document[0], self.include_sdist)

    @cached_property
    def location(self) -> str | Path:
        location = self.archive.location
        if isinstance(location, str) and location.startswith(("https://", "http://")):
            return location
        _, base = self.document
        return _path(str(location), base, "recipes.location", kind="file")


@dataclass(frozen=True, init=False, repr=False, eq=False)
class _SelectedArchive(RecipeArchive):
    """Keep the selected declaration in Settings until its fields are used."""

    def __init__(self, *, source: _RecipeDeclaration | None = None, **fields):
        # dataclasses.replace supplies archive fields when copying this value.
        archive = RecipeArchive(**fields) if source is None else source
        object.__setattr__(self, "_input", archive)

    def __repr__(self) -> str:
        if isinstance(self._input, _RecipeDeclaration):
            return "RecipeArchive(<declaration>)"
        return repr(self._input)

    def __eq__(self, other: object):
        if isinstance(other, _SelectedArchive):
            return self._input == other._input
        if isinstance(other, RecipeArchive):
            return self._input == other
        return NotImplemented

    def __hash__(self) -> int:
        return hash(self._input)

    @property
    def include_sdist(self) -> bool:
        return self._input.include_sdist

    @property
    def location(self) -> str | Path:
        return self._input.location

    @property
    def names(self) -> tuple[str, ...]:
        return self._archive.names

    @property
    def sha256(self) -> str:
        return self._archive.sha256

    @property
    def _archive(self) -> RecipeArchive:
        if isinstance(self._input, _RecipeDeclaration):
            return self._input.archive
        return self._input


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
    conan_executable: Path | None = None
    host_profile_overlays: tuple[str, ...] = ()
    build_profile_overlays: tuple[str, ...] = ()
    # Keep the row used for diagnostics when a wrapper copies the settings.
    _platform: str | None = field(default=None, kw_only=True, repr=False, compare=False)
    _conan_home_spelling: tuple[Path, str] | None = field(
        default=None, kw_only=True, repr=False, compare=False
    )

    @property
    def recipe_directory(self) -> Path:
        """The recipe location shared by sdist creation and extracted builds."""
        return self.config_file.parent / _RECIPE_DIRECTORY


def recipe_platform(settings: Settings) -> str:
    """Name the platform or unqualified purpose selected for a wrapper or reader."""
    return settings._platform or settings.purpose


@dataclass(frozen=True)
class SdistRecipeSettings:
    """Wheel platform locks, their inclusion requests, and one export cache."""

    recipe_directory: Path
    platform_locks: Mapping[str, Path]
    recipe_archives: Mapping[str, RecipeArchive]
    platform: str
    conan_version: str
    mode: str
    output: Path
    conan_home: Path | None
    package_storage: Path | None
    conan_executable: Path | None = None
    _platform_remotes: Mapping[str, object] = field(kw_only=True, repr=False)
    _conan_home_spelling: tuple[Path, str] | None = field(
        default=None, kw_only=True, repr=False, compare=False
    )

    def remotes_for(self, platform: str) -> tuple[str, ...]:
        """Validate the target's remote names when its recipe needs a download."""
        return _remote_names(self._platform_remotes[platform])

    @classmethod
    def from_explicit(cls, settings: Settings | None, *, output: Path) -> Self | None:
        """Use a wrapper's resolved settings as the only target for this sdist."""
        if (
            settings is None
            or settings.recipes is None
            or not settings.recipes.include_sdist
        ):
            return None
        label = recipe_platform(settings)
        try:
            if not settings.recipes.names:
                return None
        except SettingsError as error:
            raise _platform_settings_error(label, error) from None
        return cls(
            recipe_directory=settings.recipe_directory,
            platform_locks=MappingProxyType({label: settings.lockfile}),
            recipe_archives=MappingProxyType({label: settings.recipes}),
            platform=label,
            conan_version=settings.conan_version,
            mode=settings.mode,
            output=output,
            conan_home=settings.conan_home,
            package_storage=settings.package_storage,
            conan_executable=settings.conan_executable,
            _platform_remotes=MappingProxyType({label: list(settings.remotes)}),
            _conan_home_spelling=settings._conan_home_spelling,
        )


def conan_home_for_process(settings: Settings | SdistRecipeSettings) -> str | None:
    """Return the configured path string to pass to Conan as CONAN_HOME."""
    home = settings.conan_home
    if home is None:
        return None
    spelling = settings._conan_home_spelling
    # A wrapper can replace the original Path when copying the settings.
    if spelling is not None and spelling[0] is home:
        return spelling[1]
    return str(home.absolute())


def load_settings(
    project: str | Path,
    *,
    purpose: str = "wheel",
    overrides: Mapping[str, object] | None = None,
    environ: Mapping[str, str] | None = None,
) -> Settings:
    """Read a project directory or an explicit configuration file without writing.

    ``overrides`` uses the TOML key names for build choices, lockfile and recipes.
    The Python-only ``conan-executable`` override takes an absolute path.
    ``host-profile-overlays`` and ``build-profile-overlays`` take ordered
    sequences of profile names or paths. Relative override paths are resolved
    from the config directory. Archive locations in external declarations are
    relative to the declaration file. Recipe declarations are read when their
    contents are needed.
    """
    _choice(purpose, "purpose")
    file, document = _find_config(Path(project).resolve())
    settings = _load_settings(file, document, purpose, overrides, environ)
    assert settings is not None
    return settings


def load_sdist_settings(project: str | Path) -> Settings | None:
    """Load the host's preparation inputs if it requests recipe inclusion."""
    found = _find_config(Path(project).resolve(), required=False)
    if found is None:
        return None
    file, document = found
    return _load_settings(file, document, "wheel", None, None, sdist_only=True)


def load_sdist_recipe_settings(
    project: str | Path, *, output: Path
) -> SdistRecipeSettings | None:
    """Read only the settings needed to bundle locked recipes for wheel targets."""
    found = _find_config(Path(project).resolve(), required=False)
    if found is None:
        return None
    file, document = found
    layers = _project_layers(file, document, "wheel")
    base, wheel = layers
    platforms = (
        [name for name in _PLATFORMS if all(layer.covers(name) for layer in layers)]
        if any(layer.rows is not None for layer in layers)
        else ["wheel"]
    )
    targets = {name: base.resolve(name) | wheel.resolve(name) for name in platforms}
    root = file.parent
    from_sdist = _is_extracted_sdist(file)
    recipes = {}
    for name, values in targets.items():
        try:
            archive = _recipe_archive(values, root, from_sdist=from_sdist)
            if archive is not None and archive.include_sdist:
                recipes[name] = archive
        except SettingsError as error:
            raise _platform_settings_error(name, error) from None
    if not recipes:
        return None

    locks = {}
    for name, values in targets.items():
        try:
            locks[name] = _lockfile(values, root, from_sdist=from_sdist)
        except SettingsError as error:
            raise _platform_settings_error(name, error) from None

    # Use the host's settings if it bundles recipes. Otherwise use the first
    # bundling platform in the supported order, or the sole unqualified settings.
    host = _platform_name(platform.machine()) if platforms != ["wheel"] else "wheel"
    selected = host if host in recipes else next(iter(recipes))
    values = targets[selected] | _runtime_values(
        os.environ, ("mode", "conan-home", "package-storage")
    )
    try:
        conan_home, conan_home_spelling = _read_conan_home(values, root)
        return SdistRecipeSettings(
            recipe_directory=root / _RECIPE_DIRECTORY,
            platform_locks=MappingProxyType(locks),
            recipe_archives=MappingProxyType(recipes),
            platform=selected,
            conan_version=_conan_version(
                document, values, file.name == "pyproject.toml"
            ),
            mode=_mode(values),
            output=output,
            conan_home=conan_home,
            _platform_remotes=MappingProxyType(
                {
                    name: targets[name].get("remotes", ["conancenter"])
                    for name in recipes
                }
            ),
            _conan_home_spelling=conan_home_spelling,
            package_storage=_optional_path(
                values, "package-storage", root, "directory"
            ),
        )
    except SettingsError as error:
        raise _platform_settings_error(selected, error) from None


def _platform_settings_error(platform_name: str, error: SettingsError) -> SettingsError:
    return SettingsError(
        error.operation, f"{platform_name}: {error.reason}", error.next_action
    )


def _runtime_values(
    environment: Mapping[str, str], keys: Sequence[str]
) -> dict[str, object]:
    values = {}
    for key in keys:
        name = "ASHIBA_" + key.upper().replace("-", "_")
        if name in environment:
            values[key] = environment[name]
    return values


def _recipe_archive(
    values: Mapping[str, object],
    root: Path,
    *,
    from_sdist: bool,
    from_override: bool = False,
) -> RecipeArchive | None:
    if "recipes" not in values:
        return None
    value = values["recipes"]
    if isinstance(value, Mapping):
        value = dict(value)
        if isinstance(value.get("names"), list):
            value["names"] = value["names"].copy()
    source = _RecipeDeclaration(value, root, from_sdist, from_override)
    return _SelectedArchive(source=source)


def _lockfile(
    values: dict, root: Path, *, from_sdist: bool, from_override: bool = False
) -> Path:
    return _path(
        _text(values, "lockfile"),
        root,
        "lockfile",
        required=True,
        kind="file",
        from_sdist=from_sdist,
        from_override=from_override,
    )


def _load_settings(
    file: Path,
    document: dict,
    purpose: str,
    overrides: Mapping[str, object] | None,
    environ: Mapping[str, str] | None,
    *,
    sdist_only: bool = False,
) -> Settings | None:
    values, selected_platform = _project_values(file, document, purpose)

    environment = os.environ if environ is None else environ
    runtime_values = _runtime_values(environment, _BUILD_CHOICES)
    if overrides is not None:
        _known_keys(overrides, _OVERRIDE_KEYS)
        runtime_values.update(overrides)
    if isinstance(runtime_values.get("lockfile"), Path):
        runtime_values["lockfile"] = str(runtime_values["lockfile"])
    values.update(runtime_values)
    build_profile_key = "build-profile" if "build-profile" in values else "host-profile"

    root = file.parent
    from_sdist = _is_extracted_sdist(file)
    recipes = _recipe_archive(
        values, root, from_sdist=from_sdist, from_override="recipes" in runtime_values
    )
    if sdist_only and (recipes is None or not recipes.include_sdist):
        return None
    version = _conan_version(document, values, file.name == "pyproject.toml")
    binaries = _binaries(values.get("binaries"), root, from_sdist=from_sdist)
    conan_home, conan_home_spelling = _read_conan_home(values, root)
    return Settings(
        config_file=file,
        purpose=purpose,
        _platform=selected_platform,
        conan_version=version,
        consumer=_path(
            _text(values, "consumer"),
            root,
            "consumer",
            required=True,
            from_sdist=from_sdist,
        ),
        lockfile=_lockfile(
            values,
            root,
            from_sdist=from_sdist,
            from_override="lockfile" in runtime_values,
        ),
        host_profile=_profile(
            _text(values, "host-profile"),
            root,
            "host-profile",
            from_sdist=from_sdist,
            from_override="host-profile" in runtime_values,
        ),
        build_profile=_profile(
            _text(values, build_profile_key),
            root,
            "build-profile",
            from_sdist=from_sdist,
            from_override=build_profile_key in runtime_values,
        ),
        options=_conan_values(values.get("options", {}), "options"),
        conf=_conan_values(values.get("conf", {}), "conf"),
        recipes=recipes,
        binaries=binaries,
        mode=_mode(values),
        stage=_choice(values.get("stage", "all"), "stage"),
        output=_path(_text(values, "output"), root, "output", kind="directory"),
        baseline=_optional_path(
            values,
            "baseline",
            root,
            "file",
            from_sdist=from_sdist and "baseline" not in runtime_values,
        ),
        conan_home=conan_home,
        _conan_home_spelling=conan_home_spelling,
        package_storage=_optional_path(values, "package-storage", root, "directory"),
        remote_binaries=_boolean(
            values.get("remote-binaries", False), "remote-binaries"
        ),
        remotes=_remote_names(values.get("remotes", ["conancenter"])),
        conan_executable=_conan_executable(values),
        host_profile_overlays=_profile_overlays(values, root, "host-profile-overlays"),
        build_profile_overlays=_profile_overlays(
            values, root, "build-profile-overlays"
        ),
    )


def _is_extracted_sdist(file: Path) -> bool:
    return file.name == "pyproject.toml" and (file.parent / "PKG-INFO").is_file()


def _project_values(
    file: Path, document: dict, purpose: str
) -> tuple[dict, str | None]:
    base, selected = _project_layers(file, document, purpose)
    current = (
        _current_platform()
        if base.rows is not None or selected.rows is not None
        else None
    )
    return base.resolve(current) | selected.resolve(current), current


@dataclass(frozen=True)
class _PlatformLayer:
    defaults: dict
    rows: dict | None
    scope: str

    def covers(self, name: str) -> bool:
        return self.rows is None or name in self.rows

    def resolve(self, current: str | None) -> dict:
        if self.rows is None:
            return self.defaults
        if current not in self.rows:
            _fail(
                f"{self.scope} has no row for the current platform {current}",
                f"add [{self.scope}.{current}]; "
                "leave it empty to inherit this scope's values",
            )
        return self.defaults | self.rows[current]


def _project_layers(
    file: Path, document: dict, purpose: str
) -> tuple[_PlatformLayer, _PlatformLayer]:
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
    prefix = "tool.ashiba." if is_python else ""
    base = {k: v for k, v in values.items() if k != "purposes"}
    return _platform_layer(base, f"{prefix}platforms"), _platform_layer(
        selected, f"{prefix}purposes.{purpose}.platforms"
    )


def _platform_name(machine: str) -> str:
    return f"{_SYSTEMS.get(sys.platform)}-{_CPUS.get(machine.lower())}"


def _current_platform() -> str:
    machine = platform.machine()
    name = _platform_name(machine)
    if name in _PLATFORMS:
        return name
    _fail(
        f"unsupported platform for platform settings: {sys.platform}/{machine}",
        f"use a supported platform: {', '.join(_PLATFORMS)}",
    )


def _platform_layer(values: dict, scope: str) -> _PlatformLayer:
    if "platforms" not in values:
        return _PlatformLayer(values, None, scope)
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
    defaults = {k: v for k, v in values.items() if k != "platforms"}
    return _PlatformLayer(defaults, rows, scope)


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


def _conan_executable(values: Mapping[str, object]) -> Path | None:
    key = "conan-executable"
    if key not in values:
        return None
    value = values[key]
    action = f"set {key} in the Python overrides to the absolute path to Conan"
    if not isinstance(value, (str, Path)):
        _fail(f"{key} must be a string or Path", action)
    executable = Path(value)
    if not executable.is_absolute():
        _fail(f"{key} is not an absolute path: {value}", action)
    return executable


def _optional_path(
    values: dict,
    key: str,
    root: Path,
    kind: str,
    *,
    from_sdist: bool = False,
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


def _read_conan_home(
    values: Mapping[str, object], root: Path
) -> tuple[Path | None, tuple[Path, str] | None]:
    key = "conan-home"
    if key not in values:
        return None, None
    value = _text(values, key)
    home = _path(value, root, key, kind="directory", preserve_symlinks=True)
    separators = os.sep + (os.altsep or "")
    suffix = value[len(value.rstrip(separators)) :]
    if not suffix:
        return home, None
    spelling = str(home).rstrip(separators) + suffix
    return home, (home, spelling)


def _table(value: object, key: str) -> dict:
    if not isinstance(value, dict):
        _fail(f"{key} must be a table")
    return value


def _known_keys(values: Mapping, allowed: set[str], *, prefix: str = "") -> None:
    for key in values:
        if key not in allowed:
            _fail(f"unknown setting {prefix}{key}", "use a documented setting name")


def _text(values: Mapping, key: str, *, prefix: str = "") -> str:
    value = values.get(key)
    if not isinstance(value, str) or not value.strip():
        _fail(f"{prefix}{key} must be a nonempty string")
    return value


def _choice(value: object, key: str) -> str:
    if value not in _CHOICES[key]:
        _fail(f"{key} is invalid", f"choose one {key}: {', '.join(_CHOICES[key])}")
    return value


def _mode(values: Mapping[str, object]) -> str:
    return _choice(values.get("mode", "development"), "mode")


def _read_document(file: Path, *, key: str | None = None) -> dict:
    source = f"{key} at {file}" if key else str(file)
    suffix = file.suffix.lower()
    if suffix not in (".json", ".toml"):
        _fail(f"unsupported declaration format: {source}", "use a JSON or TOML file")
    try:
        contents = file.read_text(encoding="utf-8")
        value = json.loads(contents) if suffix == ".json" else tomllib.loads(contents)
    except (OSError, ValueError) as error:
        raise SettingsError(
            "read settings",
            f"cannot read input file: {source}",
            "make the file readable and correct its JSON or TOML syntax",
        ) from error
    return _table(value, source)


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
    from_override: bool = False,
    preserve_symlinks: bool = False,
) -> Path:
    try:
        relative = Path(value)
        candidate = root / relative
        parts = relative.parts
        bundled = None
        if required and not from_override and parts[:1] == ("..",):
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
            resolved = candidate.resolve()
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
        return candidate.absolute() if preserve_symlinks else resolved
    except (ValueError, OSError, RuntimeError) as error:
        raise SettingsError(
            "read settings",
            f"cannot resolve or inspect {key} path",
            f"set {key} to a valid path with accessible parent directories",
        ) from error


def _profile(
    value: str | Path,
    root: Path,
    key: str,
    *,
    from_sdist: bool,
    from_override: bool,
) -> str:
    if (
        isinstance(value, Path)
        or "/" in value
        or "\\" in value
        or value.startswith(".")
    ):
        return str(
            _path(
                str(value),
                root,
                key,
                required=True,
                kind="file",
                from_sdist=from_sdist,
                from_override=from_override,
            )
        )
    return value


def _profile_overlays(
    values: Mapping[str, object], root: Path, key: str
) -> tuple[str, ...]:
    profiles = values.get(key, ())
    action = f"set {key} to a sequence of nonempty names or paths in overrides"
    if not isinstance(profiles, Sequence) or isinstance(
        profiles, (str, bytes, bytearray)
    ):
        _fail(f"{key} must be a sequence", action)
    if not all(
        isinstance(profile, (str, Path)) and str(profile).strip()
        for profile in profiles
    ):
        _fail(f"{key} must contain only nonempty profile names or paths", action)
    return tuple(
        _profile(profile, root, key, from_sdist=False, from_override=True)
        for profile in profiles
    )


def _conan_values(value: object, key: str) -> Mapping[str, str]:
    table = _table(value, key)
    result = {}
    for name, scalar in table.items():
        if not name or not isinstance(scalar, (str, bool, int, float)):
            _fail(f"{key} must map nonempty names to scalar values")
        result[name] = str(scalar)
    return MappingProxyType(result)


def _declaration(
    value: object,
    root: Path,
    key: str,
    *,
    from_sdist: bool,
    from_override: bool = False,
) -> tuple[dict, Path]:
    if isinstance(value, Path) or (isinstance(value, str) and value.strip()):
        file = _path(
            str(value),
            root,
            key,
            required=True,
            kind="file",
            from_sdist=from_sdist,
            from_override=from_override,
        )
        return _read_document(file, key=key), file.parent
    return _table(value, key), root


def _recipes(declaration: dict, include_sdist: bool) -> RecipeArchive:
    _known_keys(
        declaration, {"location", "sha256", "names", "include-sdist"}, prefix="recipes."
    )
    location = _text(declaration, "location", prefix="recipes.")
    checksum = _text(declaration, "sha256", prefix="recipes.")
    if not re.fullmatch(r"[0-9a-fA-F]{64}", checksum):
        _fail(
            "recipes.sha256 must be a SHA-256 hex digest",
            "record the archive's SHA-256 digest",
        )
    names = declaration.get("names")
    if not (
        isinstance(names, list)
        and bool(names)
        and all(isinstance(name, str) and name.strip() for name in names)
        and len(set(names)) == len(names)
    ):
        _fail(
            "recipes.names must be a nonempty list of distinct nonempty names",
            "list the recipe names contained in the archive in recipes.names",
        )
    return RecipeArchive(location, checksum.lower(), tuple(names), include_sdist)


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
