"""Shared process helpers for test setup, without product-module imports."""

import subprocess

import pytest


@pytest.fixture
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
