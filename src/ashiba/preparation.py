"""Order preparation operations and verify the consumer's recipe inputs."""

import hashlib
import json
import os
import re
import shutil
import tarfile
import tempfile
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from filecmp import cmp
from pathlib import Path
from types import MappingProxyType

from ashiba.errors import AshibaError
from ashiba.gateway import Conan, build_environment, checked_conan
from ashiba.settings import (
    RecipeArchive,
    SdistRecipeSettings,
    Settings,
    conan_home_for_process,
    recipe_platform,
)

__all__ = [
    "prepare",
    "prepare_sdist_recipes",
    "check_conan_home",
    "PreparationResult",
    "extract_recipe_archive",
    "conan_environment",
]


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
    install_graph: Path | None = None
    built_packages: tuple[str, ...] = ()


def conan_environment(
    generators: str | Path,
    *,
    kind: str = "build",
    environ: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Read an existing conanbuild or conanrun environment without preparing again.

    The directory may come from any Conan graph. None uses the caller's current
    environment as a base; an empty mapping uses no inherited variables.
    Activation runs in a child, leaving the caller unchanged even on failure.
    """
    return build_environment(Path(generators).resolve(), kind=kind, environ=environ)


def extract_recipe_archive(
    location: str | Path,
    sha256: str,
    destination: Path,
    *,
    conan_version: str,
    environ: Mapping[str, str] | None = None,
    conan_executable: Path | None = None,
) -> Path:
    """Verify and extract recipes into a caller-owned, absent or empty directory.

    Local paths are relative to the current directory. HTTP(S) locations use
    the same download authentication as prepare. The returned destination keeps
    the archive's recipes/<name>/ tree for the caller to inspect, edit or export;
    this operation neither reads a consumer lock nor exports recipes.
    Pass an absolute ``conan_executable`` path to use a specific Conan CLI.
    """
    try:
        if destination.exists() and (
            not destination.is_dir() or any(destination.iterdir())
        ):
            raise AshibaError(
                "prepare recipe destination",
                "recipe archive destination is not an empty directory",
                "choose an absent or empty destination directory",
            )
        Conan.home_from_environment(os.environ if environ is None else environ)
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(
            prefix=".recipes-", dir=destination.parent
        ) as temporary:
            stage = Path(temporary)
            conan = checked_conan(
                conan_version,
                stage,
                environ=environ,
                executable=conan_executable,
                executable_label="conan_executable keyword argument",
            )
            _extract_recipe_archive(
                location, sha256, destination, conan, stage=stage, environ=environ
            )
    except OSError:
        raise AshibaError(
            "extract recipe archive",
            "cannot read the archive or write the destination directory",
            "make the archive readable and the destination directory writable",
        ) from None
    return destination


def _extract_recipe_archive(
    location: str | Path,
    sha256: str,
    destination: Path,
    conan: Conan,
    *,
    stage: Path,
    environ: Mapping[str, str] | None,
) -> None:
    archive = (
        conan.fetch_archive(location, stage / "archive.tar.gz", environ=environ)
        if isinstance(location, str) and location.startswith(("https://", "http://"))
        else Path(location)
    )
    try:
        with archive.open("rb") as source:
            observed = hashlib.file_digest(source, "sha256").hexdigest()
    except OSError:
        raise AshibaError(
            "read recipe archive",
            f"cannot read the archive at recipes.location: {archive}",
            "provide a readable archive at the declared location",
        ) from None
    if observed != sha256.lower():
        raise AshibaError(
            "verify recipe archive",
            "archive SHA-256 differs from recipes.sha256",
            "check the declared archive location and recorded SHA-256",
        )
    try:
        with tarfile.open(archive) as package:
            destination.mkdir(parents=True, exist_ok=True)
            package.extractall(destination, filter="data")
    except (tarfile.TarError, OSError, ValueError):
        raise AshibaError(
            "extract recipe archive",
            "cannot extract the verified recipe archive",
            "provide a readable tar archive with recipes/<name>/conanfile.py",
        ) from None


def _graph_arguments(settings: Settings) -> tuple[str, ...]:
    arguments = [
        str(settings.consumer),
        "--lockfile",
        str(settings.lockfile),
    ]
    for context, main, overlays in (
        ("host", settings.host_profile, settings.host_profile_overlays),
        ("build", settings.build_profile, settings.build_profile_overlays),
    ):
        for profile in (main, *overlays):
            arguments.append(f"--profile:{context}={profile}")
    for key, value in settings.options.items():
        arguments += ["--options", f"{key}={value}"]
    conf = {"tools.cmake.cmaketoolchain:user_presets": "", **settings.conf}
    for key, value in conf.items():
        arguments += ["--conf", f"{key}={value}"]
    if settings.mode == "offline":
        arguments.append("--no-remote")
    else:
        for remote in settings.remotes:
            arguments.append(f"--remote={remote}")
    return tuple(arguments)


def _conan_paths(
    settings: Settings | SdistRecipeSettings,
    environment: Mapping[str, str],
    *,
    allow_invalid_home: bool = False,
) -> tuple[str, Path | None]:
    storage = settings.package_storage
    configured_home = conan_home_for_process(settings)
    if configured_home is not None:
        home = Path(configured_home)
        source = "conan-home or ASHIBA_CONAN_HOME"
    else:
        environment_home = Conan.home_from_environment(
            environment, allow_invalid=allow_invalid_home
        )
        if environment_home is not None:
            return environment_home, storage
        home = settings.output / "home"
        source = "output"
        if storage is None:
            storage = settings.output / "packages"
    if allow_invalid_home:
        return str(home.resolve()), storage
    # A NUL fails in resolve(), and a symlink target can introduce characters
    # that are absent from the supplied path.
    Conan.validate_home(home, source)
    resolved = home.resolve()
    if resolved != home:
        Conan.validate_home(resolved, source)
    return (str(resolved) if configured_home is None else configured_home), storage


def _checked_conan_for_home(
    settings: Settings | SdistRecipeSettings,
    environment: dict[str, str],
    home: str,
    *,
    log_directory: Path | None = None,
) -> Conan:
    environment["CONAN_HOME"] = home
    conan = checked_conan(
        settings.conan_version,
        settings.output,
        environ=environment,
        executable=settings.conan_executable,
        log_directory=log_directory,
    )
    actual = conan.effective_home()
    action = "align conan-home, ASHIBA_CONAN_HOME, CONAN_HOME and .conanrc, then retry"
    if actual is None:
        raise AshibaError(
            "check Conan home",
            f"could not verify the Conan home selected for preparation ({home})",
            action,
        )
    try:
        # .conanrc can spell the same directory through an alias. Compare
        # directory identity to catch different homes and disappearing paths.
        if actual.samefile(home):
            return conan
    except (OSError, RuntimeError, ValueError):
        raise AshibaError(
            "check Conan home",
            f"could not verify whether Conan's reported home ({actual}) "
            f"matches the selected home ({home})",
            action,
        ) from None
    raise AshibaError(
        "check Conan home",
        f"Conan uses {actual} instead of the selected home {home}",
        action,
    )


def check_conan_home(
    settings: Settings, *, environ: Mapping[str, str] | None = None
) -> Path:
    """Return the absolute Conan home verified under preparation's conditions.

    Use the same CONAN_HOME or ashiba home setting for preparation. The returned
    Path omits trailing separators, which can affect Conan's cache configuration.
    """
    environment = dict(os.environ if environ is None else environ)
    home, _ = _conan_paths(settings, environment)
    _checked_conan_for_home(settings, environment, home)
    return Path(home)


def prepare(
    settings: Settings,
    *,
    environ: Mapping[str, str] | None = None,
    toolchain: Path | None = None,
) -> PreparationResult:
    """Run the selected preparation stage without modifying the caller's environment.

    Use the same CONAN_HOME or ashiba home setting for every stage. The result's
    conan_home is a Path, so using it as conan-home drops any trailing separator
    in CONAN_HOME and can change Conan's cache configuration.
    A supplied toolchain skips all Conan operations. Recipes and fetch return
    no toolchain; install/all return the consumer's generated CMake toolchain.
    """
    environment = dict(os.environ if environ is None else environ)
    selected_home, storage = _conan_paths(
        settings, environment, allow_invalid_home=toolchain is not None
    )
    home = Path(selected_home)
    if toolchain is not None:
        return PreparationResult(
            settings.output,
            toolchain,
            MappingProxyType(build_environment(None, environ=environment)),
            home,
            (storage if storage is not None else home / "p").resolve(),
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
    conan = _checked_conan_for_home(settings, environment, selected_home)
    try:
        settings.output.mkdir(parents=True, exist_ok=True)
    except OSError:
        raise AshibaError(
            "prepare output",
            "cannot create preparation output",
            "make the output directory writable",
        ) from None
    storage = conan.configure_cache(
        storage,
        remote_binaries=None
        if settings.stage == "recipes" or settings.mode == "offline"
        else settings.remote_binaries,
        remotes=settings.remotes,
    )
    references = ()
    if settings.stage == "recipes" or (
        settings.stage in ("fetch", "all") and settings.mode != "offline"
    ):
        references = _export_recipes(
            replace(settings, package_storage=storage), conan, environ=environment
        )
    sdist_output = (
        settings.output
        if settings.stage == "recipes"
        and settings.recipes is not None
        and settings.recipes.include_sdist
        else None
    )
    folders = MappingProxyType(
        {
            reference.split("/", 1)[0]: _recipe_folder(
                conan,
                reference,
                sdist_output=sdist_output,
                next_action=(
                    "run ashiba prepare --mode development --stage recipes "
                    "with the same --purpose and Conan cache, then retry"
                ),
            )
            for reference in references
        }
    )
    if settings.stage == "recipes":
        return PreparationResult(
            settings.output,
            None,
            MappingProxyType(build_environment(None, environ=environment)),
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
                catalog_sha256=settings.binaries.catalog_sha256,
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
    if (
        settings.mode != "offline"
        and not settings.remote_binaries
        and (settings.stage != "fetch" or settings.mode == "release")
    ):
        conan.require_cached_tools(graph)
    if settings.stage == "fetch":
        return PreparationResult(
            settings.output,
            None,
            MappingProxyType(build_environment(None, environ=environment)),
            home,
            storage,
            references,
            report_path,
            folders,
        )
    generators, install_graph, built_packages = conan.install(
        graph, settings.output, offline=settings.mode == "offline"
    )
    generated_toolchain = generators / "conan_toolchain.cmake"
    if not generated_toolchain.is_file():
        raise AshibaError(
            "locate toolchain",
            "Conan did not generate conan_toolchain.cmake",
            "enable CMakeToolchain in the consumer recipe, then run ashiba prepare",
        )
    build_env = build_environment(generators, environ=environment)
    return PreparationResult(
        settings.output,
        generated_toolchain,
        MappingProxyType(build_env),
        home,
        storage,
        references,
        report_path,
        folders,
        install_graph,
        built_packages,
    )


_ExtractRecipe = Callable[[str], Path]


def prepare_sdist_recipes(
    settings: SdistRecipeSettings,
    *,
    log_directory: Path | None = None,
) -> tuple[Mapping[str, Path], Callable[[_ExtractRecipe], None]]:
    """Save one archive per name and retain its lock to check the finished tar."""
    references = _sdist_references(settings)
    environment = dict(os.environ)
    try:
        home, storage = _conan_paths(settings, environment)
        conan = _checked_conan_for_home(
            settings, environment, home, log_directory=log_directory
        )
        conan.require_recipe_save(settings.conan_version)
        storage = conan.configure_cache(storage, remote_binaries=None)
        settings = replace(settings, package_storage=storage)
    except AshibaError as error:
        raise _sdist_error(settings.platform, error) from None

    archives = {}
    checks = []
    targets = (settings.platform,) + tuple(
        label for label in settings.recipe_archives if label != settings.platform
    )
    with _recipe_archives(
        conan, settings.output, environment, ignore_cleanup_errors=True
    ) as unpack:
        for label in targets:
            pending = {}
            for reference in references[label]:
                name = reference.split("/", 1)[0]
                if name not in archives:
                    pending[name] = reference
            try:
                _export_locked_recipes(
                    pending.values(),
                    settings,
                    conan,
                    settings.recipe_archives[label],
                    unpack,
                )
            except AshibaError as error:
                raise _sdist_error(label, error) from None
            for name, reference in pending.items():
                with _recipe_errors(label, reference):
                    archives[name] = conan.save_recipe(
                        reference,
                        remotes=(
                            None
                            if settings.mode == "offline"
                            else lambda label=label: settings.remotes_for(label)
                        ),
                    )
                checks.append((label, name, reference))

    def verify(extract: _ExtractRecipe) -> None:
        for label, name, reference in checks:
            with _recipe_errors(label, reference):
                conan.restore_recipe(extract(name), reference)

    return MappingProxyType(archives), verify


@contextmanager
def _recipe_errors(label: str | None, reference: str) -> Iterator[None]:
    """Identify the locked recipe while preserving the failure reason."""
    try:
        yield
    except AshibaError as error:
        reason = f"{error.operation}: {error.reason}"
    except OSError:
        reason = "cannot read the recipe or write the temporary archive"
    else:
        return
    platform = f"{label}: " if label else ""
    raise AshibaError(
        "verify sdist recipe",
        f"{platform}locked {reference}, {reason}",
        "select a Conan home with complete export sources. For downloads, "
        "register or enable the platform's remotes and check access to the locked "
        "revision, then retry online. To use the declared recipe archive, set "
        "ASHIBA_CONAN_HOME and ASHIBA_PACKAGE_STORAGE to empty directories "
        "and retry with ASHIBA_MODE=development. If a wrapper sets the mode, "
        "choose development in the wrapper and update its cache paths. "
        "If recipe.tgz is invalid, rebuild the sdist with the matching lock",
    )


@contextmanager
def _recipe_for_export(
    folder: Path, reference: str, *, from_archive: bool, work_directory: Path | None
) -> Iterator[Path]:
    """Give Conan a disposable input, preserving the layout used by the reader."""
    if from_archive:
        # The verified archive is already unpacked in a temporary tree. Keep
        # its layout for recipes that read files outside their own directory.
        yield folder
        return
    try:
        with tempfile.TemporaryDirectory(
            prefix="ashiba-export-",
            dir=work_directory,
            ignore_cleanup_errors=work_directory is not None,
        ) as temporary:
            # Hooks may use the folder name, read relative paths or move files.
            # Keep both enclosing directories private to this export.
            copy = Path(temporary) / folder.parent.name / folder.name
            shutil.copytree(folder, copy, symlinks=True)
            yield copy
    except OSError:
        raise AshibaError(
            "copy recipe for export",
            f"cannot prepare a temporary copy of {reference}",
            "make the recipe readable and the temporary directory writable",
        ) from None


def _sdist_error(label: str, error: AshibaError) -> AshibaError:
    return type(error)(error.operation, f"{label}: {error.reason}", error.next_action)


def _sdist_references(settings: SdistRecipeSettings) -> dict[str, tuple[str, ...]]:
    by_path = {}
    locks = {}
    for label, path in settings.platform_locks.items():
        try:
            if path not in by_path:
                by_path[path] = _read_recipe_lock(path)
        except AshibaError as error:
            raise _sdist_error(label, error) from None
        locks[label] = by_path[path]

    declared_names = {}
    for label, archive in settings.recipe_archives.items():
        try:
            declared_names[label] = archive.names
        except AshibaError as error:
            raise _sdist_error(label, error) from None

    bundled = {name: {} for names in declared_names.values() for name in names}
    for label, references in locks.items():
        for reference in references:
            name, separator, _ = reference.partition("/")
            if separator and name in bundled:
                bundled[name].setdefault(label, []).append(reference)
    for name, targets in bundled.items():
        if (
            len(targets) > 1
            and len({ref for refs in targets.values() for ref in refs}) > 1
        ):
            details = " | ".join(
                f"{label}: {', '.join(refs)}" for label, refs in targets.items()
            )
            raise AshibaError(
                "bundle sdist recipes",
                f"recipe {name} has conflicting locked references ({details})",
                "align the recipes declarations and regenerate the platform locks "
                "to pin the same complete reference",
            )
    selected = {}
    for label, names in declared_names.items():
        try:
            selected[label] = _select_locked_recipes(locks[label], names)
        except AshibaError as error:
            raise _sdist_error(label, error) from None
    return selected


def _recipe_folder(
    conan: Conan,
    reference: str,
    *,
    sdist_output: Path | None,
    next_action: str,
) -> Path:
    """Keep the combined folder returned by the recipes stage to wrappers."""
    try:
        export = conan.recipe_folder(reference)
    except AshibaError as error:
        raise AshibaError(
            error.operation,
            f"cannot locate {reference} in the Conan cache ({error.reason})",
            next_action,
        ) from None
    if sdist_output is None:
        return export
    sources = conan.recipe_source_folder(reference, export=export)
    if sources is None:
        return export
    name = reference.split("/", 1)[0]
    try:
        staged = Path(tempfile.mkdtemp(prefix=".sdist-recipe-", dir=sdist_output))
        shutil.copytree(export, staged, symlinks=True, dirs_exist_ok=True)
        _merge_recipe_sources(sources, staged, name)
        return staged
    except OSError:
        raise AshibaError(
            "bundle sdist recipes",
            f"cannot stage export and export source files for recipe {name}",
            "make the locked recipe exports readable and preparation output writable",
        ) from None


def _merge_recipe_sources(sources: Path, staged: Path, name: str) -> None:
    """Add export sources without overwriting different files in the export."""
    for source in sorted(sources.rglob("*")):
        relative = source.relative_to(sources)
        target = staged / relative
        if target.exists() or target.is_symlink():
            if source.is_symlink() or target.is_symlink():
                if (
                    source.is_symlink()
                    and target.is_symlink()
                    and os.readlink(source) == os.readlink(target)
                ):
                    continue
            elif source.is_dir() and target.is_dir():
                continue
            elif (
                source.is_file()
                and target.is_file()
                and cmp(source, target, shallow=False)
            ):
                continue
            raise AshibaError(
                "bundle sdist recipes",
                f"recipe {name} has conflicting export and export source "
                f"contents at {relative.as_posix()}",
                "make exports and exports_sources agree at that path, "
                "then deliberately regenerate the consumer lock",
            )
        if source.is_symlink():
            target.symlink_to(os.readlink(source), target_is_directory=source.is_dir())
        elif source.is_dir():
            target.mkdir()
        else:
            shutil.copy2(source, target)


def _locked_recipes(settings: Settings) -> tuple[str, ...]:
    names = settings.recipes.names
    return _select_locked_recipes(_read_recipe_lock(settings.lockfile), names)


def _read_recipe_lock(lockfile: Path) -> tuple[str, ...]:
    try:
        lock = json.loads(lockfile.read_text(encoding="utf-8"))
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
            f"cannot read recipe references from the consumer lock: {lockfile}",
            "provide a readable Conan lockfile with pinned recipe revisions",
        ) from None
    return tuple(dict.fromkeys(references))


def _select_locked_recipes(
    references: tuple[str, ...], names: tuple[str, ...]
) -> tuple[str, ...]:
    selected = []
    for name in names:
        matches = [r for r in references if r.startswith(name + "/")]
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
    """Return the declared references, whether freshly exported or reused."""
    recipes = settings.recipes
    if recipes is None:
        return ()
    references = _locked_recipes(settings)
    with _recipe_archives(conan, settings.output, environ) as unpack:
        _export_locked_recipes(
            references,
            settings,
            conan,
            recipes,
            unpack,
            label=recipe_platform(settings),
        )
    return references


@contextmanager
def _recipe_archives(
    conan: Conan,
    output: Path,
    environ: Mapping[str, str] | None,
    *,
    ignore_cleanup_errors: bool = False,
) -> Iterator[Callable[[RecipeArchive], Path]]:
    """Unpack each requested, verified archive once for the lifetime of the exports."""
    directories = {}
    with ExitStack() as cleanup:

        def unpack(archive: RecipeArchive) -> Path:
            key = archive.location, archive.sha256
            if key not in directories:
                output.mkdir(parents=True, exist_ok=True)
                stage = Path(
                    cleanup.enter_context(
                        tempfile.TemporaryDirectory(
                            prefix=".recipes-",
                            dir=output,
                            ignore_cleanup_errors=ignore_cleanup_errors,
                        )
                    )
                )
                unpacked = stage / "unpacked"
                _extract_recipe_archive(
                    *key, unpacked, conan, stage=stage, environ=environ
                )
                directories[key] = unpacked
            return directories[key]

        yield unpack


def _export_locked_recipes(
    references: Iterable[str],
    settings: Settings | SdistRecipeSettings,
    conan: Conan,
    archive: RecipeArchive,
    unpack: Callable[[RecipeArchive], Path],
    *,
    label: str | None = None,
) -> None:
    """Use bundles first, then the cache or verified original archive, online only."""
    if settings.mode == "offline":
        return
    missing = []
    for reference in references:
        name = reference.split("/", 1)[0]
        folder = settings.recipe_directory / name
        saved = folder / "recipe.tgz"
        try:
            saved.lstat()
        except (FileNotFoundError, NotADirectoryError):
            pass
        except OSError:
            raise AshibaError(
                "inspect sdist recipe",
                f"cannot inspect {saved} for {reference}",
                "check access to the sdist recipe directory",
            ) from None
        else:
            with _recipe_errors(label, reference):
                conan.restore_recipe(saved, reference, storage=settings.package_storage)
            continue
        if _export_recipe_if_present(
            conan,
            folder,
            reference,
            work_directory=settings.output
            if isinstance(settings, SdistRecipeSettings)
            else None,
        ):
            continue
        if not conan.recipe_cached(reference):
            missing.append(reference)
    if not missing:
        return
    try:
        unpacked = unpack(archive)
        for reference in missing:
            name = reference.split("/", 1)[0]
            folder = unpacked / "recipes" / name
            if not _export_recipe_if_present(
                conan, folder, reference, from_archive=True
            ):
                raise AshibaError(
                    "locate recipe",
                    f"no recipe {name} in {folder}",
                    "provide conanfile.py in the declared archive",
                )
    except OSError:
        raise AshibaError(
            "prepare recipes",
            "cannot read the archive or write preparation output",
            "make the archive readable and the preparation output directory writable",
        ) from None


def _export_recipe_if_present(
    conan: Conan,
    folder: Path,
    reference: str,
    *,
    from_archive: bool = False,
    work_directory: Path | None = None,
) -> bool:
    conanfile = folder / "conanfile.py"
    # Path.is_file() can hide errors that must stop a fallback to the cache.
    try:
        os.stat(conanfile)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        raise AshibaError(
            "inspect recipe",
            f"cannot inspect {conanfile}",
            "check access permissions on the recipe file and its parent directories",
        ) from None
    with _recipe_for_export(
        folder, reference, from_archive=from_archive, work_directory=work_directory
    ) as source:
        exported = conan.export_recipe(source, reference)
    if exported != reference:
        raise AshibaError(
            "verify recipe revision",
            f"exported {exported} differs from locked {reference}",
            "check the recipe contents; deliberately regenerate the lock if needed",
        )
    return True
