"""Shared process helpers for test setup, without product-module imports."""

import configparser
import os
import shutil
import subprocess
import sys

import pytest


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
    run_conan(
        ["conan", "profile", "detect"],
        env={**os.environ, "CONAN_HOME": str(home)},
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
def host_executables(monkeypatch):
    """Keep real executable lookup on the host while a test simulates a platform."""
    platform, real_which = sys.platform, shutil.which

    def which(*args, **kwargs):
        with monkeypatch.context() as host:
            host.setattr(sys, "platform", platform)
            return real_which(*args, **kwargs)

    monkeypatch.setattr(shutil, "which", which)
