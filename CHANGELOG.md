# Changelog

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
