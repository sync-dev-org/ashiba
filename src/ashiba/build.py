"""PEP 517/660 hooks and the small public API used by consumer wrappers."""

import gzip
import json
import os
import shutil
import tarfile
import tomllib
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath, PureWindowsPath
from tempfile import TemporaryDirectory
from typing import Literal

from ashiba.errors import AshibaError
from ashiba.preparation import (
    PreparationResult,
    check_conan_home,
    conan_environment,
    extract_recipe_archive,
    prepare,
    prepare_sdist_recipes,
)
from ashiba.settings import (
    SdistRecipeSettings,
    Settings,
    load_sdist_recipe_settings,
    load_settings,
)

__all__ = [
    "Backend",
    "Settings",
    "PreparationResult",
    "load_settings",
    "prepare",
    "check_conan_home",
    "extract_recipe_archive",
    "conan_environment",
    "supplied_toolchain",
    "get_requires_for_build_wheel",
    "get_requires_for_build_editable",
    "get_requires_for_build_sdist",
    "prepare_metadata_for_build_wheel",
    "prepare_metadata_for_build_editable",
    "build_wheel",
    "build_editable",
    "build_sdist",
]

_Config = Mapping[str, str | list[str]]
_CMAKE_GENERATOR = "Ninja"


def _delegate():
    try:
        from scikit_build_core import build
    except ModuleNotFoundError as error:
        if error.name != "scikit_build_core":
            raise
        raise AshibaError(
            "load wheel backend",
            "scikit-build-core is not installed in the build environment",
            "install ashiba with its dependencies, which include scikit-build-core,"
            " in the build environment",
        ) from None
    return build


@contextmanager
def _environment(values: Mapping[str, str] | None = None) -> Iterator[None]:
    previous = dict(os.environ)
    try:
        if values is not None:
            os.environ.clear()
            os.environ.update(values)
        yield
    finally:
        os.environ.clear()
        os.environ.update(previous)


@contextmanager
def _sdist_directories() -> Iterator[tuple[Path, Path]]:
    """Remove the working tree, keeping only the recorded failure logs."""
    directory = TemporaryDirectory(prefix="ashiba-sdist-", delete=False)
    logs = Path(directory.name) / "logs"
    keep_logs = False
    try:
        with TemporaryDirectory(
            dir=directory.name, ignore_cleanup_errors=True
        ) as temporary:
            yield Path(temporary), logs
    except AshibaError:
        keep_logs = logs.is_dir() and any(logs.iterdir())
        raise
    finally:
        if not keep_logs:
            directory.cleanup()


def _config(config_settings: _Config | None) -> dict[str, str | list[str]]:
    # scikit-build-core accepts both names. Normalize aliases before overriding a
    # native-tool setting, including one explicitly supplied by the frontend.
    return {
        key.removeprefix("skbuild."): list(value) if isinstance(value, list) else value
        for key, value in (config_settings or {}).items()
    }


class _BuildConfig(dict[str, str | list[str]]):
    """Keep resolved settings for both toolchain selection and the build directory."""

    def __init__(self, config: _Config, state: Literal["wheel", "editable"]) -> None:
        from scikit_build_core.settings.skbuild_read_settings import SettingsReader

        super().__init__(config)
        self.native = SettingsReader.from_file(
            "pyproject.toml", self, state=state
        ).settings


def supplied_toolchain(
    hook: str, config_settings: _Config | None = None
) -> Path | None:
    """Return the caller's CMake toolchain without preparing dependencies.

    The query uses the current project's pyproject.toml and environment, with
    the same config settings as the wheel or editable build hook. Return None
    if the caller supplied no toolchain. Raise AshibaError for other hooks.
    """
    if hook not in ("build_wheel", "build_editable"):
        raise AshibaError(
            "resolve supplied CMake toolchain",
            f"unsupported build hook {hook!r}",
            "pass 'build_wheel' or 'build_editable' as hook",
        )

    from scikit_build_core.builder.builder import get_cmake_args_from_settings
    from scikit_build_core.builder.cmake_args import iter_cmake_defines

    state = "wheel" if hook == "build_wheel" else "editable"
    config = (
        config_settings
        if isinstance(config_settings, _BuildConfig)
        else _BuildConfig(_config(config_settings), state)
    )
    native = config.native
    supplied = (
        native.cmake.define.get("CMAKE_TOOLCHAIN_FILE")
        or native.cmake.toolchain_file
        or os.environ.get("CMAKE_TOOLCHAIN_FILE")
    )
    # scikit-build-core appends cmake.args and CMAKE_ARGS after its
    # dedicated toolchain and defines, so the last argument wins.
    for define in iter_cmake_defines(get_cmake_args_from_settings(native, os.environ)):
        if define.name == "CMAKE_TOOLCHAIN_FILE":
            supplied = define.value
    return Path(supplied) if supplied else None


def _disable_cmake(config: dict[str, str | list[str]]) -> None:
    """Suppress native tools inside an environment restored by the caller."""
    config.update({"wheel.cmake": "false", "sdist.cmake": "false"})
    # scikit-build-core reads environment values before config settings.
    os.environ.update(SKBUILD_WHEEL_CMAKE="false", SKBUILD_SDIST_CMAKE="false")


def _check_generator(toolchain: Path, settings: Settings) -> None:
    """Check Conan's generated consumer preset before starting native tools."""
    presets = toolchain.parent / "CMakePresets.json"
    operation = "check consumer CMake generator"
    try:
        document = json.loads(presets.read_text(encoding="utf-8"))
        generator = document["configurePresets"][0]["generator"]
    except (OSError, ValueError, KeyError, IndexError, TypeError):
        raise AshibaError(
            operation,
            f"cannot read the generated consumer CMake generator from {presets}",
            "enable CMakeToolchain in the consumer recipe and regenerate a readable "
            "CMakePresets.json",
        ) from None
    if generator != _CMAKE_GENERATOR:
        generator_conf = "tools.cmake.cmaketoolchain:generator"
        if settings.host_profile_overlays:
            profiles = ", ".join(
                (settings.host_profile, *settings.host_profile_overlays)
            )
            action = (
                f"remove broader generator entries (such as *:{generator_conf}) "
                f"that apply to the consumer from [conf] in these host profiles "
                f"(in order {profiles}). Use &:{generator_conf}={_CMAKE_GENERATOR} "
                "to set the consumer generator"
            )
        else:
            action = (
                f"in host profile {settings.host_profile} [conf], set "
                f"&:{generator_conf}={_CMAKE_GENERATOR}; "
                "place the &: generator conf after broader generator conf entries"
            )
        raise AshibaError(
            operation,
            f"Conan generated consumer CMake generator {generator!r}, "
            f"expected {_CMAKE_GENERATOR}",
            action,
        )


def _same_tool(command: str, expected: str, environment: Mapping[str, str]) -> bool:
    if not command:
        return False
    try:
        executable = shutil.which(command, path=environment.get("PATH", os.defpath))
        return executable is not None and Path(executable).samefile(expected)
    except (OSError, ValueError):
        return False


def _native_tool_conflict(
    name: str, value: str, expected: str, source: str
) -> AshibaError:
    return AshibaError(
        "check native build tools",
        f"{name} selects {value!r}, expected {expected!r}",
        f"remove the conflicting override in {source} or set {name} to {expected!r}",
    )


def _check_native_tools(
    config: dict[str, str | list[str]],
    state: Literal["wheel", "editable"],
    cmake: str,
    ninja: str,
) -> None:
    from scikit_build_core.builder.builder import (
        get_cmake_args_from_settings,
        set_environment_from_settings,
    )
    from scikit_build_core.builder.cmake_args import iter_cmake_defines
    from scikit_build_core.settings.skbuild_read_settings import SettingsReader

    settings = SettingsReader.from_file("pyproject.toml", config, state=state).settings
    if not settings.wheel.cmake:
        return

    # scikit-build-core selects CMake in the process environment. The env
    # table applies only to the subsequent native subprocesses and their args.
    environment = dict(os.environ)
    set_environment_from_settings(environment, settings)
    cmake_command = os.environ.get("CMAKE_EXECUTABLE", "")
    if cmake_command:
        cmake_command = str(Path(cmake_command))
    if not (
        _same_tool(cmake_command, cmake, os.environ)
        and _same_tool(cmake_command, cmake, environment)
    ):
        raise _native_tool_conflict(
            "CMAKE_EXECUTABLE", cmake_command, cmake, "CMAKE_EXECUTABLE"
        )

    make_program = "CMAKE_MAKE_PROGRAM"
    generator_name = "CMAKE_GENERATOR"
    definitions = {}
    for key, value in settings.cmake.define.items():
        name = key.partition(":")[0]
        if name in (make_program, generator_name):
            definitions[name] = (
                str(value),
                f"cmake.define.{key} or SKBUILD_CMAKE_DEFINE",
            )
    args = get_cmake_args_from_settings(settings, environment)
    cli_defines = {define.start: define for define in iter_cmake_defines(args)}
    config_args = (
        "SKBUILD_CMAKE_ARGS" if os.environ.get("SKBUILD_CMAKE_ARGS") else "cmake.args"
    )
    env_args = (
        "[tool.scikit-build.env].CMAKE_ARGS"
        if environment.get("CMAKE_ARGS") != os.environ.get("CMAKE_ARGS")
        else "CMAKE_ARGS"
    )
    generator_arg = None
    cleared_make_program = None
    tokens = iter(enumerate(args))
    for index, arg in tokens:
        source = config_args if index < len(settings.cmake.args) else env_args
        if (define := cli_defines.get(index)) is not None:
            if define.name in (make_program, generator_name):
                definitions[define.name] = (define.value, f"-D in {source}")
            if define.stop == index + 2:
                next(tokens)
        elif arg.startswith("-G"):
            value = arg[2:].lstrip() if arg != "-G" else next(tokens, (index, ""))[1]
            generator_arg = (value, f"-G in {source}")
        elif arg.startswith("-U"):
            pattern = arg[2:].lstrip() if arg != "-U" else next(tokens, (index, ""))[1]
            if fnmatchcase(make_program, pattern):
                definitions.pop(make_program, None)
                cleared_make_program = f"-U {pattern!r} in {source}"
            if fnmatchcase(generator_name, pattern):
                definitions.pop(generator_name, None)

    # CMake applies -G over the environment, but also checks an explicit
    # CMAKE_GENERATOR definition against -G as a cache entry.
    generator_define = definitions.get(generator_name)
    if generator_arg is None and generator_define is None:
        source = (
            "[tool.scikit-build.env].CMAKE_GENERATOR"
            if environment.get(generator_name) != os.environ.get(generator_name)
            else generator_name
        )
        generator_arg = (environment.get(generator_name, ""), source)
    for value, source in filter(None, (generator_arg, generator_define)):
        if value != _CMAKE_GENERATOR:
            raise _native_tool_conflict(generator_name, value, _CMAKE_GENERATOR, source)

    if make_program in definitions:
        value, source = definitions[make_program]
        if not _same_tool(value, ninja, environment):
            raise _native_tool_conflict(make_program, value, ninja, source)
    elif cleared_make_program is not None:
        raise AshibaError(
            "check native build tools",
            f"{cleared_make_program} removes {make_program}",
            f"remove {cleared_make_program} or follow it with -D{make_program}={ninja}",
        )
    else:
        # A wrapper may replace the entire config. Keep the Conan default
        # when the replacement has no effective make program of its own.
        config[f"cmake.define.{make_program}"] = ninja


class Backend:
    """Bind preparation inputs and an optional post-preparation configuration step.

    ``settings`` is a Settings object or a callable receiving config_settings.
    When omitted, inputs are loaded from the current project on each build.
    ``configure(result, config_settings)`` returns the settings to delegate; the
    result includes the output directory and complete generated environment.
    Wrap individual methods in the consumer module for source/license staging.
    Metadata methods skip both callbacks; share metadata/tag settings in the
    project's scikit-build-core settings or transform inputs in the wrapper.
    """

    def __init__(
        self,
        *,
        settings: Settings | Callable[[_Config], Settings] | None = None,
        configure: Callable[[PreparationResult, _Config], _Config] | None = None,
    ) -> None:
        self.settings = settings
        self.configure = configure

    def _requirements(self, hook: str, config_settings: _Config | None) -> list[str]:
        config = _config(config_settings)
        with _environment():
            _disable_cmake(config)
            return getattr(_delegate(), hook)(config)

    def get_requires_for_build_wheel(self, config_settings=None):
        return self._requirements("get_requires_for_build_wheel", config_settings)

    def get_requires_for_build_editable(self, config_settings=None):
        return self._requirements("get_requires_for_build_editable", config_settings)

    def get_requires_for_build_sdist(self, config_settings=None):
        return self._requirements("get_requires_for_build_sdist", config_settings)

    def _metadata(self, kind, metadata_directory, config_settings):
        config = _config(config_settings)
        hook = "prepare_metadata_for_build_" + kind
        with _environment():
            metadata_hook = getattr(_delegate(), hook, None)
            if metadata_hook is None:
                raise AshibaError(
                    hook,
                    "scikit-build-core does not expose metadata hooks when an "
                    "if.failed override is present",
                    "remove the if.failed override to prepare metadata without a build",
                )
            from scikit_build_core._logging import rich_error, rich_print
            from scikit_build_core.build._init import setup_logging
            from scikit_build_core.build.common_wheel_helpers import get_targetlib
            from scikit_build_core.build.wheel import _build_wheel_impl_impl
            from scikit_build_core.settings.skbuild_read_settings import SettingsReader

            with Path("pyproject.toml").open("rb") as stream:
                pyproject = tomllib.load(stream)
            reader = SettingsReader(pyproject, config, state=kind)
            native = reader.settings
            # Preserve the settings checks in scikit-build-core 1.2.1's
            # build/wheel.py::_build_wheel_impl before calling its private core.
            setup_logging(native.logging.level)
            reader.validate_may_exit()
            if native.fail:
                if native.messages.after_failure:
                    rich_print(native.messages.after_failure)
                    raise SystemExit(7)
                rich_error(
                    "scikit-build-core's fail setting was enabled. Exiting immediately."
                )
            native.wheel.platlib = get_targetlib(native) == "platlib"
            native.wheel.cmake = native.sdist.cmake = False
            # The reader resolves dynamic metadata on its own copy. Pass the
            # resolved entries through pyproject, which both 1.1 and 1.2 read.
            pyproject.setdefault("tool", {})["dynamic-metadata"] = (
                reader.dynamic_metadata
            )
            return _build_wheel_impl_impl(
                None,
                str(metadata_directory),
                editable=kind == "editable",
                state="metadata_" + kind,
                settings=native,
                pyproject=pyproject,
            ).wheel_filename

    def prepare_metadata_for_build_wheel(
        self, metadata_directory, config_settings=None
    ):
        return self._metadata("wheel", metadata_directory, config_settings)

    def prepare_metadata_for_build_editable(
        self, metadata_directory, config_settings=None
    ):
        return self._metadata("editable", metadata_directory, config_settings)

    def _build(
        self,
        hook,
        wheel_directory,
        config_settings,
        metadata_directory,
    ):
        config = _config(config_settings)
        with _environment():
            delegate = _delegate()
            if callable(self.settings):
                settings = self.settings(config)
            elif self.settings is not None:
                settings = self.settings
            else:
                settings = load_settings(Path.cwd())
            state = "wheel" if hook == "build_wheel" else "editable"
            build_config = _BuildConfig(config, state)
            supplied = supplied_toolchain(hook, build_config)
            if not supplied:
                settings = replace(
                    settings,
                    conf={
                        **settings.conf,
                        "&:tools.cmake.cmaketoolchain:generator": _CMAKE_GENERATOR,
                    },
                )
            result = prepare(settings, toolchain=supplied)
            if result.toolchain is None:
                raise AshibaError(
                    "prepare native build",
                    "the selected preparation stage did not provide a toolchain",
                    "select stage=all or stage=install for a wheel build",
                )
            if not supplied:
                _check_generator(result.toolchain, settings)
            with _environment(result.environment):
                cmake, ninja = shutil.which("cmake"), shutil.which("ninja")
                tool_action = (
                    "add CMake and Ninja to the consumer's tool_requires, "
                    "then prepare its build environment"
                    if not supplied
                    else "activate the caller's CMake and Ninja build environment"
                )
                if not cmake or not ninja:
                    raise AshibaError(
                        "locate native build tools",
                        "the build environment has no CMake or Ninja executable",
                        tool_action,
                    )
                if not supplied:
                    storage = result.package_storage.resolve()
                    outside = [
                        name
                        for name, executable in (("CMake", cmake), ("Ninja", ninja))
                        if not Path(executable).resolve().is_relative_to(storage)
                    ]
                    if outside:
                        raise AshibaError(
                            "locate native build tools",
                            ", ".join(outside) + " are outside Conan package storage",
                            tool_action,
                        )
                os.environ.update(
                    CMAKE_EXECUTABLE=cmake, CMAKE_GENERATOR=_CMAKE_GENERATOR
                )
                config.setdefault(
                    "cmake.define.CMAKE_TOOLCHAIN_FILE", str(result.toolchain)
                )
                config.setdefault("cmake.define.CMAKE_MAKE_PROGRAM", ninja)
                with TemporaryDirectory(prefix="ashiba-build-") as temporary:
                    config["build-dir"] = build_config.native.build_dir or str(
                        Path(temporary) / "native"
                    )
                    if self.configure is not None:
                        config = _config(self.configure(result, config))
                    if not supplied:
                        _check_native_tools(config, state, cmake, ninja)
                    return getattr(delegate, hook)(
                        str(wheel_directory),
                        config_settings=config,
                        metadata_directory=metadata_directory,
                    )

    def build_wheel(
        self,
        wheel_directory,
        config_settings=None,
        metadata_directory=None,
    ):
        return self._build(
            "build_wheel", wheel_directory, config_settings, metadata_directory
        )

    def build_editable(
        self,
        wheel_directory,
        config_settings=None,
        metadata_directory=None,
    ):
        return self._build(
            "build_editable", wheel_directory, config_settings, metadata_directory
        )

    def build_sdist(self, sdist_directory, config_settings=None):
        with _environment(), _sdist_directories() as (temporary, logs):
            config = _config(config_settings)
            delegate = _delegate()
            bundle = self._sdist_recipes(config, temporary, log_directory=logs)
            output = Path(sdist_directory)
            original = output if bundle is None else temporary / "original"
            name = delegate.build_sdist(str(original), config)
            if bundle is not None:
                recipe_directory, archives, verify = bundle
                _bundle_recipes(
                    original / name, output, recipe_directory, archives, verify
                )
            return name

    def _sdist_recipes(
        self, config: _Config, output: Path, *, log_directory: Path | None = None
    ) -> (
        tuple[Path, Mapping[str, Path], Callable[[Callable[[str], Path]], None]] | None
    ):
        if self.settings is None:
            settings = load_sdist_recipe_settings(Path.cwd(), output=output)
        else:
            explicit = (
                self.settings(config) if callable(self.settings) else self.settings
            )
            settings = SdistRecipeSettings.from_explicit(explicit, output=output)
        if settings is None:
            return None
        archives, verify = prepare_sdist_recipes(settings, log_directory=log_directory)
        return settings.recipe_directory, archives, verify


def _in_recipe_tree(
    path: PurePosixPath, parent: PurePosixPath, archives: Mapping[str, Path]
) -> bool:
    """Select the same recipe names for replacement and verification."""
    if not path.is_relative_to(parent):
        return False
    parts = path.relative_to(parent).parts
    return bool(parts) and parts[0] in archives


def _extract_sdist_recipe(
    package: tarfile.TarFile, parent: PurePosixPath, name: str, destination: Path
) -> Path:
    """Copy only the one regular file for this name, without following links."""
    target = parent / name / "recipe.tgz"
    try:
        matches = []
        for member in package:
            path = PurePosixPath(member.name)
            if PureWindowsPath(member.name).anchor:
                raise ValueError
            if path.is_relative_to(parent / name):
                matches.append(member)
        (member,) = matches
        if member.name != target.as_posix() or member.type != tarfile.REGTYPE:
            raise ValueError
        tarfile.data_filter(member, str(destination))
        archive = destination / target
        archive.parent.mkdir(parents=True, exist_ok=True)
        with package.extractfile(member) as source, archive.open("xb") as output:
            shutil.copyfileobj(source, output)
        return archive
    except (OSError, ValueError, tarfile.TarError, KeyError):
        raise AshibaError(
            "extract sdist recipe",
            f"expected exactly one regular file at {target}",
            "check recipe paths and file types in the sdist",
        ) from None


def _bundle_recipes(
    archive: Path,
    output: Path,
    recipe_directory: Path,
    archives: Mapping[str, Path],
    verify: Callable[[Callable[[str], Path]], None],
) -> None:
    """Publish only the finished tar whose saved recipes passed verification."""
    action = "check the sdist output directory and the locked recipe exports"
    try:
        relative = recipe_directory.relative_to(Path.cwd())
        output.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(
            prefix=".ashiba-sdist-", dir=output, ignore_cleanup_errors=True
        ) as temporary:
            replacement = Path(temporary) / archive.name
            with tarfile.open(archive) as original:
                members = original.getmembers()
                root = members[0].name.split("/", 1)[0]
                timestamp = next(
                    m.mtime for m in members if m.name == f"{root}/PKG-INFO"
                )
                with (
                    replacement.open("wb") as stream,
                    gzip.GzipFile(
                        filename="", fileobj=stream, mode="wb", mtime=timestamp
                    ) as compressed,
                    tarfile.open(fileobj=compressed, mode="w") as bundled,
                ):
                    parent = PurePosixPath(root, relative.as_posix())
                    replaced = {}
                    for member in members:
                        path = PurePosixPath(member.name)
                        if _in_recipe_tree(path, parent, archives) or (
                            path == parent and not member.isdir()
                        ):
                            if member.isfile():
                                replaced[member.name] = member
                            continue
                        if member.islnk() and member.linkname in replaced:
                            # A retained hardlink needs the original file's bytes,
                            # even if the new recipe supplies the same path.
                            target = replaced[member.linkname]
                            data = original.extractfile(target)
                            member = member.replace(linkname="")
                            member.pax_headers.pop("linkpath", None)
                            member.type = tarfile.REGTYPE
                            member.size = target.size
                        else:
                            data = (
                                original.extractfile(member)
                                if member.isfile()
                                else None
                            )
                        with data if data is not None else nullcontext() as source:
                            bundled.addfile(member, source)
                    for name, source in archives.items():
                        target = parent / name / "recipe.tgz"
                        info = tarfile.TarInfo(target.as_posix())
                        info.mtime = timestamp
                        info.size = source.stat().st_size
                        with source.open("rb") as data:
                            bundled.addfile(info, data)
            with tarfile.open(replacement) as package:
                verify(
                    lambda name: _extract_sdist_recipe(
                        package, parent, name, Path(temporary) / "extracted"
                    )
                )
            replacement.replace(output / archive.name)
        # A successful verification still requires the output staging area to
        # be removed. On failure the original diagnostic must reach the caller.
        if Path(temporary).exists():
            shutil.rmtree(temporary)
    except (OSError, ValueError, tarfile.TarError, StopIteration, IndexError):
        raise AshibaError(
            "bundle sdist recipes",
            "cannot add locked recipe exports to the sdist",
            action,
        ) from None


_backend = Backend()
get_requires_for_build_wheel = _backend.get_requires_for_build_wheel
get_requires_for_build_editable = _backend.get_requires_for_build_editable
get_requires_for_build_sdist = _backend.get_requires_for_build_sdist
prepare_metadata_for_build_wheel = _backend.prepare_metadata_for_build_wheel
prepare_metadata_for_build_editable = _backend.prepare_metadata_for_build_editable
build_wheel = _backend.build_wheel
build_editable = _backend.build_editable
build_sdist = _backend.build_sdist
