"""Order preparation operations and verify the consumer's recipe inputs."""

import hashlib
import json
import os
import re
import tarfile
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType

from ashiba.errors import AshibaError
from ashiba.gateway import Conan, build_environment, checked_conan
from ashiba.settings import Settings

__all__ = ["prepare", "PreparationResult"]


@dataclass(frozen=True)
class PreparationResult:
    """One preparation result shared by command and build entry points."""

    output: Path
    toolchain: Path | None
    environment: Mapping[str, str]
    conan_home: Path
    package_storage: Path
    recipe_references: tuple[str, ...] = ()
    restore_report: Path | None = None
    recipe_folders: Mapping[str, Path] = field(
        default_factory=lambda: MappingProxyType({})
    )


def _graph_arguments(settings: Settings) -> tuple[str, ...]:
    arguments = [
        str(settings.consumer),
        "--lockfile",
        str(settings.lockfile),
        "--profile:host",
        settings.host_profile,
        "--profile:build",
        settings.build_profile,
    ]
    for key, value in settings.options.items():
        arguments += ["--options", f"{key}={value}"]
    conf = {"tools.cmake.cmaketoolchain:user_presets": "", **settings.conf}
    for key, value in conf.items():
        arguments += ["--conf", f"{key}={value}"]
    if settings.mode == "offline":
        arguments.append("--no-remote")
    return tuple(arguments)


def prepare(
    settings: Settings,
    *,
    environ: Mapping[str, str] | None = None,
    toolchain: Path | None = None,
) -> PreparationResult:
    """Run the selected preparation stage without modifying the caller's environment.

    Pass the result's conan_home and package_storage as inputs to a later stage.
    A supplied toolchain skips all Conan operations. Recipes and fetch return
    no toolchain; install/all return the consumer's generated CMake toolchain.
    """
    environment = dict(os.environ if environ is None else environ)
    home = Path(
        settings.conan_home or environment.get("CONAN_HOME") or settings.output / "home"
    ).resolve()
    storage = settings.package_storage or (
        home / "p"
        if settings.conan_home or environment.get("CONAN_HOME")
        else settings.output / "packages"
    )
    storage = storage.resolve()
    if toolchain is not None:
        return PreparationResult(
            settings.output,
            toolchain,
            MappingProxyType(build_environment(None, environ=environment)),
            home,
            storage,
        )
    if settings.remote_binaries and settings.mode != "development":
        raise AshibaError(
            "select binary source",
            "remote-binaries is only valid in development mode",
            "disable remote-binaries for offline or release preparation",
        )
    if settings.mode == "release":
        missing = [
            key
            for key, value in (
                ("binaries", settings.binaries),
                ("baseline", settings.baseline),
            )
            if value is None
        ]
        if missing:
            raise AshibaError(
                "select release binary inputs",
                "release preparation requires " + ", ".join(missing),
                "set binaries to the archive declaration and select baseline "
                "with --baseline or ASHIBA_BASELINE",
            )
    environment["CONAN_HOME"] = str(home)
    conan = checked_conan(settings.conan_version, settings.output, environ=environment)
    try:
        settings.output.mkdir(parents=True, exist_ok=True)
    except OSError:
        raise AshibaError(
            "prepare output",
            "cannot create preparation output",
            "make the output directory writable",
        ) from None
    conan.configure_cache(
        storage,
        remote_binaries=None
        if settings.stage == "recipes" or settings.mode == "offline"
        else settings.remote_binaries,
    )
    references = ()
    if settings.stage in ("recipes", "fetch", "all") and settings.mode != "offline":
        references = _export_recipes(settings, conan, environ=environment)
    elif settings.stage == "recipes" and settings.recipes is not None:
        references = _locked_recipes(settings)
    folders = MappingProxyType(
        {
            reference.split("/", 1)[0]: conan.recipe_folder(reference)
            for reference in references
        }
    )
    if settings.stage == "recipes":
        return PreparationResult(
            settings.output,
            None,
            conan.environment,
            home,
            storage,
            references,
            recipe_folders=folders,
        )
    graph = _graph_arguments(settings)
    report_path = None
    if (
        settings.binaries is not None
        and settings.baseline is not None
        and settings.mode != "offline"
        and settings.stage in ("fetch", "all")
    ):
        report_path = settings.output / "restore.json"
        try:
            report_path.unlink(missing_ok=True)
            report = conan.restore_binaries(
                graph,
                settings.output,
                repository=settings.binaries.repository,
                catalog_tag=settings.binaries.catalog_tag,
                tool_commit=settings.binaries.tool_commit,
                baseline=settings.baseline,
                environ=environment,
            )
            report_path.write_text(
                json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
        except OSError:
            raise AshibaError(
                "record restored binaries",
                "cannot write restore.json",
                "make the preparation output directory writable, then retry",
            ) from None
    if settings.stage == "fetch":
        return PreparationResult(
            settings.output,
            None,
            conan.environment,
            home,
            storage,
            references,
            report_path,
            folders,
        )
    if settings.mode != "offline" and not settings.remote_binaries:
        conan.require_cached_tools(graph)
    generators = conan.install(
        graph, settings.output, offline=settings.mode == "offline"
    )
    generated_toolchain = generators / "conan_toolchain.cmake"
    if not generated_toolchain.is_file():
        raise AshibaError(
            "locate toolchain",
            "Conan did not generate conan_toolchain.cmake",
            "enable CMakeToolchain in the consumer recipe, then run ashiba prepare",
        )
    build_env = build_environment(generators, environ=conan.environment)
    return PreparationResult(
        settings.output,
        generated_toolchain,
        MappingProxyType(build_env),
        home,
        storage,
        references,
        report_path,
        folders,
    )


def _locked_recipes(settings: Settings) -> tuple[str, ...]:
    try:
        lock = json.loads(settings.lockfile.read_text(encoding="utf-8"))
        if not isinstance(lock, dict):
            raise ValueError
        references = []
        for group in (
            "requires",
            "build_requires",
            "python_requires",
            "config_requires",
        ):
            entries = lock.get(group, [])
            if not isinstance(entries, list) or any(
                not isinstance(r, str) for r in entries
            ):
                raise ValueError
            references.extend(reference.split("%", 1)[0] for reference in entries)
    except (OSError, ValueError):
        raise AshibaError(
            "read recipe lock",
            "cannot read recipe references from the consumer lock",
            "provide a readable Conan lockfile with pinned recipe revisions",
        ) from None
    selected = []
    for name in settings.recipes.names:
        matches = list(dict.fromkeys(r for r in references if r.startswith(name + "/")))
        if not matches or any(
            not re.fullmatch(re.escape(name) + r"/[^#%\s]+#[^#%\s]+", r)
            for r in matches
        ):
            raise AshibaError(
                "read recipe lock",
                f"recipe {name} has no complete locked revision",
                "correct recipes.names or deliberately regenerate the consumer lock",
            )
        if len(matches) > 1:
            raise AshibaError(
                "read recipe lock",
                f"recipe {name} has multiple locked references: {', '.join(matches)}",
                "deliberately regenerate the consumer lock or correct recipes.names "
                "so each declared name selects one reference",
            )
        selected.extend(matches)
    return tuple(dict.fromkeys(selected))


def _export_recipes(
    settings: Settings, conan: Conan, *, environ: Mapping[str, str] | None = None
) -> tuple[str, ...]:
    """Reuse declared locked recipes or verify and export their archive entries.

    Archives use ``recipes/<name>/conanfile.py`` at their root, matching the
    organization's recipe release format. Only names declared by the consumer
    are considered. The returned references include reused recipes.
    """
    if settings.recipes is None:
        return ()
    references = _locked_recipes(settings)
    if settings.recipe_directory.is_dir():
        for reference in references:
            name = reference.split("/", 1)[0]
            _export_locked_recipe(conan, settings.recipe_directory / name, reference)
        return references
    missing = [
        reference for reference in references if not conan.recipe_cached(reference)
    ]
    if not missing:
        return references
    try:
        settings.output.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(
            prefix=".recipes-", dir=settings.output
        ) as temporary:
            stage = Path(temporary)
            location = settings.recipes.location
            archive = (
                location
                if isinstance(location, Path)
                else conan.fetch_archive(
                    location, stage / "archive.tar.gz", environ=environ
                )
            )
            with archive.open("rb") as source:
                observed = hashlib.file_digest(source, "sha256").hexdigest()
            if observed != settings.recipes.sha256:
                raise AshibaError(
                    "verify recipe archive",
                    "archive SHA-256 differs from recipes.sha256",
                    "check the declared archive location and recorded SHA-256",
                )
            unpacked = stage / "unpacked"
            try:
                with tarfile.open(archive) as package:
                    package.extractall(unpacked, filter="data")
            except (tarfile.TarError, OSError, ValueError):
                raise AshibaError(
                    "extract recipe archive",
                    "cannot extract the verified recipe archive",
                    "provide a readable tar archive with recipes/<name>/conanfile.py",
                ) from None
            for reference in missing:
                name = reference.split("/", 1)[0]
                folder = unpacked / "recipes" / name
                _export_locked_recipe(conan, folder, reference)
    except OSError:
        raise AshibaError(
            "prepare recipes",
            "cannot read the archive or write preparation output",
            "make the archive readable and the preparation output directory writable",
        ) from None
    return references


def _export_locked_recipe(conan: Conan, folder: Path, reference: str) -> None:
    if not (folder / "conanfile.py").is_file():
        raise AshibaError(
            "locate recipe",
            f"no recipe {reference.split('/', 1)[0]} in {folder}",
            "provide conanfile.py in the declared archive or bundled recipe directory",
        )
    exported = conan.export_recipe(folder, reference)
    if exported != reference:
        raise AshibaError(
            "verify recipe revision",
            f"exported {exported} differs from locked {reference}",
            "check the recipe contents; deliberately regenerate the lock if needed",
        )
