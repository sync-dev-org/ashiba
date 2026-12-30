# ashiba

ashiba prepares Python packages with C++ code before CMake runs, then passes the
build to scikit-build-core. It checks the pinned Conan CLI, verifies and exports
locked recipes, restores dependency binaries, runs `conan install`, and applies
the generated build environment, including MSVC on Windows. C++ repositories
without a Python package use the same preparation through `ashiba prepare`.

ashiba supports Python 3.12 or later on Linux x86_64, Windows x86_64, and
macOS arm64.
It is distributed under the [MIT license](https://github.com/sync-dev-org/ashiba/blob/main/LICENSE).

## Use a Python build wrapper

In the consuming project's `pyproject.toml`, pin ashiba and Conan in the build
requirements and put the wrapper on `backend-path`:

```toml
[build-system]
requires = ["ashiba==0.22.0", "conan==2.34.0"]
build-backend = "backend"
backend-path = ["_build"]

[tool.ashiba]
consumer = "conanfile.py"
lockfile = "conan.lock"
host-profile = "./profiles/host"
output = "build/ashiba"
```

Create `_build/backend.py`:

```python
from ashiba.build import (
    build_editable,
    build_sdist,
    build_wheel,
    get_requires_for_build_editable,
    get_requires_for_build_sdist,
    get_requires_for_build_wheel,
    prepare_metadata_for_build_editable,
    prepare_metadata_for_build_wheel,
)
```

A wrapper that defines or assigns hooks one by one must export all eight hooks,
including `prepare_metadata_for_build_wheel` and
`prepare_metadata_for_build_editable`. PEP 517 frontends call those hooks only
when the backend defines them; otherwise they obtain metadata by calling
`build_wheel` or `build_editable`, which prepares the Conan dependencies and runs
the full CMake build. Resolving a lockfile (for example, `uv lock`) then builds
the native code. Wrappers written for ashiba 0.4.x and earlier export six hooks;
add the two metadata hooks when upgrading to 0.5.0 or later.

The consumer provides its Conan recipe, lockfile, profiles, CMake project, and
scikit-build-core settings. Use `CMakeToolchain` and `VirtualBuildEnv` generators
in the Conan consumer. Pin CMake and Ninja through the consumer's Conan tool
requirements and lockfile; their binaries must already be cached or restored
unless development mode explicitly allows remote binaries. Tool requirements
and profiles must also supply them when building dependencies from source.

Wheel and editable builds set the Conan consumer's toolchain and preset generator
to Ninja, overriding the consumer's profile, recipe, or conf. Windows MSVC profiles
do not need a generator conf for these builds. Dependencies built from source and
`ashiba prepare` keep the generators selected by their profiles and recipes.
If profile conf ordering prevents the Ninja override, the build stops before
CMake configuration and explains how to correct the host profile's `[conf]`.

When ashiba prepares dependencies, it checks the effective CMake executable,
generator, and `CMAKE_MAKE_PROGRAM` after the wrapper's `configure` callback
and before calling scikit-build-core. If an option selects a different CMake or
Ninja executable, or a generator other than Ninja, remove the conflicting
setting, argument, or environment override named in the error. Settings that
resolve to the same executable and generator are accepted. This check covers
ashiba's initial handoff to scikit-build-core. The backend handles its own
`if.failed` retries. If `-U` removes `CMAKE_MAKE_PROGRAM`, remove that argument
or follow it with a `-D` that points to Conan's Ninja. The check uses the
settings and environment at handoff, before CMake performs its own Ninja
search or reads an existing build cache.

Run a normal build frontend such as `uv build` from the consuming project.
ashiba checks the exact `conan==X.Y.Z` build requirement against the CLI it finds.
It does not install Conan as its own dependency. Requirement hooks do not fetch
or install native dependencies or add the Python CMake and Ninja packages.
Each wheel or editable build prepares the native dependencies once before
calling scikit-build-core.

ashiba declares the scikit-build-core minor versions it is tested with as its
own dependency, so the build environment installs a compatible scikit-build-core
without a separate build requirement. If `[tool.scikit-build]` sets
`minimum-version = "build-system.requires"`, keep scikit-build-core with a lower
bound in `[build-system] requires`; scikit-build-core reads the minimum version
from that requirement. ashiba 0.6.1 and earlier do not declare this dependency:
projects that pin one of them should upgrade ashiba or add the upper bound
`<1.2` to their own scikit-build-core requirement.

`prepare_metadata_for_build_wheel(metadata_directory, config_settings=None)`
and `prepare_metadata_for_build_editable(...)` return the name of a `.dist-info`
directory without preparing Conan dependencies or running CMake configure or
build steps. The hooks preserve scikit-build-core's original platlib/purelib
selection while disabling CMake. If the consumer uses an `if.system-cmake`
override, scikit-build-core queries the CMake version to evaluate that condition.
Projects with an `if.failed` override cannot prepare metadata separately:
scikit-build-core omits those hooks because a failed native build may change
the metadata. ashiba reports the reason and next action without starting a build.

Include `_build/backend.py`, the Conan inputs, and any adjacent C++ sources in
the consumer's sdist configuration. An explicit CMake toolchain bypasses Conan
preparation. The caller provides a toolchain compatible with Ninja and the
corresponding CMake and Ninja environment.

Wrappers can call `ashiba.build.supplied_toolchain(hook, config_settings=None)`
before running product-specific preparation. Pass `"build_wheel"` or
`"build_editable"` and the same `config_settings` you pass to that hook. The
function reads `pyproject.toml` in the current directory and uses the same
settings and environment rules as the build hook. It returns the caller's
toolchain as a `Path` when the hook will skip Conan preparation, or `None`
when the hook will prepare dependencies. The query skips dependency preparation
and Conan invocation. An unsupported hook name raises `AshibaError` and lists
the accepted names. The build hook decides after a `settings` callable passed
to `Backend` has run, so if that callable adds a toolchain to
`config_settings`, query with the same added entry to get the same answer.

### Add product-specific preparation inputs and backend settings

`ashiba.build.Backend` accepts a `Settings` instance or a callable receiving the
build's `config_settings`. Its optional `configure(result, config_settings)`
callback runs after preparation, inside the generated build environment, and
returns the settings passed to scikit-build-core. This wrapper adds a Conan
option and a CMake definition:

```python
from dataclasses import replace
from pathlib import Path

from ashiba.build import Backend, load_settings


def inputs(config_settings):
    settings = load_settings(Path.cwd(), purpose="wheel")
    return replace(settings, options={**settings.options, "*:shared": "True"})


def configure(result, config_settings):
    return {
        **config_settings,
        "cmake.define.PRODUCT_DEPENDENCY_OUTPUT": str(result.output),
    }


backend = Backend(settings=inputs, configure=configure)
get_requires_for_build_wheel = backend.get_requires_for_build_wheel
get_requires_for_build_editable = backend.get_requires_for_build_editable
get_requires_for_build_sdist = backend.get_requires_for_build_sdist
prepare_metadata_for_build_wheel = backend.prepare_metadata_for_build_wheel
prepare_metadata_for_build_editable = backend.prepare_metadata_for_build_editable
build_wheel = backend.build_wheel
build_editable = backend.build_editable
build_sdist = backend.build_sdist
```

Use `load_settings(..., overrides=...)` to add Conan profiles after each
context's main profile. Pass `host-profile-overlays` and `build-profile-overlays`
as sequences of profile names or file paths, using strings or `Path` objects.
Relative file paths resolve from the configuration file's directory, including
paths that begin with `../` when building from an extracted sdist.

```python
settings = load_settings(
    ".",
    overrides={
        "host-profile-overlays": ["shared-tools", Path("profiles/product-host")],
        "build-profile-overlays": ["./profiles/build-tools"],
    },
)
```

Conan applies each context's main profile first and then its overlays in the
order given. The host and build overlay lists are independent and default to
empty. If the main build profile is omitted, the build context uses the main
host profile and its own overlay list. Supply these keys only through Python
`overrides`. Settings loading rejects a single string, other values outside
the required sequence format, empty entries, and missing profile files before
Conan starts.

If your wrapper selects the Conan CLI, pass its absolute path as a `str` or
`Path` in `load_settings(".", overrides={"conan-executable": conan_path})`.
Ashiba uses that executable for the version check, home lookup, dependency
preparation, and binary restoration without searching `PATH`. A relative path,
missing executable, launch failure, or version mismatch stops preparation.
Correct the override to point to a working executable of the pinned version.
When you omit the override, ashiba looks for `conan` on the child process's
`PATH`. For archive extraction, pass the same absolute path as
`extract_recipe_archive(..., conan_executable=Path(conan_path))`.

`Settings` and `PreparationResult` are also exported by `ashiba.build` for type
annotations. `PreparationResult` exposes `output`, `toolchain`, `environment`,
`conan_home`, `package_storage`, `recipe_references`, `restore_report`,
`recipe_folders`, `install_graph`, and `built_packages`. `install_graph` points to
`output/install-graph.json`, which preserves the JSON returned by
`conan install --format=json`. `built_packages` is a sorted tuple of unique
`<name>/<version>[@<user>[/<channel>]]#<recipe revision>:<package ID>` references
for packages whose Conan graph status is `Build`; cached packages are omitted.
The tuple is empty when no packages were built from source. Preparation that
skips installation returns `install_graph=None` and `built_packages=()`.
Recipes-only and fetch-only preparation also return no toolchain.
The caller's environment is restored after each backend call, including failures.
A configured scikit-build-core `build-dir` and its toolchain remain available
after a build; otherwise the backend uses a temporary native build directory.

### Share metadata and tag settings before preparation

Metadata hooks do not call `Backend.settings` or `Backend.configure`. The first
callback supplies preparation inputs; the second needs the build's
`PreparationResult`.
Put settings that affect metadata or wheel tags in `[tool.scikit-build]`, where
both metadata and build hooks can read them, for example:

```toml
[tool.scikit-build]
wheel.platlib = true
wheel.py-api = "cp312"
```

If a wrapper computes these settings, apply the same transformation to each
hook's `config_settings` before calling ashiba. For example, a wheel and its
metadata can share a Python tag choice through these two wrapper functions:

```python
from ashiba.build import Backend

backend = Backend()


def common_settings(config_settings):
    return {**(config_settings or {}), "wheel.py-api": "cp312"}


def prepare_metadata_for_build_wheel(metadata_directory, config_settings=None):
    return backend.prepare_metadata_for_build_wheel(
        metadata_directory, common_settings(config_settings)
    )


def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    return backend.build_wheel(
        wheel_directory, common_settings(config_settings), metadata_directory
    )
```

Use the same transformation for editable builds, their metadata, requirement
queries, and sdist creation. `configure` can still return any scikit-build-core
keys; ashiba does not inspect them. When a frontend passes the prepared
`.dist-info` path as `metadata_directory`, scikit-build-core compares the build's
metadata with those files and rejects a mismatch. Settings that depend on
preparation must therefore leave metadata and wheel tags consistent with the
inputs used by the metadata hook.

### Wrap every hook in product-specific work

Source staging, license collection, and temporary product environment changes
belong to the wrapper. Define a context manager in the consumer's
`product_build.py`, with cleanup in its `finally` block, then apply it around
all hooks, including requirement queries and sdist creation:

```python
from functools import wraps

from ashiba.build import Backend
from product_build import sources_and_licenses

backend = Backend()


def enclosed(hook):
    @wraps(hook)
    def call(*args, **kwargs):
        with sources_and_licenses():
            return hook(*args, **kwargs)

    return call


get_requires_for_build_wheel = enclosed(backend.get_requires_for_build_wheel)
get_requires_for_build_editable = enclosed(backend.get_requires_for_build_editable)
get_requires_for_build_sdist = enclosed(backend.get_requires_for_build_sdist)
prepare_metadata_for_build_wheel = enclosed(backend.prepare_metadata_for_build_wheel)
prepare_metadata_for_build_editable = enclosed(
    backend.prepare_metadata_for_build_editable
)
build_wheel = enclosed(backend.build_wheel)
build_editable = enclosed(backend.build_editable)
build_sdist = enclosed(backend.build_sdist)
```

ashiba exports the eight hooks shown above. If the consumer provides additional
hooks, enclose those in the same context manager.
The `product_build` module and its `sources_and_licenses` context manager are
consumer code and must be included in the consumer's sdist.

### Use preparation with another backend

The public `load_settings` and `prepare` functions in `ashiba.build` can be used
without delegating to scikit-build-core:

```python
import os
from pathlib import Path

from ashiba.build import load_settings, prepare

settings = load_settings(Path.cwd(), purpose="wheel")
result = prepare(settings)
previous = dict(os.environ)
try:
    os.environ.clear()
    os.environ.update(result.environment)
    # Call the consumer's backend here, passing result.toolchain and result.output.
finally:
    os.environ.clear()
    os.environ.update(previous)
```

`prepare(settings, *, environ=None, toolchain=None)` returns a
`PreparationResult` without changing the caller's environment. A supplied
`toolchain` skips Conan operations. The consumer owns the alternate backend's
hooks, environment scope, and conversion of preparation results to its inputs.

### Read a generated build or run environment

`ashiba.build.conan_environment(generators, *, kind="build", environ=None)`
returns the complete environment after applying `conanbuild` or `conanrun` from
an existing generators directory. The directory may come from ashiba preparation
or a separate `conan install`; calling `prepare` first is unnecessary.

```python
import subprocess
from pathlib import Path

from ashiba.build import conan_environment

generators = Path("build/consumer/generators")
subprocess.run(
    ["cmake", "--build", "build"],
    env=conan_environment(generators),
    check=True,
)
subprocess.run(
    ["ctest", "--test-dir", "build"],
    env=conan_environment(generators, kind="run"),
    check=True,
)
```

`kind` accepts only `"build"` (the default) and `"run"`. Build activation includes
MSVC on Windows; run activation supplies runtime dependencies such as DLL paths.
Use Conan's `VirtualRunEnv` generator when runtime dependencies need activation.
`environ=None` uses the current process environment as the base; `environ={}`
starts without inherited variables. On macOS, system integrity protection
removes the caller's `DYLD_*` variables when ashiba starts `/bin/sh` to apply
the script, so the caller's `DYLD_*` values do not follow the values Conan sets.
The returned mapping excludes GitHub tokens and variables pointing to the
consumer's Git repository. The function leaves the caller's environment
unchanged, including on failure. An unsupported kind or missing selected script
raises `AshibaError` with the operation and next action.

### Extract recipes for product-specific work

Available since ashiba 0.2.0, `extract_recipe_archive` downloads or reads a recipe
archive, verifies its declared SHA-256, and extracts it into a directory owned by
the caller. Use it when product-specific work needs recipes outside the consumer's
locked dependency graph:

```python
import json
from pathlib import Path

from ashiba.build import extract_recipe_archive

declaration = json.loads(Path("recipes.json").read_text(encoding="utf-8"))
tree = extract_recipe_archive(
    declaration["location"],
    declaration["sha256"],
    Path("build/sdk-recipes"),
    conan_version="2.34.0",
)
recipe = tree / "recipes" / "product-sdk"
# Inspect or edit this recipe, then export it using the consumer's Conan command.
```

`location` accepts an HTTP(S) URL or a local path (`str` or `Path`). Local paths
are relative to the current working directory; resolve paths from declarations
stored elsewhere relative to the declaration file before calling. Pass the
consumer's pinned Conan version and, optionally, an `environ` mapping. GitHub
Release asset API URLs use the same `gh` authentication as `prepare`.
Pass `conan_executable` as an absolute `Path` to use a specific Conan CLI for
both the version check and any download that Conan performs.

The destination must be absent or an empty directory. A checksum mismatch leaves
it without extracted files, and an occupied destination is rejected before any
download or write. The returned value is the destination `Path`, containing the
archive's `recipes/<name>/` tree. The caller controls its lifetime, edits, and
exports. This operation leaves lock and profile checks to the caller; `prepare`
continues to verify locked revisions and export recipes for normal builds.

## Configuration

Python projects use `[tool.ashiba]` in `pyproject.toml`. C++ projects without a
Python package put the same keys at the top level of `ashiba.toml`, with
`conan-version = "2.34.0"`. In a directory containing both files, a
`pyproject.toml` with `[tool.ashiba]` takes precedence. A command can also name
an explicit configuration file. A minimal standalone `ashiba.toml` is:

```toml
conan-version = "2.34.0"
consumer = "conanfile.py"
lockfile = "conan.lock"
host-profile = "./profiles/host"
output = "build/ashiba"
```

Paths, including paths supplied through arguments and environment variables,
are relative to the configuration file's directory. Profile values containing
`/`, `\`, or a leading `.` are file paths; other values name Conan profiles.
Consumer, lockfile, profile files, and baseline files must exist. Output and
cache directories are created during preparation, not while reading settings.

In an extracted Python sdist, ashiba removes leading `..` components from
`[tool.ashiba]` paths for the consumer, lockfile, host and build profile files,
`recipes` and `binaries` declaration files, and the `baseline` file. For example,
an adjacent `../cpp/conan.lock` in a checkout must be included at
`cpp/conan.lock` in the sdist. ashiba resolves these paths only within the
sdist and stops with the setting name and expected path if an input is missing.

Relative `output`, `conan-home`, and `package-storage` paths, including values
from environment variables, start at the extracted sdist's directory when a
frontend builds the wheel from an sdist (`uv build`, `python -m build`, and
similar commands). PEP 517 hooks do not receive the location of the checkout
that produced the sdist. To reuse a Conan home and package storage prepared in
the checkout, pass their absolute paths through `ASHIBA_CONAN_HOME` and
`ASHIBA_PACKAGE_STORAGE`. To verify that an sdist builds on its own, pass new
absolute paths instead so that preparation does not rely on a cache from the
checkout.

| Key | Meaning |
| --- | --- |
| `consumer` | Required path to the Conan consumer file or directory. |
| `lockfile` | Required path to the Conan lockfile. |
| `host-profile` | Required host profile name or file path. |
| `build-profile` | Optional build profile name or file path; defaults to the selected host profile. |
| `output` | Required preparation output directory. |
| `mode` | `development` (default), `offline`, or `release`. |
| `stage` | `all` (default), `recipes`, `fetch`, or `install`. |
| `options` | Table of Conan option names to scalar values; default `{}`. |
| `conf` | Table of Conan configuration names to scalar values; default `{}`. |
| `recipes` | Optional recipe archive declaration, or the path to its JSON/TOML file. |
| `binaries` | Optional binary restoration declaration, or the path to its JSON/TOML file. |
| `baseline` | Existing accepted binary baseline file; required in release mode. |
| `conan-home` | Explicit Conan home, reusable across preparation stages. |
| `package-storage` | Explicit Conan package storage directory, reusable across stages. |
| `remote-binaries` | Boolean; default `false`. Only development mode permits `true`. |
| `remotes` | Nonempty list of distinct Conan remote names; default `["conancenter"]`. Online modes require Conan's name matching to select exactly the declared names before resolving the graph or refetching export sources for an sdist. Sdist creation reads this setting only when a refetch is needed. Offline mode ignores the list. |
| `conan-version` | Exact `X.Y.Z`, required only in `ashiba.toml`. Python projects use one `conan==X.Y.Z` in `[build-system].requires` instead. |
| `purposes` | Tables named `wheel`, `cpp`, and `test` that override settings for that purpose. |
| `platforms` | Tables named `linux-x86_64`, `windows-x86_64`, and `macos-aarch64` that override settings for the running platform. Allowed at the base and inside each purpose table. |

When `build-profile` is absent from all inputs, ashiba uses the host profile
selected after applying argument, environment, purpose, and platform precedence.
To change both profiles with `ASHIBA_HOST_PROFILE` or `--host-profile`, omit
`build-profile` from the file, including purpose and platform tables. An explicit
build profile keeps its normal priority: changing only the host profile leaves
a build profile declared in the file unchanged.

Purpose and platform tables may override every setting except `conan-version`.
Tables such as `options`, `conf`, `recipes`, and `binaries` replace the entire
lower-priority value. Python hooks use `wheel`; the command defaults to `cpp`.
For example:

```toml
[tool.ashiba.purposes.test]
host-profile = "./profiles/test"
output = "build/tests"
options = { "*:shared" = true }
```

In `ashiba.toml`, the corresponding table is `[purposes.test]`.

Platform selection uses `sys.platform` and `platform.machine()` in the shared
settings reader. Linux x86_64 selects `linux-x86_64`; Windows `win32` with
`AMD64` selects `windows-x86_64`; macOS `darwin` with `arm64` selects
`macos-aarch64`. The CPU part of a table name is `x86_64` or `aarch64`. The
machine spellings `x86_64` and `AMD64` select `x86_64`, and `arm64` and
`aarch64` select `aarch64`, without regard to case. As with Windows `AMD64`,
macOS reports `arm64` and uses it in wheel tags, while its table name uses
`aarch64`. For example, add these tables to a Python project's base
configuration:

```toml
[tool.ashiba.platforms.linux-x86_64]
host-profile = "./profiles/linux-host"
build-profile = "./profiles/linux-build"

[tool.ashiba.platforms.windows-x86_64]
host-profile = "./profiles/windows-host"
build-profile = "./profiles/windows-build"

[tool.ashiba.purposes.test]
output = "build/tests"
options = { "*:shared" = true }

[tool.ashiba.purposes.test.platforms.linux-x86_64]

[tool.ashiba.purposes.test.platforms.windows-x86_64]
host-profile = "./profiles/windows-test"
```

On Windows, the `test` purpose uses `windows-test` as the host profile,
`windows-build` as the build profile, and `build/tests` as the output. On Linux,
the empty purpose platform row inherits the Linux profiles and the purpose's
output and options. For `ashiba.toml`, remove the `tool.ashiba.` prefix from
these table names.

When `load_settings` reads settings for the running platform, every base or
selected purpose table that declares `platforms` must include a row for that
platform. If a row is missing, ashiba stops and names the row to add. An
empty row inherits the enclosing scope's values. Scopes without `platforms`
use their ordinary settings. Unknown platform names and unsupported hosts
stop loading when platform selection is requested. Platform rows cannot
contain further `platforms` or `purposes` tables. Relative paths
retain the configuration and external declaration directory rules. Files for
unselected platforms need not exist. When creating an sdist, `Backend()`
uses the configured `wheel` platforms and needs no row for the build host.

### Recipe archives

The `recipes` declaration has these keys:

| Key | Meaning |
| --- | --- |
| `location` | Required local archive path or HTTP(S) URL. |
| `sha256` | Required 64-digit hexadecimal SHA-256 digest of the archive. |
| `names` | Required nonempty list of distinct recipe names, matched to exact locked revisions. |
| `include-sdist` | Boolean, default `false`; bundle the locked recipe exports in the consumer's sdist. |

For an inline declaration, use `[tool.ashiba.recipes]` or `[recipes]`. A
declaration can instead live in a separate JSON or TOML file that uses the same
keys, so the values are written in one place:

```toml
[tool.ashiba]
# Other required settings go here.
recipes = "inputs/recipes.toml"
```

`inputs/recipes.toml` contains the declaration keys directly, without a
`[recipes]` header. A JSON file contains the equivalent object. Its local
`location` path is relative to that declaration file's directory.

For recipe archive downloads, ashiba runs `conan source` in a temporary
directory with its own `.conanrc`, so relative paths in environment variables
other than `PATH` resolve from that directory. Before starting `conan source`,
ashiba converts relative `PATH` entries to absolute paths using the caller's
working directory.

ashiba reads and validates the recipe declaration when preparation uses it.
The `recipes` stage uses the declaration in every mode. Online `fetch` and
`all` use it to prepare recipes. During sdist creation, `include-sdist`
controls whether a wheel platform contributes its declared recipes.
Offline `fetch` and `all`, and `install` in every mode, can run with a prepared
Conan cache even if the declaration file is missing. Displaying or comparing
the settings also leaves the declaration unread.

The tar archive contains `recipes/<name>/conanfile.py` and the other files
exported by each declared recipe. ashiba verifies the SHA-256 before extraction
and checks exported revisions against the lockfile. In online preparation,
ashiba checks each bundled recipe against its locked revision. For each name
without a bundled recipe, it uses the exact revision from the Conan cache
when available. If any names are still missing, ashiba verifies and extracts
the archive once.

A cached recipe with the locked revision is used without comparing it with the
archive. Preparation in a reused Conan home can therefore succeed even when the
archive exports a different revision, while a build with an empty cache stops
at `verify recipe revision`. After changing the recipe declaration or the
lockfile, run the `recipes` stage with an empty Conan home and package storage
to check that they agree:

```sh
check="$(mktemp -d)"
ashiba prepare . --purpose cpp --mode development --stage recipes \
  --conan-home "$check/home" --package-storage "$check/storage" \
  --output "$check/output"
```

This retrieves the archive and exports the declared recipes, but does not
restore binaries or run `conan install`. Set both directories: with only an
empty Conan home, a configured `package-storage` can still supply cached
recipes. Repeat the check for each purpose, and on each platform, that selects
a different recipe declaration or lockfile.

With `Backend()`, sdist creation bundles locked recipe exports under
`ashiba-recipes/` for every wheel platform with `include-sdist = true`,
regardless of the build host. If both the base and wheel purpose have a
platform table, only platforms present in both tables are used. With no
platform tables or with explicit `Backend(settings=...)`, the backend uses a
single setting. If a wrapper sets `recipes.names` to an empty tuple, ashiba
returns the scikit-build-core sdist unchanged without reading the lockfile
or running Conan. A recipe declaration in a configuration file requires
a nonempty list of names when bundling is enabled.

If any target platform locks a bundled recipe name to a different complete
reference, sdist creation stops and reports the conflicting locks, including
conflicts from platforms with `include-sdist = false`.

`Backend()` selects the mode, Conan home, and package storage for the entire
sdist build from one platform. It uses the host's settings if the host
contributes recipes. Otherwise, it uses the first contributing platform in
the supported order (Linux, Windows, macOS). `ASHIBA_MODE` overrides the mode
in the file. Set `ASHIBA_MODE=offline` to build the whole sdist offline.
`Backend(settings=...)` uses the mode in the settings supplied by the wrapper.
Creating an sdist in release mode requires neither `binaries` nor `baseline`.

Offline sdist creation requires the locked recipes and their export sources
directories (`es`, which may be empty) in the selected Conan cache, even when
rebuilding from an extracted sdist. For recipes prepared online, use the same
persistent Conan home and package storage for a later offline build.

In development and release modes, if a cached recipe lacks `es`, ashiba
refetches the exact locked recipe from the wheel platform's declared
`remotes`. It uses the selected Conan home's registered remotes and
authentication with temporary package storage. The selected cache's recipe
stays unchanged.

For each name, ashiba writes one file, `ashiba-recipes/<name>/recipe.tgz`.
The pinned Conan CLI must support `conan cache save --no-source` (tested with
Conan 2.34.0). The file contains the locked recipe's export, export sources,
manifest, and recipe metadata. Check that the metadata is suitable for
distribution. The archive excludes binaries and the working source directory.
Conan can produce different bytes each time it saves a recipe, so repeated
sdist builds can also differ byte for byte.

Keep other inputs outside the directories of the recipes you bundle. The
backend replaces each such directory in the sdist. Files hard-linked to
replaced entries elsewhere in the sdist retain their original contents.

In every mode, ashiba reads each saved recipe from the finished sdist before
publishing it. It checks the archive members and the single recipe reference
in `pkglist.json`, restores the recipe into a separate empty Conan home, and
checks the complete reference against the lock. It requires the export, the
`es` directory, and all export sources listed in the manifest, then runs
`conan cache check-integrity`.
This verification uses no remotes or authentication. If any check fails,
ashiba leaves any existing sdist untouched.

In development and release modes, preparation from an extracted sdist
verifies the locked recipe before using the selected Conan cache. It reuses
a complete entry, restores a missing entry, or fills in unfetched export
sources from the bundled recipe with `conan cache restore`. Older bundles
without an `es` directory remain readable if their integrity checks pass.
The recipe's export hooks do not run during restoration. Offline preparation
uses only the selected cache and does not restore bundles into it.

If an offline sdist build reports missing export sources, select a complete
cache or retry with `ASHIBA_MODE=development`. For a failed refetch, verify
that the declared remote is registered and enabled in the selected Conan
home and that your login can access the locked revision. To populate a cache
from the declared recipe archive, set **both** `ASHIBA_CONAN_HOME` and
`ASHIBA_PACKAGE_STORAGE` to empty directories and retry in development mode.
If a wrapper supplies these settings, change them in the wrapper. If the
bundle fails verification, rebuild the sdist with a complete cache and the
matching lock.

A checkout or extracted sdist can supply `ashiba-recipes/<name>/conanfile.py`
and its inputs. In this case ashiba exports a temporary copy and compares
the resulting reference with the lock. Keep these inputs separate from
`recipe.tgz`. A directory containing a saved recipe must contain only that
regular file.

For wrappers calling `prepare` with `stage="recipes"` and inclusion enabled,
`recipe_folders` combines the export and export sources into one directory
per name. Conflicting files at the same relative path stop this operation.
The saved recipe in the sdist keeps the two trees separate.

Include your backend wrapper, source, profiles, lockfiles, and external recipe
declarations needed by the wheel builds in the sdist.

### Binary restoration

The `binaries` declaration has these required keys:

| Key | Meaning |
| --- | --- |
| `repository` | GitHub repository in `owner/repository` form containing the binary catalog and restoration tool. |
| `catalog-tag` | Tag identifying the binary catalog. |
| `catalog-sha256` | Required 64-digit hexadecimal SHA-256 digest of the catalog. Uppercase digits are normalized to lowercase. |
| `tool-commit` | Full lowercase 40-digit Git commit containing `tools/binary_cache.py`. |

Use `[tool.ashiba.binaries]`, `[binaries]`, or a path such as
`binaries = "inputs/binaries.json"`. For example:

```toml
[tool.ashiba.binaries]
repository = "example/dependencies"
catalog-tag = "binary-v1"
catalog-sha256 = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
tool-commit = "0123456789abcdef0123456789abcdef01234567"
```

An external file contains the four keys directly, without a table header.
Replace the example digest with the SHA-256 of your catalog. The pinned tool
verifies the catalog against this digest before restoring any binaries. A missing
or malformed digest is a settings error; a catalog mismatch stops preparation
before `conan install` or CMake configuration. When the pinned tool reports the
mismatch, the error says that the catalog SHA-256 differs from
`binaries.catalog-sha256`, shows the declared and actual digests, and asks you to
set `catalog-tag` and `catalog-sha256` to values of the same binary generation:

```text
restore dependency binaries: catalog SHA-256 differs from binaries.catalog-sha256 (declared <declared digest>, actual <actual digest>). Next: set binaries.catalog-tag and binaries.catalog-sha256 to values of the same binary generation, then retry ashiba prepare
```

The two digests are the only part of the tool's output that ashiba shows. Other
restoration failures keep the tool's output private and list the inputs to check.

The pinned tool supplies the `restore` command and a schema-1 report
with `restored` and `misses` lists. Supply the accepted `baseline` file as well;
restoration runs when both the binary declaration and baseline are present.
The result is recorded in `output/restore.json`.

Authenticated recipe asset downloads and binary restoration use GitHub CLI
authentication. GitHub Release asset API URLs use the configured `gh` account;
other HTTP(S) recipe URLs download anonymously. Credentials are scoped to the
retrieval operation and are removed before compilation.

## Modes and preparation stages

| Mode | Binary sources | Missing binaries |
| --- | --- | --- |
| `development` | Cache and optional binary archives; remote binaries require `remote-binaries = true`. | Build dependencies from source, including CMake and Ninja when remote binaries are enabled. When remote binaries are disabled, stop if CMake or Ninja binaries are missing. |
| `offline` | Prepared cache only; no remote access or archive retrieval. | Stop and request cache preparation. |
| `release` | Binary archives and cache; remotes supply recipes only. Requires `binaries` and `baseline`. | Build other dependencies from source; stop if CMake or Ninja binaries are missing. |

A binary is missing when the mode's sources contain neither the requested
package ID nor a binary that Conan can select as compatible. Every mode uses an
available compatible binary before building the dependency from source or
stopping. Conan and the dependency's recipe determine compatibility.

Select one mode. The command rejects simultaneous mode choices before starting
Conan. Release and offline modes reject `remote-binaries = true`.

Development and release modes resolve recipes only from the names declared in
`remotes`, defaulting to `["conancenter"]`. An absent or disabled declared remote
in the selected Conan home stops preparation before dependency resolution.
Conan matches names as patterns using the operating system's normalization rules.
For stages other than `recipes`, before fetching recipes or starting a graph,
binary restoration, or installation, ashiba checks that every declared name
matches at least one enabled remote and that the selected names together equal
the declared names. An unintended match
(including case or slash differences on Windows), or a name that matches no
remote, stops preparation with the affected names and instructions to rename
registrations or disable unintended remotes. Pattern characters are permitted
when this check succeeds. Ashiba does not change remote registrations to make
the selection succeed.
Consumers using another remote must declare its name when upgrading to 0.4.0.
This selection applies to dependency graphs, binary restoration, and
`conan install`; it does not enable remote binary downloads in release mode.

After validating the selection, ashiba updates `recipes-only` only for declared,
enabled remotes whose current value differs from the requested binary policy.
The updates are saved in the selected Conan home and persist even if preparation
fails. Use a dedicated Conan home for builds that need a different remote binary
policy.
Undeclared and disabled remotes keep their settings. A repeated selection with
the same policy does not run `conan remote update`. Changes in the default user
home are announced only when a remote actually needs updating. Offline mode
and the `recipes` stage skip remote validation and updates.

| Stage | Operations |
| --- | --- |
| `recipes` | Check the Conan CLI and prepare the declared locked recipes; no binary restoration or install. In offline mode, use cached locked recipes. |
| `fetch` | Prepare recipes and restore binaries when configured in an online mode; no `conan install`. |
| `install` | Use the prepared cache, run `conan install`, and obtain the generated build environment. No authenticated archive retrieval. |
| `all` | Complete preparation (default). |

In release mode, `fetch` checks that CMake and Ninja binaries are cached after
restoration and before reporting success. Missing tool binaries stop preparation
and leave `restore.json` available for inspection.

Pass identical consumer, lockfile, profiles, options, and conf to the fetch and
install stages, and reuse their Conan home and package storage. Wheel and
editable builds require `all` or `install` so that preparation returns a
toolchain. Preparation writes outside the source directory by default. To
request Conan user presets in the source directory, explicitly set
`conf = { "tools.cmake.cmaketoolchain:user_presets" = "CMakeUserPresets.json" }`.

### Keep GitHub credentials out of a container build

Run `fetch` on a host with `gh` authentication, then run `install` in the
container. The container needs neither `gh` nor a token. Create a new Conan home
and package storage for each job and mount both at the same absolute paths:

```sh
job=/absolute/path/to/new-job-directory
mkdir -p "$job/home" "$job/packages"
export ASHIBA_MODE=release ASHIBA_BASELINE=/absolute/path/to/baseline.json
export ASHIBA_CONAN_HOME="$job/home" ASHIBA_PACKAGE_STORAGE="$job/packages"

ashiba prepare /absolute/path/to/project --purpose wheel --stage fetch --output "$job/fetch"

docker run --rm \
  --volume "$job:$job" \
  --volume /absolute/path/to/project:/absolute/path/to/project:ro \
  --volume "$ASHIBA_BASELINE:$ASHIBA_BASELINE:ro" \
  --env ASHIBA_MODE --env ASHIBA_BASELINE \
  --env ASHIBA_CONAN_HOME --env ASHIBA_PACKAGE_STORAGE \
  --env ASHIBA_STAGE=install --env ASHIBA_OUTPUT="$job/install" \
  build-image uv build --wheel --out-dir "$job/dist" /absolute/path/to/project
```

Mount every build input. If the C++ sources are beside the Python project, mount
their common parent directory instead of the project directory.

Use the same purpose, profiles, options, and conf for both stages. The command
defaults to the `cpp` purpose, while wheel hooks use `wheel`. Write compiler
settings explicitly in the profiles so that the host and container resolve the
same packages.

`fetch` verifies the binary catalog, binary archives, and any recipe archive
it needs on the host. `install` uses the prepared cache. Dependencies without
a matching binary are built in the container and can still need network access
for their public sources. Check `restore.json` from `fetch` and
`install-graph.json` from `install` to see which packages were restored or built.

## Command and environment variables

Install the tools for a standalone C++ project, then prepare its `ashiba.toml`:

```sh
uv tool install ashiba==0.22.0
uv tool install conan==2.34.0
ashiba prepare . --purpose cpp --stage all
```

`ashiba prepare [project]` accepts a directory or explicit configuration file;
`project` defaults to `.`. `--purpose` accepts `cpp` (default), `wheel`, or `test`.
`ashiba prepare --help` describes the complete command.

`ashiba --version` prints the installed version as one line, `ashiba <version>`,
and exits with `0`. It needs no configuration file or Conan CLI, so a build can
record the ashiba version it used.

Build choices for `ashiba prepare` are:

| Argument | Environment variable | Values |
| --- | --- | --- |
| `--mode` | `ASHIBA_MODE` | `development`, `offline`, `release`; `--offline` and `--release` are aliases. |
| `--stage` | `ASHIBA_STAGE` | `recipes`, `fetch`, `install`, `all`. |
| `--host-profile` | `ASHIBA_HOST_PROFILE` | Host profile name or path. |
| `--build-profile` | `ASHIBA_BUILD_PROFILE` | Build profile name or path; uses the selected host profile when absent from all inputs. |
| `--output` | `ASHIBA_OUTPUT` | Output directory. |
| `--baseline` | `ASHIBA_BASELINE` | Accepted binary baseline file. |
| `--conan-home` | `ASHIBA_CONAN_HOME` | Conan home directory. |
| `--package-storage` | `ASHIBA_PACKAGE_STORAGE` | Conan package storage directory. |
| `--remote-binaries` / `--no-remote-binaries` | `ASHIBA_REMOTE_BINARIES` | `1` or `0` in the environment. |

Priority is **command arguments > environment variables > selected purpose's
platform settings > selected purpose settings > base platform settings > base
file settings**. `load_settings(project, *, purpose="wheel",
overrides=None, environ=None)` accepts the nine hyphenated TOML names in the
table plus `lockfile`, `recipes`, `conan-executable`, `host-profile-overlays`,
and `build-profile-overlays`. Python overrides take precedence over environment
variables. `lockfile` and `recipes` can be configured in the project file or
overridden in Python. `conan-executable` and the profile overlay keys are
available exclusively through Python.
Pass `purpose` directly to `load_settings`.

Pass a file path for `lockfile` and a JSON or TOML file path or declaration
table for `recipes`. Each override replaces its selected configuration value
in full. Relative override paths and inline archive locations start at the
selected configuration file's directory. Archive locations in external
declarations start at the declaration file's directory. In an extracted sdist,
ashiba uses explicit wrapper paths as supplied. For a configured recipe
declaration path that starts with `..`, ashiba looks only inside the sdist when
an operation uses the declaration.

Without an explicit Conan home, preparation uses `CONAN_HOME` if set, otherwise
`output/home`. Ashiba expands `~` in `CONAN_HOME` and passes the resulting
absolute path to Conan with any trailing separators intact. For an explicit home
from `conan-home`, `ASHIBA_CONAN_HOME`, or `--conan-home`, ashiba passes the
absolute path with its symlinks intact. If you select a home and omit
`package-storage`, ashiba uses the storage that Conan reports for that home.
Conan defaults to `<home>/p` when it has no `core.cache:storage_path` setting.
Ashiba preserves that home's `global.conf`, including its modification time.
If you omit both home and storage, ashiba uses `output/home` and
`output/packages`.

After checking the pinned Conan version, preparation runs `conan config home`
with the same executable, child environment, and working directory.
Preparation stops before configuring the cache or fetching dependencies if
Conan reports a different home or ashiba cannot verify the result. If a
`.conanrc` in the working directory or an ancestor selects another home,
point it at the home chosen by `conan-home`, `ASHIBA_CONAN_HOME`, or
`CONAN_HOME` as applicable. You can also remove the conflicting
`conan_home` entry from `.conanrc` or choose the same home in ashiba.

Wrappers that need the verified absolute path before preparation can call
`ashiba.build.check_conan_home`:

```python
from ashiba.build import check_conan_home, load_settings

settings = load_settings(".")
home = check_conan_home(settings)
```

Use the same settings, environment, and working directory for the subsequent
preparation. The returned `Path` identifies the directory and omits any
trailing separators. To supply a custom environment, pass the mapping as `environ`
to `load_settings`, `check_conan_home`, and `prepare`. The wrapper check
performs the version and home checks and raises `AshibaError` if they fail.
Conan's `config home` can initialize `global.conf` in an empty Conan home.

When the requested storage differs from Conan's effective path, ashiba writes
`core.cache:storage_path` to `global.conf` and checks the effective path again
before fetching dependencies. If a higher-priority setting such as
`global_user.conf` still selects a different path, preparation stops. Correct
or remove the overriding setting, or select another Conan home. If an existing
setting names an unusable directory, preparation stops at the Conan version
check and shows how to correct the setting or select another home. The error
also gives the CLI installation command in case the home configuration is valid.
Use a shared Conan home sequentially.

Use the same `CONAN_HOME` or the same explicit home setting for every stage.
If `CONAN_HOME` ends with a separator, passing the reported `conan_home` as
`conan-home` in a later stage drops that separator. This can change the value
of `{{ conan_home_folder }}` and the package storage. The following commands
select the same explicit home and package storage for both stages.

```sh
ashiba prepare . --stage fetch --conan-home build/cache/home --package-storage build/cache/packages
ashiba prepare . --stage install --conan-home build/cache/home --package-storage build/cache/packages
```

On Windows, ashiba puts the directory of the Python running it first on the
`PATH` of the Conan processes it starts. Dependency builds that start `python`,
such as those using ConanCenter's Meson package, therefore work from a cmd
whose `PATH` has no `python`. ashiba still selects the Conan CLI from the caller's
`PATH`. The caller's environment, the environment returned by preparation, and
the generated activation scripts do not gain this entry. Linux and macOS keep
the caller's `PATH` for Conan.

On success, the command prints JSON with `output`, `toolchain`, `conan_home`,
`package_storage`, `restore_report`, `install_graph`, `built_packages`, and
`activation`. `install_graph` is the path to `output/install-graph.json` and
`built_packages` lists the complete source-built package references, sorted and
deduplicated. When no packages were built from source, the list is empty.
Stages `recipes` and `fetch` return `install_graph: null` and
`built_packages: []`. Each `activation` value is a script path string:

| Key | Environment | Script |
| --- | --- | --- |
| `sh` | Build, POSIX shell | `conanbuild.sh` |
| `cmd` | Build, Windows cmd, including MSVC | `conanbuild.bat` |
| `run_sh` | Runtime, POSIX shell | `conanrun.sh` |
| `run_cmd` | Runtime, Windows cmd | `conanrun.bat` |

Only generated scripts appear. Recipes and fetch stages return an empty
`activation`; disabling Conan's run environment generation omits `run_sh` and
`run_cmd` while preparation still succeeds. For example, Linux full preparation
can return:

```json
{
  "output": "/project/build/ashiba",
  "toolchain": "/project/build/ashiba/conan_toolchain.cmake",
  "conan_home": "/project/build/ashiba/home",
  "package_storage": "/project/build/ashiba/packages",
  "restore_report": null,
  "install_graph": "/project/build/ashiba/install-graph.json",
  "built_packages": [],
  "activation": {
    "sh": "/project/build/ashiba/conanbuild.sh",
    "run_sh": "/project/build/ashiba/conanrun.sh"
  }
}
```

Source the returned build script in a POSIX shell on Linux or macOS, or `call`
it in Windows cmd, then invoke CMake in that shell using the returned toolchain
path. Apply the run script in the shell used to execute tests or consumers.
Exit codes are `0` for success, `1` for a settings or preparation failure, and
`2` for invalid command arguments. Errors describe the failed operation and the
next action.

When a Conan operation below fails, ashiba can record standard output and
standard error as UTF-8 and include the log path in the error. For preparation,
wheel builds, and editable builds, logs are under the preparation output directory.
During sdist creation, logs are under a dedicated system temporary directory.

| Failed operation | Log file relative to the output or temporary directory |
|---|---|
| Dependency installation (`conan install`) | `logs/install-dependencies.log` |
| Build tool binary check (`conan graph info`) | `logs/check-build-tool-binaries.log` |
| Remote listing (`conan remote list`) | `logs/list-remotes.log` |
| Recipe export (`conan export`) | `logs/export-recipe.log` |
| Recipe refetch (`conan download`) | `logs/download-recipe.log` |
| Recipe cache lookup (`conan list` or `conan cache path`) | `logs/cache-path.log` |
| Recipe integrity check (`conan cache check-integrity`) | `logs/check-recipe-integrity.log` |
| Recipe archive creation and option check (`conan cache save`) | `logs/cache-save.log` |
| Recipe restoration (`conan cache restore`) | `logs/cache-restore.log` |

An expected cache miss or an absent optional export sources directory
does not produce a log. When checking a bundled recipe in an isolated Conan
home, ashiba checks that command's authentication inputs and writes eligible
logs to the same location as other recipe operations. The sdist creation hook
removes its working files on exit. If a Conan failure was recorded, the log
and its parent directories remain in the system temporary directory at the
path reported in the error, even if cleanup of working files fails. Working
files that could not be removed may remain. If no log was recorded, the hook
removes all its temporary directories.

Each file contains the last recorded failure for that operation, with standard
output followed by standard error. Read the log for Conan's explanation, then
follow the error's next action. If the log cannot be written, the error still
identifies the original failed operation and the log path that could not be
written.

Ashiba skips the log when it detects any of the following Conan authentication
inputs or cannot determine whether they are present. An sdist recipe refetch
uses the selected Conan home's authentication inputs with temporary package
storage.

- `CONAN_LOGIN_USERNAME` or `CONAN_PASSWORD` in Conan's environment, including
  the forms with a remote name appended (for example, `CONAN_PASSWORD_MYREMOTE`).
- `source_credentials.json`, `credentials.json`,
  `extensions/plugins/auth_source.py`, or `extensions/plugins/auth_remote.py`
  in the home Conan selects, including a home selected through `.conanrc`.
- A saved remote login or a selected remote user reported by Conan. Preparation
  checks saved logins only for commands without `--no-remote`.

When preparation skips the log, it leaves any previous log in place. The
current error reports the failed operation and next action without naming that
file. Credentials embedded in URLs, client certificates and proxies configured
in `global.conf`, netrc credentials, and authentication handled by consumer
recipes are outside these checks. Raw logs can contain authentication values
from those sources.

Authenticated archive downloads, binary tool downloads, and binary restoration
do not record command output. Do not embed credentials in Conan remote URLs;
Conan may include those URLs in diagnostics. Use `conan remote login` instead.

## SDK archives and stub generation

`ashiba.sdk.build_archive(output, files, *, executable=())` writes a reproducible
`.tar.gz` and returns its `Path`. `files` maps safe relative POSIX member names
to bytes. The consumer selects and verifies the contents, including SDK metadata
and licenses. Names listed in `executable` receive mode `0755`; others use `0644`.
For example:

```python
from pathlib import Path

from ashiba.sdk import build_archive

build_archive(
    Path("dist/sdk.tar.gz"),
    {"include/api.h": Path("include/api.h").read_bytes()},
)
```

`ashiba.stubs.generate_stubs(arguments, *, generator="nanobind.stubgen",
dll_directories=(), before_generate=None)` runs the chosen generator module in
the current process. Install that generator in the calling build environment.
Windows DLL directory registrations cover both the optional consumer callback
and the generator; they are released on success or failure. Other platforms
ignore `dll_directories`. The function restores `sys.argv`; call it serially and
scope other product-specific imports or environment changes in the wrapper.

```python
from pathlib import Path

from ashiba.stubs import generate_stubs

generate_stubs(
    ["-m", "example_native", "-o", "stubs"],
    dll_directories=[Path("build/bin").resolve()],
)
```

## Development

Install the locked development environment with
`uv sync --locked --python /usr/bin/python3.12` on Linux, or select a Python
3.12+ interpreter with `--python` on Windows and macOS. Tests use real Conan
commands with temporary caches, local fixtures, and isolated configuration.
They do not need credentials, private repositories, or network access. The
native build fixtures require a C++ compiler on the test host; the development
environment provides CMake and Ninja.

```sh
uv run pytest -n 8
uv run ruff check .
uv run ruff format --check .
uv run tach check
```

Tests run in parallel with pytest-xdist: choose the `-n` worker count from the
CPUs you can use, or omit `-n` to run them serially. The Tach pytest plugin is
disabled; the explicit module boundary test runs `tach check`. Declare permitted dependencies and public names in `tach.toml`
when adding a product module.

Build the wheel and sdist with `uv build`. Hatchling and hatch-vcs derive the
version from Git tags of the form `vX.Y.Z`. Both distributions include the MIT
license and the sdist includes the changelog. Once build dependencies are
cached, `uv build --offline` also builds a wheel from the sdist without network
access.
