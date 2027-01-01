# Changelog

## 0.22.1

A bug fix for Windows. There are no breaking changes or migrations.

- Activate Conan's build and runtime environments on recent Windows versions
  when the supplied base environment has no `SYSTEMROOT`, including an empty
  environment. ashiba supplies the value from its own process, and the returned
  environment contains it.

## 0.22.0

- Refetch missing Conan recipe export sources from the declared wheel-platform
  remotes when building an sdist in development or release mode. Offline sdist
  builds now require the cached export sources directory, even when empty.
  If it is missing, select a complete cache or retry in development mode.
- Restore missing export sources from complete bundled recipes when preparing
  an extracted sdist in development or release mode.

## 0.21.0

- Allow consumer build environments to install scikit-build-core 1.2.
- Apply config-setting overrides to dynamic metadata in the wheel and editable
  metadata hooks so their `METADATA` matches the built wheel.

## 0.20.3

- Document how to check that the declared recipe archive and the lockfile
  agree when a reused Conan cache already holds the locked recipes. The
  package code is unchanged from 0.20.2.

## 0.20.2

- Keep Conan failure logs from sdist creation readable at the path shown in
  the error after the hook exits. Remove temporary recipe archives, Conan
  homes, and other working files.

## 0.20.1

- Preserve trailing path separators when passing a Conan home selected through
  `conan-home`, `ASHIBA_CONAN_HOME`, or a Python settings override to Conan.
  Cache templates that depend on the trailing separator keep using the same
  package storage as a direct Conan invocation.

## 0.20.0

- Bundle locked recipe exports from every configured wheel platform that
  requests inclusion in a single sdist. Report conflicting references for
  the same bundled recipe name before writing the archive. Explicit
  `Backend(settings=...)` uses a single setting. When a wrapper selects
  no recipe names, return the original sdist without reading the lockfile
  or running Conan.
- Store each recipe in `ashiba-recipes/<name>/recipe.tgz` using Conan's
  `cache save --no-source`. Include the locked export, export sources and
  metadata. Preserve the original contents of files hard-linked to replaced
  entries. The bytes of the saved recipe and the enclosing sdist can vary
  between builds.
- Verify each archive from the finished sdist in an empty Conan home in
  every mode. Publish the sdist only after the reference, export sources
  and Conan integrity checks pass.
- In development and release modes, verify saved recipes before restoring
  missing recipes or unfetched export sources into the selected cache.
  Reuse complete entries and stop on conflicts. Offline preparation uses
  only the prepared cache. Export local source recipes from temporary copies
  to preserve the original files.

### Migrating projects that use local or bundled recipes

1. For each bundled recipe name, align the recipe declarations and regenerate
   the locks so every wheel platform that pins that name uses the same
   complete reference, including the recipe revision. Check platforms with
   `include-sdist = false` too. A conflict stops sdist creation.
2. Use ashiba 0.20.0 or later both to create the sdist and to build from
   the new `ashiba-recipes/<name>/recipe.tgz` layout.
3. In the `[build-system]` table of `pyproject.toml`, pin a Conan version
   that supports `conan cache save --no-source` in `requires`, for example
   `"conan==2.34.0"`.
4. If an export hook in a checkout reads a shared file such as `../NOTICE`,
   move the file into `ashiba-recipes/<name>/` and update the hook to read
   it there. Even with `include-sdist = false`, ashiba exports a temporary
   copy of that recipe directory without its siblings.
5. If a local recipe supplies its own `recipe.tgz`, rename the file (for
   example, to `payload.tgz`), update the recipe's declarations and regenerate
   the lock. The name `recipe.tgz` is reserved for a saved Conan recipe and
   cannot coexist with other files in that directory.
6. Move the consumer's lockfile outside `ashiba-recipes/<name>/` and update
   the `lockfile` setting to point to its new location. When bundling that
   recipe, ashiba replaces the entire directory in the sdist.
7. If a local recipe uses `revision_mode = "scm"`, move it outside
   `ashiba-recipes/` but keep it in the original Git checkout. Ashiba's
   temporary copy lacks the Git history Conan needs to determine the revision.
   Commit the move and run `conan export` on the recipe in the clean checkout.
   Lock the resulting reference and run preparation with that lockfile and
   the same Conan home and package storage used for the export.

## 0.19.0

- Preserve trailing path separators when passing `CONAN_HOME` to Conan,
  including after expanding `~`.
- Pass explicit Conan homes to Conan with their symlinks intact. A home selected
  through a symlink can use a different package storage path, for example when
  `global.conf` uses `{{ conan_home_folder }}`. To keep an existing cache,
  explicitly set `package-storage` to its location, or rebuild the cache once
  at the new location.

## 0.18.0

- Add `ashiba.build.supplied_toolchain(hook, config_settings=None)` so wrappers
  can use the same toolchain selection as wheel and editable builds to determine
  whether the build will skip Conan preparation.
- Python wrappers can add ordered Conan profile overlays independently for host
  and build with the `host-profile-overlays` and `build-profile-overlays`
  overrides. Conan applies the main profile first in each context.
- Profile paths supplied through command arguments, environment variables,
  or Python overrides require a file at the specified location.
- Ashiba expands `~` in `CONAN_HOME` and rejects empty or relative values.
  Set `CONAN_HOME` to an absolute path or use a path beginning with `~`.
- Before starting Conan, Ashiba checks that the selected home path fits on
  one UTF-8 line and contains neither NUL nor the Unicode replacement
  character (U+FFFD). If Conan reports a different home, Ashiba stops without
  creating the selected home directory. A supplied CMake toolchain bypasses
  Conan setup.
- Recipe archive downloads use their own temporary Conan home even when the
  caller's `.conanrc` selects a different home.

## 0.17.0

- Python wrappers can select a Conan executable by absolute path with the
  `conan-executable` override in `load_settings`. Ashiba uses that file for the
  version and home checks, dependency preparation, and binary restoration
  without searching `PATH`. `extract_recipe_archive` accepts the same path
  through its `conan_executable` keyword.

## 0.16.0

- Add `ashiba.build.check_conan_home(settings, *, environ=None)` so wrappers
  can obtain the verified absolute Conan home before preparing dependencies.
- Preparation stops before configuring the cache or fetching dependencies if
  the effective Conan home cannot be verified or differs from the selected
  home. Builds that previously succeeded with a `.conanrc` selecting a
  different home now stop. Align the `.conanrc` and ashiba home settings
  before retrying.

## 0.15.0

- Preparation skips the raw failure log for `conan install`, `conan graph info`,
  and `conan export` when it detects Conan authentication inputs or cannot check
  for them. The error still names the failed operation and next action.
  Environments that keep authentication inputs configured also lose raw log
  details for failures unrelated to authentication.

## 0.14.0

- Python wrappers can override `lockfile` and `recipes` through
  `load_settings(..., overrides=...)`. `recipes` accepts a declaration table
  or a JSON or TOML file path. If your wrapper reads these inputs separately
  and replaces them after loading settings, pass them in `overrides` instead.
  Use absolute paths if your wrapper resolves them from the working directory.
  Relative overrides use the selected configuration file's directory.
- Preparation reads recipe declarations when it uses them. Offline `all` and
  `fetch`, and `install` in every mode, can use a prepared Conan cache when the
  declaration file is absent. Displaying or comparing settings leaves the
  declaration unread. For online preparation, a single build can use bundled
  recipes, exact Conan cache revisions, and recipes from one archive. ashiba
  opens the archive only when the bundle and cache leave a recipe missing.

## 0.13.0

- Extracted Python sdists now resolve `[tool.ashiba]` `baseline` paths that
  start with `..` only within the sdist. If the baseline is missing, ashiba
  reports the setting and the path it checked. To migrate, include the baseline
  in the sdist with the leading `..` components removed. For example, bundle
  `../cpp/baseline.json` at `cpp/baseline.json`.

## 0.12.0

- Extracted Python sdists now resolve `[tool.ashiba]` Conan input paths that
  start with `..` only within the sdist. If an input is missing, ashiba stops
  and reports the setting and the path it checked. To migrate from external
  inputs, include them in the sdist at the paths with the leading `..`
  components removed. For example, bundle `../cpp/conan.lock` at
  `cpp/conan.lock`.

## 0.11.0

- Wheel and editable builds that use Conan preparation now stop before CMake
  configuration if the effective CMake executable, generator, or
  `CMAKE_MAKE_PROGRAM` differs from the Conan tools and the Ninja generator
  selected by ashiba. To migrate, remove the conflicting setting, argument, or
  environment override identified by the error and let ashiba use Conan's
  CMake and Ninja.

## 0.10.1

Changes to the package storage default for a selected Conan home.

- When you select a Conan home and omit `package-storage`, use the home's
  effective storage without rewriting `global.conf`. To keep using `<home>/p`
  when the home configures another location, set `package-storage` explicitly
  to `<home>/p`.
- Stop before fetching dependencies if a higher-priority Conan setting still
  overrides the requested package storage after `global.conf` is updated.

## 0.9.0

Changes to wheel and editable build preparation. No configuration migration is
required.

- Use Ninja for the Conan consumer's CMake toolchain and presets during wheel
  and editable builds, matching the generator passed to CMake even when a
  profile, recipe, or conf selects another generator. Windows MSVC consumers no
  longer need a Ninja generator conf in their profiles. Dependency packages and
  `ashiba prepare` keep their selected generators. If profile conf ordering
  prevents the consumer override, stop before CMake configuration and explain
  how to correct the profile.

- Document that a CMake toolchain supplied by the caller, which bypasses Conan
  preparation, must be compatible with the Ninja generator.

- Explain that a wrapper exporting hooks one by one must include
  `prepare_metadata_for_build_wheel` and `prepare_metadata_for_build_editable`.
  Without them, frontends obtain metadata through `build_wheel` or
  `build_editable`, so resolving a lockfile prepares Conan dependencies and
  builds the native code. Wrappers written for ashiba 0.4.x and earlier should
  add the two hooks.

## 0.8.0

Changes to how development and release installation select binaries. No
configuration migration is required.

- Use available binaries that Conan considers compatible in development and
  release modes when the requested package ID has no binary. Previously,
  `conan install` skipped compatible binaries in these modes and built the
  dependency from source. Offline mode already used compatible binaries.
- In development mode with `remote-binaries = true`, build CMake and Ninja from
  source when neither the cache nor the declared remotes have their binaries.
  Previously, preparation stopped. Development mode without remote binaries and
  release mode still stop before installation when these binaries are missing.

## 0.7.1

Bug fixes for Windows. There are no breaking changes or migrations.

- On Windows, activate Conan's build and runtime environments when the supplied base environment has no `COMSPEC`, including an empty environment.
- Preserve Unicode in recorded Conan output on Windows and when the caller selects another standard I/O encoding.

## 0.7.0

Support for macOS arm64, a change to the scikit-build-core versions that build
environments install, and bug fixes. There are no breaking changes or
migrations.

- Support macOS arm64. `platforms` tables accept `macos-aarch64`, which a
  `darwin` host reporting `arm64` selects. Platform selection reads the CPU
  spellings `x86_64` and `AMD64` as `x86_64`, and `arm64` and `aarch64` as
  `aarch64`, so existing `linux-x86_64` and `windows-x86_64` rows are selected
  as before. macOS on x86_64, and Linux and Windows on ARM, still stop loading
  settings that declare platform tables.
- Declare scikit-build-core as a dependency of ashiba, limited to the 1.1 minor
  versions that ashiba is tested with. The build and metadata hooks use
  scikit-build-core internals that can change between minor versions, so a
  build environment that installs a pinned ashiba no longer selects a later,
  untested scikit-build-core. Projects no longer need their own scikit-build-core
  build requirement, except for a lower bound when `[tool.scikit-build]` sets
  `minimum-version = "build-system.requires"`.
- ashiba 0.6.1 and earlier do not declare this dependency. Projects that pin one
  of them should upgrade ashiba or add the upper bound `<1.2` to their own
  scikit-build-core requirement.
- When scikit-build-core is missing from a build environment, the hooks ask to
  install ashiba with its dependencies instead of naming a version range for
  `[build-system] requires`.
- When the file system cannot report whether a declared path exists, for
  example because one of its names is too long, stop with an error that names
  the path setting and asks to set it to a valid path, on every supported
  Python version. On Python 3.14 such a path was previously reported as missing
  without naming the setting to correct, and `output` was accepted. Paths that
  do not exist and paths below a regular file are still treated as missing.
- When a declared path goes through a symlink loop on Python 3.12, stop with
  an error that names the path setting and asks to set it to a valid path,
  as on later Python versions. The loop previously raised an unhandled
  `RuntimeError` on Python 3.12.

## 0.6.1

Bug fix. There are no breaking changes or migrations.

- When the pinned binary tool reports that the catalog SHA-256 differs from
  `binaries.catalog-sha256`, name the mismatch in the error with the declared
  and actual digests, and ask to set `binaries.catalog-tag` and
  `binaries.catalog-sha256` to values of the same binary generation. The error
  previously listed six inputs to check. The two digests are the only part of
  the tool's output that ashiba shows; other restoration failures keep the
  existing error and the tool's output stays private.

## 0.6.0

New features, bug fixes, and changes to how a Conan home is configured. No
configuration migration is required.

- Add `ashiba --version`, which prints `ashiba <version>` for the installed
  package on standard output and exits with `0` without a configuration file or
  the Conan CLI.
- Make `build-profile` optional in both configuration files. When no argument,
  environment variable, or file setting supplies it, hooks and `ashiba prepare`
  use the final selected host profile for the build context too. Explicit build
  profiles retain their existing priority when the host profile changes.
- On Windows, let Conan and its child processes start the Python running ashiba
  as `python`, even when the caller's `PATH` has no `python`. Source builds of
  dependencies that use ConanCenter's Meson package no longer stop with
  `'python' is not recognized`. The Conan CLI selection, the caller's environment,
  and the environments returned for builds and runtime are unchanged.
- Leave a Conan home's `global.conf` unchanged when Conan's effective package
  storage already resolves to the selected directory. When storage differs,
  persist the selected directory for the binary importer and later stages.
- When `conan --version` fails, for example because `core.cache:storage_path`
  names an unusable directory, identify the selected home's `global.conf` and
  explain how to correct or remove the setting or select another home. The CLI
  installation command follows for a valid configuration. As in 0.5.0,
  preparation stops without changing `global.conf`; 0.5.0 suggested only
  installing the CLI.
- Update `recipes-only` only for declared, enabled remotes whose current policy
  differs. Repeated preparation skips matching settings and their update
  announcement; undeclared and disabled remotes retain their settings. This
  supports sequential reuse of a shared home; concurrent cache use is outside
  the supported scope.

## 0.5.0

New features. There are no breaking changes or migrations.

- Add `platforms.linux-x86_64` and `platforms.windows-x86_64` in the base and
  purpose tables of either configuration file. Hooks and `ashiba prepare`
  select the running platform's settings with purpose platform, purpose,
  base platform, then base precedence; environment variables and command
  arguments retain higher priority. Settings tables replace whole values.
  Declared platform scopes require an explicit row for the running platform;
  empty rows inherit, and missing rows identify the table to add. Unknown
  platform names and unsupported hosts stop loading when platform tables
  apply. Relative paths and sdist recipe inclusion use the selected values.
- Add `ashiba.build.conan_environment` to obtain the build or runtime environment
  from an existing Conan generators directory, including directories generated
  by a separate graph. Activation leaves the caller's environment unchanged.
- Include generated runtime activation script paths as `run_sh` and `run_cmd`
  in the `ashiba prepare` JSON `activation` object, alongside `sh` and `cmd`.
- Record standard output and standard error from failed Conan installation,
  dependency graph inspection, and recipe export in the preparation output's
  `logs/` directory, and include the log path and next action in the error.
  Authenticated retrieval and binary restoration output remains private.
- Preserve `conan install --format=json` output in `output/install-graph.json`.
  Return its path as `install_graph` and sorted, unique full references of
  packages built from source as `built_packages` in preparation results and
  `ashiba prepare` JSON. Preparation that skips installation returns no graph
  path and an empty list.
- Export `prepare_metadata_for_build_wheel` and
  `prepare_metadata_for_build_editable` from `ashiba.build` and `Backend`, so
  frontends can obtain metadata without Conan preparation or a CMake configure
  and build. The hooks preserve scikit-build-core's platlib/purelib choice and
  wheel tags. Declare metadata and tag settings in `[tool.scikit-build]` or
  apply the same wrapper transformation to metadata and build hooks; preparation
  callbacks are not called for metadata. An `if.failed` override stops metadata
  preparation with an explanation instead of starting a native build.

## 0.4.1

Bug fix. No migration is required.

- Export locked recipe references that have a user but no channel
  (`name/version@user#revision`). ashiba passes `--user` without `--channel` to
  `conan export`, so these recipes can be prepared from the recipe archive and
  from recipes bundled in an sdist.

## 0.4.0

New feature with a breaking change. Migration is required for consumers that
resolve recipes from remotes other than ConanCenter.

- Stop release-mode `fetch` when CMake or Ninja binaries are missing after
  restoration, preserving `restore.json` when preparation fails.
- Add `remotes` to select the Conan remote names used for recipe resolution in
  online dependency graphs, binary restoration, and `conan install`. The default
  is now `["conancenter"]`; absent or disabled declared remotes stop preparation
  before dependency resolution. Conan's pattern matching and OS normalization
  must select exactly the declared names, with a match for every declaration;
  otherwise preparation stops before any recipe retrieval, graph, restoration,
  or installation and identifies the names and registration changes needed.
  Pattern characters are allowed when this check succeeds. Names beginning with
  `-` are passed as values. Offline mode continues to use only the cache.
- Include recipe export sources in sdists when `include-sdist = true`, so
  exporting bundled recipes preserves the revisions in the consumer's lock.
- Reject conflicting files in recipe exports and export sources before
  creating an sdist, with the recipe name and relative path in the error.
- When upgrading to 0.4.0, consumers resolving recipes from another remote must
  declare its name in `remotes` in `[tool.ashiba]`, at the top level of
  `ashiba.toml`, or in the applicable purpose table. For example,
  `remotes = ["conancenter", "team"]` permits both named remotes. The
  `remote-binaries` policy is unchanged.

## 0.3.0

New feature with a breaking change. Migration is required for consumers that
declare `binaries`.

- Require `catalog-sha256` in binary restoration declarations and pass it to
  the pinned importer to verify the catalog before restoring binaries.
- When upgrading to 0.3.0, add the catalog's 64-digit hexadecimal SHA-256 digest
  as `catalog-sha256` in `[tool.ashiba.binaries]`, `[binaries]`, or the external
  JSON/TOML declaration file. Missing or malformed digests stop preparation;
  catalog verification failures stop restoration before `conan install` and
  CMake configuration.

## 0.2.0

New feature. There are no breaking changes or migrations.

- Add `ashiba.build.extract_recipe_archive` to download, verify, and extract
  recipe archives into a caller-owned directory for inspection, editing, and
  export outside the consumer's locked dependency graph.

## 0.1.1

Bug fix. There are no breaking changes or migrations.

- The requirement hooks (`get_requires_for_build_wheel`,
  `get_requires_for_build_editable`, and `get_requires_for_build_sdist`) no
  longer return the PyPI `cmake` and `ninja` packages when the caller sets
  `SKBUILD_WHEEL_CMAKE` or `SKBUILD_SDIST_CMAKE` to `true`. The hooks restore
  the caller's environment variables afterwards.

## 0.1.0

First release. There are no breaking changes or migrations from an earlier
version.

- Prepare locked Conan dependencies before CMake, with CLI version checks,
  verified recipe archives, cached recipe reuse, and binary restoration.
- Select development, offline, or release mode and split recipe export and
  binary retrieval from installation.
- Use PEP 517 and PEP 660 hooks with scikit-build-core, extend them through a
  consumer wrapper, or pass preparation results to another backend.
- Bundle locked recipe exports in a consumer's sdist when requested.
- Prepare standalone C++ projects with `ashiba prepare` and reuse generated
  build environments on Linux x86_64 and Windows x86_64 with Python 3.12+.
- Build reproducible SDK archives and generate stubs with scoped Windows DLL
  directory registrations.
- Distribute ashiba under the MIT license as a wheel.
