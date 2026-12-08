"""Run consumer-provided stub generators with the build's DLL directories."""

import os
import runpy
import sys
from collections.abc import Callable, Sequence
from contextlib import ExitStack
from pathlib import Path

from ashiba.errors import AshibaError

__all__ = ["generate_stubs"]


def generate_stubs(
    arguments: Sequence[str],
    *,
    generator: str = "nanobind.stubgen",
    dll_directories: Sequence[Path] = (),
    before_generate: Callable[[], None] | None = None,
) -> None:
    """Run a build-environment module as __main__ with its CLI arguments.

    Call this function serially: it temporarily changes process-wide sys.argv.
    Windows DLL directories enclose both ``before_generate`` and the generator;
    other platforms ignore ``dll_directories``. The consumer callback can load
    and verify native libraries in the same process before generation. Other
    product-specific state (imports, environment, sys.path) belongs to the caller.
    DLL registrations and the original sys.argv are restored on every exit.
    Generator exits with status 0 or None count as success.
    """
    original_argv = sys.argv
    try:
        sys.argv = [generator, *arguments]
        with ExitStack() as directories:
            if sys.platform == "win32":
                for directory in dll_directories:
                    directories.enter_context(os.add_dll_directory(str(directory)))
            if before_generate is not None:
                before_generate()
            try:
                runpy.run_module(generator, run_name="__main__")
            except SystemExit as error:
                if error.code not in (None, 0):
                    raise AshibaError(
                        "generate stubs",
                        f"{generator} exited with status {error.code!r}",
                        "check the generator arguments and native dependencies, "
                        "then retry",
                    ) from error
    except AshibaError:
        raise
    except Exception as error:
        raise AshibaError(
            "generate stubs",
            f"{generator} failed: {error}",
            "check the generator in the build environment, its inputs and native "
            "dependencies, then retry",
        ) from error
    finally:
        sys.argv = original_argv
