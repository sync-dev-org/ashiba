# ashiba

ashiba prepares Python packages with C++ code before CMake runs, then passes the
build to scikit-build-core. It checks the pinned Conan CLI, verifies and exports
locked recipes, restores dependency binaries, runs `conan install`, and applies
the generated build environment, including MSVC on Windows. C++ repositories
without a Python package use the same preparation through `ashiba prepare`.

ashiba supports Python 3.12 or later on Linux x86_64 and Windows x86_64.
It is distributed under the [MIT license](https://github.com/sync-dev-org/ashiba/blob/main/LICENSE).

## Use a Python build wrapper

In the consuming project's `pyproject.toml`, pin ashiba and Conan in the build
requirements and put the wrapper on `backend-path`:

```toml
[build-system]
requires = ["ashiba==0.4.1", "conan==2.34.0", "scikit-build-core>=1.1,<2"]
build-backend = "backend"
backend-path = ["_build"]

[tool.ashiba]
consumer = "conanfile.py"
lockfile = "conan.lock"
host-profile = "./profiles/host"
build-profile = "./profiles/build"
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
)
```

The consumer provides its Conan recipe, lockfile, profiles, CMake project, and
scikit-build-core settings. Use `CMakeToolchain` and `VirtualBuildEnv` generators
in the Conan consumer. Pin CMake and Ninja through the consumer's Conan tool
requirements and lockfile; their binaries must already be cached or restored
unless development mode explicitly allows remote binaries. Tool requirements
and profiles must also supply them when building dependencies from source.

Run a normal build frontend such as `uv build` from the consuming project.
ashiba checks the exact `conan==X.Y.Z` build requirement against the CLI it finds.
It does not install Conan as its own dependency. Requirement hooks do not fetch
or install native dependencies or add the Python CMake and Ninja packages.
Each wheel or editable build prepares the native dependencies once before
calling scikit-build-core.

Include `_build/backend.py`, the Conan inputs, and any adjacent C++ sources in
the consumer's sdist configuration. Paths such as `../cpp` are supported in a
checkout; when that path is absent in an extracted sdist, ashiba also looks for
`cpp` inside the project. An explicit CMake toolchain bypasses Conan preparation;
the caller supplies the corresponding CMake and Ninja environment.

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
build_wheel = backend.build_wheel
build_editable = backend.build_editable
build_sdist = backend.build_sdist
```

`Settings` and `PreparationResult` are also exported by `ashiba.build` for type
annotations. `PreparationResult` exposes `output`, `toolchain`, `environment`,
`conan_home`, `package_storage`, `recipe_references`, `restore_report`, and
`recipe_folders`. Recipes-only and fetch-only preparation return no toolchain.
The caller's environment is restored after each backend call, including failures.
A configured scikit-build-core `build-dir` and its toolchain remain available
after a build; otherwise the backend uses a temporary native build directory.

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
build_wheel = enclosed(backend.build_wheel)
build_editable = enclosed(backend.build_editable)
build_sdist = enclosed(backend.build_sdist)
```

If the consumer provides additional hooks, including metadata hooks, enclose
those in the same context manager. ashiba exports the six hooks shown above.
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
build-profile = "./profiles/build"
output = "build/ashiba"
```

Paths, including paths supplied through arguments and environment variables,
are relative to the configuration file's directory. Profile values containing
`/`, `\`, or a leading `.` are file paths; other values name Conan profiles.
Consumer, lockfile, profile files, and baseline files must exist. Output and
cache directories are created during preparation, not while reading settings.

| Key | Meaning |
| --- | --- |
| `consumer` | Required path to the Conan consumer file or directory. |
| `lockfile` | Required path to the Conan lockfile. |
| `host-profile` | Required host profile name or file path. |
| `build-profile` | Required build profile name or file path. |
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
| `remotes` | Nonempty list of distinct Conan remote names; default `["conancenter"]`. Online modes require Conan's name matching to select exactly the declared names before resolving the graph. Offline mode ignores the list. |
| `conan-version` | Exact `X.Y.Z`, required only in `ashiba.toml`. Python projects use one `conan==X.Y.Z` in `[build-system].requires` instead. |
| `purposes` | Tables named `wheel`, `cpp`, and `test` that override settings for that purpose. |

Purpose tables may override every setting except `conan-version`. Tables such
as `options`, `conf`, and `recipes` replace the base table rather than merging
its individual entries. Python hooks use `wheel`; the command defaults to `cpp`.
For example:

```toml
[tool.ashiba.purposes.test]
host-profile = "./profiles/test"
output = "build/tests"
options = { "*:shared" = true }
```

In `ashiba.toml`, the corresponding table is `[purposes.test]`.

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

The tar archive contains `recipes/<name>/conanfile.py` and the other files
exported by each declared recipe. ashiba verifies the SHA-256 before extraction
and checks exported revisions against the lockfile. Exact cached recipes avoid archive retrieval and
authentication. With `include-sdist = true`, sdist creation exports locked
recipes and bundles them under `ashiba-recipes/`; subsequent builds use those
bundled recipes without downloading the archive again. The consumer must
include its wrapper, source, profiles, and lockfile in the sdist as well.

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
before `conan install` or CMake configuration.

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
| `development` | Cache and optional binary archives; remote binaries require `remote-binaries = true`. | Build dependencies from source. CMake and Ninja binaries must already be available when remote binaries are disabled. |
| `offline` | Prepared cache only; no remote access or archive retrieval. | Stop and request cache preparation. |
| `release` | Binary archives and cache; remotes supply recipes only. Requires `binaries` and `baseline`. | Build other dependencies from source; stop if CMake or Ninja binaries are missing. |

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

| Stage | Operations |
| --- | --- |
| `recipes` | Check the Conan CLI and export declared locked recipes; no binary restoration or install. In offline mode, use cached locked recipes. |
| `fetch` | Export recipes and restore binaries when configured; no `conan install`. |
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

## Command and environment variables

Install the tools for a standalone C++ project, then prepare its `ashiba.toml`:

```sh
uv tool install ashiba==0.4.1
uv tool install conan==2.34.0
ashiba prepare . --purpose cpp --stage all
```

`ashiba prepare [project]` accepts a directory or explicit configuration file;
`project` defaults to `.`. `--purpose` accepts `cpp` (default), `wheel`, or `test`.
`--help` describes the complete command. Build choices are:

| Argument | Environment variable | Values |
| --- | --- | --- |
| `--mode` | `ASHIBA_MODE` | `development`, `offline`, `release`; `--offline` and `--release` are aliases. |
| `--stage` | `ASHIBA_STAGE` | `recipes`, `fetch`, `install`, `all`. |
| `--host-profile` | `ASHIBA_HOST_PROFILE` | Host profile name or path. |
| `--build-profile` | `ASHIBA_BUILD_PROFILE` | Build profile name or path. |
| `--output` | `ASHIBA_OUTPUT` | Output directory. |
| `--baseline` | `ASHIBA_BASELINE` | Accepted binary baseline file. |
| `--conan-home` | `ASHIBA_CONAN_HOME` | Conan home directory. |
| `--package-storage` | `ASHIBA_PACKAGE_STORAGE` | Conan package storage directory. |
| `--remote-binaries` / `--no-remote-binaries` | `ASHIBA_REMOTE_BINARIES` | `1` or `0` in the environment. |

Priority is **command arguments > environment variables > selected purpose
settings > base file settings**. `load_settings(project, *, purpose="wheel",
overrides=None, environ=None)` applies the same precedence: `overrides` uses the
hyphenated TOML names for the nine build choices in the table. Purpose selection
is an explicit argument, not an `ASHIBA_*` variable.

Without an explicit Conan home, preparation uses `CONAN_HOME` if set, otherwise
`output/home`. Package storage defaults to `<explicit Conan home>/p` or
`<CONAN_HOME>/p`; without either home selection it defaults to `output/packages`.
Reuse the paths returned by the first stage when splitting preparation:

```sh
ashiba prepare . --stage fetch --conan-home build/cache/home --package-storage build/cache/packages
ashiba prepare . --stage install --conan-home build/cache/home --package-storage build/cache/packages
```

On success, the command prints JSON with `output`, `toolchain`, `conan_home`,
`package_storage`, `restore_report`, and `activation`. Activation paths are
`activation["sh"]` for a POSIX shell and `activation["cmd"]` for Windows cmd when
Conan generated those scripts. Source the returned `conanbuild.sh` path on
Linux or `call` the returned `conanbuild.bat` path in Windows cmd, then invoke
CMake in that shell using the returned toolchain path. Exit codes are `0` for
success, `1` for a settings or preparation failure, and `2` for invalid command
arguments. Errors describe the failed operation and the next action.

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
3.12+ interpreter with `--python` on Windows. Tests use real Conan commands
with temporary caches, local fixtures, and isolated configuration. They do not
need credentials, private repositories, or network access. The native build
fixtures require a C++ compiler, CMake, and Ninja on the test host.

```sh
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv run tach check
```

The Tach pytest plugin is disabled; the explicit module boundary test runs
`tach check`. Declare permitted dependencies and public names in `tach.toml`
when adding a product module.

Build the wheel and sdist with `uv build`. Hatchling and hatch-vcs derive the
version from Git tags of the form `vX.Y.Z`. Both distributions include the MIT
license and the sdist includes the changelog. Once build dependencies are
cached, `uv build --offline` also builds a wheel from the sdist without network
access.
