"""Shared process helpers for test setup, without product-module imports."""

import argparse
import configparser
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from xdist import is_xdist_worker


def _shares(value):
    """Parse "1,2/5" into the zero-based shares and the number of shares."""
    try:
        shares, count = value.split("/")
        shares, count = {int(share) for share in shares.split(",")}, int(count)
    except ValueError:
        shares, count = {0}, 0
    if not all(1 <= share <= count for share in shares):
        raise argparse.ArgumentTypeError(
            "must be <share>[,<share>...]/<count>, for example 1/2 or 1,2/5"
        )
    return [share - 1 for share in sorted(shares)], count


def pytest_addoption(parser):
    parser.addoption(
        "--part",
        type=_shares,
        metavar="SHARES/COUNT",
        help="run these shares of the suite, when other hosts run the others: 1,2/5",
    )


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(session, config, items):
    """Start long builds early and leave short tests to fill the last gaps."""
    part = config.getoption("--part")
    if not part and not is_xdist_worker(session):
        return

    def priority(item):
        fixtures = item.fixturenames
        return (
            "sdist" in item.name or "binary_job" in fixtures,
            "project" in fixtures or "native_project_template" in fixtures,
            "conan" in fixtures or "environment" in fixtures,
        )

    items.sort(key=priority, reverse=True)
    if part:
        # Dealing out the sorted tests in turn gives each share similar work.
        shares, count = part
        selected, deselected = [], []
        for position, item in enumerate(items):
            (selected if position % count in shares else deselected).append(item)
        config.hook.pytest_deselected(items=deselected)
        items[:] = selected


@pytest.fixture(scope="session")
def run_conan():
    """Run a Conan command used to prepare or inspect a test's isolated cache."""

    def run(command, **kwargs):
        try:
            return subprocess.run(command, **kwargs)
        except subprocess.CalledProcessError as error:
            pytest.fail(
                f"{error}\nstdout:\n{error.stdout}\nstderr:\n{error.stderr}",
                pytrace=False,
            )

    return run


@pytest.fixture(scope="session")
def detected_profile(tmp_path_factory, run_conan):
    """Detect the host once without opening the caller's Conan home."""
    home = tmp_path_factory.mktemp("profile-detection")
    environment = {**os.environ, "CONAN_HOME": str(home)}
    if os.name == "nt" and shutil.which("cl"):
        # Conan prefers the newest installed Visual Studio, which can differ from
        # the one whose vcvars64.bat is active for the native tests.
        environment.update(CC="cl", CXX="cl")
    run_conan(
        ["conan", "profile", "detect"],
        env=environment,
        capture_output=True,
        text=True,
        check=True,
    )
    profile = configparser.ConfigParser(interpolation=None)
    profile.optionxform = str
    profile.read(home / "profiles" / "default", encoding="utf-8")
    return dict(profile["settings"])


@pytest.fixture(scope="session")
def write_profile(detected_profile):
    """Write a host profile, overriding only the settings needed by the fixture."""

    def write(path, *, settings=None, extra=""):
        values = {**detected_profile, **(settings or {})}
        path.write_text(
            "[settings]\n"
            + "".join(f"{key}={value}\n" for key, value in values.items())
            + extra,
            encoding="utf-8",
        )
        return path

    return write


@pytest.fixture(scope="session")
def python_command():
    """Create a Python command discoverable and executable on the running host."""

    def write(directory, name, body):
        directory.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            (directory / f"{name}.py").write_text(body, encoding="utf-8")
            command = directory / f"{name}.cmd"
            command.write_text(
                f'@"{sys.executable}" "%~dp0{name}.py" %*\n', encoding="utf-8"
            )
        else:
            command = directory / name
            command.write_text(f"#!{sys.executable}\n" + body, encoding="utf-8")
            command.chmod(0o755)
        return command

    return write


@pytest.fixture
def selected_conan_with_path_decoy(tmp_path, python_command):
    """Use the pinned Conan alongside a PATH entry that passes its version check."""
    installed = shutil.which("conan")
    assert installed is not None
    selected = Path(installed)
    directories = []
    if os.name != "nt":
        # A colon is valid in a POSIX directory name but separates PATH entries.
        selected = tmp_path / "tools:local" / "conan"
        selected.parent.mkdir()
        selected.symlink_to(installed)
        directories.append(str(selected.parent))
    decoy_ran = tmp_path / "decoy-ran"
    decoy = python_command(
        tmp_path / "decoy",
        "conan",
        "from pathlib import Path\n"
        f"Path({str(decoy_ran)!r}).touch()\n"
        "print('Conan version 2.34.0')\n",
    )
    directories.extend((str(decoy.parent), os.environ["PATH"]))
    return selected, os.pathsep.join(directories), decoy_ran


@pytest.fixture
def host_executables(monkeypatch):
    """Keep real executable lookup on the host while a test simulates a platform."""
    platform, real_which = sys.platform, shutil.which

    def which(*args, **kwargs):
        with monkeypatch.context() as host:
            host.setattr(sys, "platform", platform)
            return real_which(*args, **kwargs)

    monkeypatch.setattr(shutil, "which", which)
