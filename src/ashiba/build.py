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
from pathlib import Path
from tempfile import TemporaryDirectory

from ashiba.errors import AshibaError
from ashiba.preparation import (
    PreparationResult,
    conan_environment,
    extract_recipe_archive,
    prepare,
)
from ashiba.settings import Settings, load_sdist_settings, load_settings

__all__ = [
    "Backend",
    "Settings",
    "PreparationResult",
    "load_settings",
    "prepare",
    "extract_recipe_archive",
    "conan_environment",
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


def _config(config_settings: _Config | None) -> dict[str, str | list[str]]:
    # scikit-build-core accepts both names. Normalize aliases before overriding a
    # native-tool setting, including one explicitly supplied by the frontend.
    return {
        key.removeprefix("skbuild."): list(value) if isinstance(value, list) else value
        for key, value in (config_settings or {}).items()
    }


def _disable_cmake(config: dict[str, str | list[str]]) -> None:
    """Suppress native tools inside an environment restored by the caller."""
    config.update({"wheel.cmake": "false", "sdist.cmake": "false"})
    # scikit-build-core reads environment values before config settings.
    os.environ.update(SKBUILD_WHEEL_CMAKE="false", SKBUILD_SDIST_CMAKE="false")


def _check_generator(toolchain: Path, host_profile: str) -> None:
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
        raise AshibaError(
            operation,
            f"Conan generated consumer CMake generator {generator!r}, "
            f"expected {_CMAKE_GENERATOR}",
            f"in host profile {host_profile} [conf], set "
            f"&:tools.cmake.cmaketoolchain:generator={_CMAKE_GENERATOR}; "
            "place the &: generator conf after broader generator conf entries",
        )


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
            # Preserve the public hook's checks before its private core:
            # scikit-build-core 1.1.2 build/wheel.py:238-250.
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
            # scikit-build-core 1.1.2: private _build_wheel_impl_impl in
            # build/wheel.py:309-511 consumes resolved settings and returns
            # dist-info without re-evaluating overrides.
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
            from scikit_build_core.builder.builder import get_cmake_args_from_settings
            from scikit_build_core.builder.cmake_args import iter_cmake_defines
            from scikit_build_core.settings.skbuild_read_settings import SettingsReader

            native = SettingsReader.from_file(
                "pyproject.toml",
                config,
                state="wheel" if hook == "build_wheel" else "editable",
            ).settings
            supplied = (
                native.cmake.define.get("CMAKE_TOOLCHAIN_FILE")
                or native.cmake.toolchain_file
                or os.environ.get("CMAKE_TOOLCHAIN_FILE")
            )
            # scikit-build-core appends cmake.args and CMAKE_ARGS after its
            # dedicated toolchain and defines, so the last argument wins.
            for define in iter_cmake_defines(
                get_cmake_args_from_settings(native, os.environ)
            ):
                if define.name == "CMAKE_TOOLCHAIN_FILE":
                    supplied = define.value
            if not supplied:
                settings = replace(
                    settings,
                    conf={
                        **settings.conf,
                        "&:tools.cmake.cmaketoolchain:generator": _CMAKE_GENERATOR,
                    },
                )
            result = prepare(
                settings,
                toolchain=Path(supplied) if supplied else None,
            )
            if result.toolchain is None:
                raise AshibaError(
                    "prepare native build",
                    "the selected preparation stage did not provide a toolchain",
                    "select stage=all or stage=install for a wheel build",
                )
            if not supplied:
                _check_generator(result.toolchain, settings.host_profile)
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
                    config["build-dir"] = native.build_dir or str(
                        Path(temporary) / "native"
                    )
                    if self.configure is not None:
                        config = _config(self.configure(result, config))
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
        with _environment():
            config = _config(config_settings)
            if callable(self.settings):
                settings = self.settings(config)
            elif self.settings is not None:
                settings = self.settings
            else:
                settings = load_sdist_settings(Path.cwd())
            delegate = _delegate()
            if (
                settings is None
                or settings.recipes is None
                or not settings.recipes.include_sdist
            ):
                return delegate.build_sdist(str(sdist_directory), config)
            with TemporaryDirectory(prefix="ashiba-sdist-") as temporary:
                result = prepare(
                    replace(settings, stage="recipes", output=Path(temporary))
                )
                name = delegate.build_sdist(str(sdist_directory), config)
                _bundle_recipes(Path(sdist_directory) / name, settings, result)
                return name


def _bundle_recipes(
    archive: Path, settings: Settings, result: PreparationResult
) -> None:
    """Add prepared exports and export sources without staging in the source."""
    action = "check the sdist output directory and the locked recipe exports"
    try:
        relative = settings.recipe_directory.relative_to(Path.cwd())
        with TemporaryDirectory(
            prefix=".ashiba-sdist-", dir=archive.parent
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
                    existing = {m.name for m in members}
                    for member in members:
                        data = original.extractfile(member) if member.isfile() else None
                        with data if data is not None else nullcontext() as source:
                            bundled.addfile(member, source)
                    for name, folder in result.recipe_folders.items():
                        destination = Path(root) / relative / name
                        for source in sorted(folder.rglob("*")):
                            target = (
                                destination / source.relative_to(folder)
                            ).as_posix()
                            if target in existing:
                                continue
                            info = bundled.gettarinfo(source, arcname=target)
                            info.uid = info.gid = 0
                            info.uname = info.gname = ""
                            info.mtime = timestamp
                            info.mode = (
                                0o755 if info.isdir() or info.mode & 0o111 else 0o644
                            )
                            if info.isfile():
                                with source.open("rb") as data:
                                    bundled.addfile(info, data)
                            else:
                                bundled.addfile(info)
            replacement.replace(archive)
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
