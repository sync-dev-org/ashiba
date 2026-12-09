"""Prepare native dependencies before running a C++ build."""

import argparse
import json
import sys
from collections.abc import Sequence
from contextlib import redirect_stdout
from importlib.metadata import version

from ashiba.errors import AshibaError
from ashiba.preparation import PreparationResult, prepare
from ashiba.settings import load_settings

__all__ = ["main"]


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        # argparse's default message can repeat arbitrary argument values.
        self.exit(
            2,
            "parse arguments: invalid or conflicting arguments. "
            "Next: run ashiba prepare --help and choose valid arguments.\n",
        )


class _ModeAction(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        previous = getattr(namespace, self.dest, None)
        if previous is not None and previous != values:
            parser.error("conflicting modes")
        setattr(namespace, self.dest, values)


class _VersionAction(argparse.Action):
    # argparse's "version" action needs the text before parsing and wraps it.
    def __call__(self, parser, namespace, values, option_string=None):
        print(f"{parser.prog} {version('ashiba')}")
        parser.exit()


def _parser() -> argparse.ArgumentParser:
    parser = _ArgumentParser(prog="ashiba", description=__doc__)
    parser.add_argument(
        "--version",
        action=_VersionAction,
        nargs=0,
        dest=argparse.SUPPRESS,
        default=argparse.SUPPRESS,
        help="show the installed ashiba version and exit",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser(
        "prepare",
        help="prepare Conan dependencies and report build and run script paths",
        description=(
            "Read ashiba.toml or pyproject.toml [tool.ashiba] "
            "and prepare dependencies. "
            "Arguments override ASHIBA_* variables, which override the input file. "
            "Relative input and output paths are based on the configuration directory."
        ),
        epilog=(
            "Success prints JSON with toolchain, output, Conan home, package storage, "
            "restore report, install graph, source-built packages and activation "
            "script paths. On Linux, source the "
            "activation.sh path; on Windows cmd, call the activation.cmd path. "
            "Use activation.run_sh or activation.run_cmd for runtime dependencies. "
            "Activate the script in the shell used for the build or execution. "
            "Exit codes: 0 success, 1 preparation or settings failure, "
            "2 invalid arguments."
        ),
    )
    command.add_argument(
        "project",
        nargs="?",
        default=".",
        help="project directory or explicit input file (default: current directory)",
    )
    command.add_argument(
        "--purpose",
        choices=("cpp", "wheel", "test"),
        default="cpp",
        help="select purpose-specific settings (default: cpp)",
    )
    modes = command.add_mutually_exclusive_group()
    modes.add_argument(
        "--mode", choices=("development", "offline", "release"), action=_ModeAction
    )
    modes.add_argument("--offline", dest="mode", action="store_const", const="offline")
    modes.add_argument("--release", dest="mode", action="store_const", const="release")
    command.add_argument(
        "--stage",
        choices=("recipes", "fetch", "install", "all"),
        help=(
            "recipes: export only; fetch: export and restore binaries; "
            "install: use prepared cache without authenticated retrieval; "
            "all: complete preparation"
        ),
    )
    for name, description in (
        ("host-profile", "Conan host profile"),
        (
            "build-profile",
            "Conan build profile (uses the selected host profile when unset)",
        ),
        ("output", "preparation output directory"),
        ("baseline", "accepted binary baseline file"),
        ("conan-home", "Conan home, also used by a later install stage"),
        ("package-storage", "package storage, also used by a later install stage"),
    ):
        command.add_argument("--" + name, help=description)
    command.add_argument(
        "--remote-binaries",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="allow remote binaries in development mode (or explicitly disable them)",
    )
    return parser


def _result_document(result: PreparationResult) -> dict:
    activation = {}
    if result.toolchain is not None:
        for shell, filename in (
            ("sh", "conanbuild.sh"),
            ("cmd", "conanbuild.bat"),
            ("run_sh", "conanrun.sh"),
            ("run_cmd", "conanrun.bat"),
        ):
            script = result.toolchain.parent / filename
            if script.is_file():
                activation[shell] = str(script)
    return {
        "output": str(result.output),
        "toolchain": str(result.toolchain) if result.toolchain is not None else None,
        "conan_home": str(result.conan_home),
        "package_storage": str(result.package_storage),
        "restore_report": str(result.restore_report)
        if result.restore_report is not None
        else None,
        "install_graph": str(result.install_graph)
        if result.install_graph is not None
        else None,
        "built_packages": list(result.built_packages),
        "activation": activation,
    }


def main(argv: Sequence[str] | None = None) -> int:
    """Run a preparation command and return its process exit code."""
    arguments = vars(_parser().parse_args(argv))
    arguments.pop("command")
    project = arguments.pop("project")
    purpose = arguments.pop("purpose")
    overrides = {
        key.replace("_", "-"): value
        for key, value in arguments.items()
        if value is not None
    }
    try:
        settings = load_settings(project, purpose=purpose, overrides=overrides)
        # Keep library notices separate from the machine-readable result.
        with redirect_stdout(sys.stderr):
            result = prepare(settings)
        print(json.dumps(_result_document(result), indent=2, sort_keys=True))
    except AshibaError as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
