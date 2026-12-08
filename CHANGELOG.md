# Changelog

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
- Distribute ashiba under the MIT license as a wheel and source distribution.
