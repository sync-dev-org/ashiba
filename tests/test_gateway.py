"""Conan operations use isolated caches and erase download credentials."""

import fnmatch
import json
import ntpath
import os
import posixpath
import re
import shutil
import stat
import subprocess
import sys
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from ashiba import gateway
from ashiba.errors import AshibaError

VERSION = "2.34.0"


@pytest.fixture
def environment(tmp_path):
    return {**os.environ, "CONAN_HOME": str(tmp_path / "home")}


def test_failed_conan_setup_reports_command_exit_code_and_both_streams(
    tmp_path, environment
):
    """A real Conan setup failure leaves both captured streams in pytest's report."""
    recipe = tmp_path / "broken recipe"
    recipe.mkdir()
    (recipe / "conanfile.py").write_text(
        "from conan import ConanFile\nimport sys\n"
        "class Broken(ConanFile):\n"
        "    name = 'broken'\n    version = '1.0'\n"
        "    def export(self):\n"
        "        print('SETUP_STDOUT_DIAGNOSTIC', file=sys.stdout)\n"
        "        print('SETUP_STDERR_DIAGNOSTIC', file=sys.stderr)\n"
        "        raise Exception('deliberate setup failure')\n"
    )
    session = tmp_path / "pytest session"
    session.mkdir()
    (session / "conftest.py").write_text(
        Path(__file__).with_name("conftest.py").read_text()
    )
    (session / "pytest.ini").write_text("[pytest]\naddopts = -p no:tach\n")
    (session / "test_setup.py").write_text(
        "import pytest\n"
        "@pytest.fixture\n"
        "def prepared(run_conan):\n"
        "    return run_conan(['conan', 'export', 'conanfile.py'],\n"
        f"                     cwd={str(recipe)!r},\n"
        "                     capture_output=True, text=True, check=True)\n"
        "def test_prepared(prepared):\n"
        "    pass\n"
    )
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-c",
            "pytest.ini",
            "--tb=short",
            "--color=no",
            "--basetemp",
            str(session / "temporary files"),
            "test_setup.py",
        ],
        cwd=session,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    report = result.stdout + result.stderr
    (tmp_path / "conan-setup-report.txt").write_text(report)
    assert result.returncode == 1, report
    assert "conan" in report and "export" in report and "conanfile.py" in report, report
    assert "exit status 1" in report, report
    assert "SETUP_STDOUT_DIAGNOSTIC" in report, report
    assert "SETUP_STDERR_DIAGNOSTIC" in report, report


@pytest.mark.req("SP-ASHIBA-007")
def test_checked_conan_accepts_the_consumers_exact_cli_version(tmp_path, environment):
    """The pinned CLI is returned together with its isolated process environment."""
    before = dict(environment)
    conan = gateway.checked_conan(VERSION, tmp_path / "out", environ=environment)
    assert Path(conan.executable).is_file()
    assert conan.environment["CONAN_HOME"] == environment["CONAN_HOME"]
    assert environment == before


@pytest.mark.req("SP-ASHIBA-057")
@pytest.mark.skipif(os.name == "nt", reason="POSIX resolves symlinks before '..'")
def test_conan_selected_from_a_relative_search_path_remains_usable_after_chdir(
    tmp_path, environment, monkeypatch
):
    """A later Conan operation uses the CLI found in the caller's relative PATH."""
    installed = shutil.which("conan", path=environment["PATH"])
    assert installed is not None
    tools = tmp_path / "tools"
    nested = tools / "nested"
    nested.mkdir(parents=True)
    (tools / "conan").symlink_to(installed)
    (tmp_path / "linked").symlink_to(nested, target_is_directory=True)
    environment["PATH"] = os.pathsep.join(("linked/..", environment["PATH"]))
    monkeypatch.chdir(tmp_path)

    conan = gateway.checked_conan(VERSION, tmp_path / "out", environ=environment)
    monkeypatch.chdir(nested)

    actual = conan.effective_home()
    assert actual is not None and actual.samefile(environment["CONAN_HOME"])


@pytest.fixture
def running_python(tmp_path, environment, monkeypatch, python_command):
    """Run ashiba from a directory outside a caller PATH that has no python."""
    caller, running = tmp_path / "caller tools", tmp_path / "running python"
    conan = shutil.which("conan", path=environment["PATH"])
    executable = sys.executable
    python_command(
        caller,
        "conan",
        "import subprocess, sys\n"
        f"sys.exit(subprocess.run([{conan!r}, *sys.argv[1:]]).returncode)\n",
    )
    python = python_command(
        running,
        "python",
        "import subprocess, sys\n"
        f"sys.exit(subprocess.run([{executable!r}, *sys.argv[1:]]).returncode)\n",
    )
    python_command(running, "conan", "raise SystemExit(1)\n")
    environment["PATH"] = os.pathsep.join([str(caller), str(tmp_path / "other tools")])
    assert shutil.which("python", path=environment["PATH"]) is None
    monkeypatch.setattr(sys, "executable", str(python))
    return running


@pytest.mark.req("SP-ASHIBA-046")
@pytest.mark.req("SP-ASHIBA-011")
def test_windows_conan_children_start_the_python_running_ashiba(
    tmp_path, environment, monkeypatch, running_python
):
    """Conan's children find ashiba's Python first; the caller's PATH order remains."""
    monkeypatch.setattr(gateway, "_WINDOWS", True)
    recipe = tmp_path / "recipe"
    recipe.mkdir()
    (recipe / "conanfile.py").write_text(
        "from conan import ConanFile\nimport subprocess\n"
        "class Wrapper(ConanFile):\n"
        "    def export(self):\n"
        "        subprocess.run(['python', '-c', 'pass'], check=True)\n"
    )
    before, process = dict(environment), dict(os.environ)
    conan = gateway.checked_conan(VERSION, tmp_path / "out", environ=environment)
    assert conan.export_recipe(recipe, "wrapper/1.0#" + "0" * 32).startswith(
        "wrapper/1.0#"
    )
    assert conan.environment["PATH"].split(os.pathsep) == [
        str(running_python),
        *before["PATH"].split(os.pathsep),
    ]
    assert environment == before
    assert dict(os.environ) == process


@pytest.mark.req("SP-ASHIBA-046")
def test_windows_conan_path_has_no_empty_entry_without_a_caller_path(
    tmp_path, environment, monkeypatch, running_python
):
    """An absent PATH adds only ashiba's Python, not the current directory."""
    monkeypatch.setattr(gateway, "_WINDOWS", True)
    monkeypatch.setattr(os, "defpath", environment.pop("PATH"))
    conan = gateway.checked_conan(VERSION, tmp_path / "out", environ=environment)
    assert conan.environment["PATH"] == str(running_python)
    assert "PATH" not in environment


@pytest.mark.req("SP-ASHIBA-007")
@pytest.mark.req("SP-ASHIBA-046")
@pytest.mark.parametrize("windows", [False, True], ids=["linux", "windows"])
def test_conan_cli_is_selected_from_the_callers_path(
    tmp_path, environment, monkeypatch, running_python, windows
):
    """A Conan beside ashiba's Python does not replace the caller's CLI."""
    monkeypatch.setattr(gateway, "_WINDOWS", windows)
    expected = shutil.which("conan", path=environment["PATH"])
    conan = gateway.checked_conan(VERSION, tmp_path / "out", environ=environment)
    assert conan.executable == expected
    assert Path(conan.executable).parent != running_python


@pytest.mark.req("SP-ASHIBA-011")
@pytest.mark.req("SP-ASHIBA-046")
def test_linux_conan_path_remains_the_callers_path(
    tmp_path, environment, monkeypatch, running_python
):
    """Linux keeps the caller's tool order without adding ashiba's Python."""
    monkeypatch.setattr(gateway, "_WINDOWS", False)
    conan = gateway.checked_conan(VERSION, tmp_path / "out", environ=environment)
    assert conan.environment["PATH"] == environment["PATH"]


@pytest.mark.req("SP-ASHIBA-036")
@pytest.mark.parametrize("checksum", ["ab" * 32, "AB" * 32])
def test_binary_importer_receives_the_normalized_catalog_checksum(
    tmp_path, environment, monkeypatch, checksum
):
    """The fetched importer receives the declared digest as --catalog-sha256."""
    output = tmp_path / "out"
    conan = gateway.checked_conan(VERSION, output, environ=environment)
    output.mkdir(exist_ok=True)
    real_run = subprocess.run

    def run(command, **kwargs):
        if command[:3] == ["gh", "auth", "token"]:
            return subprocess.CompletedProcess(command, 0, "fixture-token", "")
        if command[:2] == ["gh", "api"]:
            return subprocess.CompletedProcess(
                command,
                0,
                "import json, sys\n"
                "digest = sys.argv[sys.argv.index('--catalog-sha256') + 1]\n"
                "print(json.dumps({'schema': 1, 'restored': [], 'misses': [], "
                "'catalog_sha256': digest}))\n",
                "",
            )
        return real_run(command, **kwargs)

    monkeypatch.setattr(gateway.subprocess, "run", run)
    report = conan.restore_binaries(
        (),
        output,
        repository="example/dependencies",
        catalog_tag="binary-v1",
        catalog_sha256=checksum,
        tool_commit="a" * 40,
        baseline=tmp_path / "baseline.json",
        environ=environment,
    )
    assert report["catalog_sha256"] == "ab" * 32


@pytest.mark.req("SP-ASHIBA-036")
@pytest.mark.req("SP-ASHIBA-012")
@pytest.mark.parametrize("checksum", ["", "a" * 63, "a" * 65, "g" * 64])
def test_invalid_catalog_checksums_stop_before_fetching_the_importer(
    tmp_path, environment, monkeypatch, checksum
):
    """Direct binary restoration rejects a malformed digest before authentication."""
    conan = gateway.checked_conan(VERSION, tmp_path / "out", environ=environment)
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        pytest.fail("invalid catalog digests must stop before starting a process")

    monkeypatch.setattr(gateway.subprocess, "run", run)
    with pytest.raises(AshibaError) as caught:
        conan.restore_binaries(
            (),
            tmp_path / "out",
            repository="example/dependencies",
            catalog_tag="binary-v1",
            catalog_sha256=checksum,
            tool_commit="a" * 40,
            baseline=tmp_path / "baseline.json",
            environ=environment,
        )
    assert caught.value.operation == "fetch binary tool"
    assert "catalog" in caught.value.reason
    assert "catalog-sha256" in caught.value.next_action
    assert not calls


DECLARED_CATALOG = "ab" * 32
ACTUAL_CATALOG = "cd" * 32
RESTORE_ACTION = (
    "check binaries.repository, catalog-tag, catalog-sha256, tool-commit, "
    "baseline and gh authentication; retry ashiba prepare"
)


def mismatch_line(expected=DECLARED_CATALOG, actual=ACTUAL_CATALOG):
    """The line the pinned importer writes when the catalog digest differs."""
    return (
        "Binary cache restore failed: catalog SHA-256 mismatch: "
        f"expected {expected}, actual {actual}"
    )


def failed_restoration(tmp_path, environment, monkeypatch, stderr, token):
    """Run a fetched importer that writes the given stderr and exits with 1."""
    output = tmp_path / "out"
    conan = gateway.checked_conan(VERSION, output, environ=environment)
    output.mkdir(exist_ok=True)
    real_run = subprocess.run
    script = (
        f"import sys\nprint({token!r})\nsys.stderr.write({stderr!r})\nsys.exit(1)\n"
    )

    def run(command, **kwargs):
        if command[:3] == ["gh", "auth", "token"]:
            return subprocess.CompletedProcess(command, 0, token + "\n", "")
        if command[:2] == ["gh", "api"]:
            return subprocess.CompletedProcess(command, 0, script, "")
        return real_run(command, **kwargs)

    monkeypatch.setattr(gateway.subprocess, "run", run)
    with pytest.raises(AshibaError) as caught:
        conan.restore_binaries(
            (),
            output,
            repository="example/dependencies",
            catalog_tag="binary-v1",
            catalog_sha256=DECLARED_CATALOG,
            tool_commit="a" * 40,
            baseline=tmp_path / "baseline.json",
            environ=environment,
        )
    return caught.value


def assert_no_importer_text(error, tmp_path, capsys, private):
    """Neither the error, the console nor any file keeps the private text."""
    diagnostic = "".join(traceback.format_exception(error))
    captured = capsys.readouterr()
    for text in private:
        assert text not in diagnostic
        assert text not in captured.out + captured.err
        assert all(
            text.encode() not in path.read_bytes()
            for path in tmp_path.rglob("*")
            if path.is_file()
        )
    assert not (tmp_path / "out" / "logs").exists()


@pytest.mark.req("SP-ASHIBA-036")
@pytest.mark.req("SP-ASHIBA-012")
@pytest.mark.req("SP-ASHIBA-010")
@pytest.mark.req("SP-ASHIBA-040")
def test_catalog_checksum_mismatch_names_both_digests_and_the_settings_to_align(
    tmp_path, environment, monkeypatch, capsys
):
    """A catalog digest mismatch names the declared and actual digests and the
    settings to align, and shows nothing else the importer wrote."""
    token = "fixture-only-catalog-token"
    detail = "fixture-only-github-response-detail"
    stderr = f"{detail} {token}\n{mismatch_line()}\n{token}\n"
    error = failed_restoration(tmp_path, environment, monkeypatch, stderr, token)
    assert error.operation == "restore dependency binaries"
    assert "catalog SHA-256" in error.reason
    assert "binaries.catalog-sha256" in error.reason
    assert f"declared {DECLARED_CATALOG}" in error.reason
    assert f"actual {ACTUAL_CATALOG}" in error.reason
    assert "binaries.catalog-tag" in error.next_action
    assert "binaries.catalog-sha256" in error.next_action
    # Only ashiba's own sentence carries the two digests; the importer's
    # sentence is neither repeated nor logged.
    shown = str(error).replace(DECLARED_CATALOG, "").replace(ACTUAL_CATALOG, "")
    assert "Binary cache" not in shown
    assert "mismatch: expected" not in shown
    assert_no_importer_text(error, tmp_path, capsys, (token, detail))


@pytest.mark.req("SP-ASHIBA-010")
@pytest.mark.req("SP-ASHIBA-012")
@pytest.mark.parametrize(
    "stderr",
    [
        mismatch_line(expected="ab" * 31 + "a") + "\n",
        mismatch_line(actual="g" * 64) + "\n",
        mismatch_line() + " (retry later)\n",
        "GitHub GET failed: " + mismatch_line() + "\n",
        "Binary cache restore failed: catalog SHA-256 mismatch\n",
        "Binary cache restore failed: catalog size mismatch\n",
        "",
    ],
    ids=[
        "short-digest",
        "non-hex-digest",
        "trailing-text",
        "leading-text",
        "no-digests",
        "other-failure",
        "no-stderr",
    ],
)
def test_other_importer_failures_keep_the_generic_private_error(
    tmp_path, environment, monkeypatch, capsys, stderr
):
    """Failures that are not an exact catalog digest mismatch keep the generic
    error and show none of the importer's text."""
    token = "fixture-only-other-failure-token"
    error = failed_restoration(
        tmp_path, environment, monkeypatch, f"{token}\n{stderr}", token
    )
    assert (error.operation, error.reason, error.next_action) == (
        "restore dependency binaries",
        "external command failed",
        RESTORE_ACTION,
    )
    assert_no_importer_text(error, tmp_path, capsys, (token, ACTUAL_CATALOG))


@pytest.mark.req("SP-ASHIBA-007")
@pytest.mark.parametrize("missing", [False, True], ids=["wrong-version", "missing-cli"])
def test_unavailable_cli_shows_the_pinned_install_command_before_fetching(
    tmp_path, environment, monkeypatch, missing
):
    """A missing or mismatched Conan stops before any dependency operation."""
    calls = []
    real_run = subprocess.run

    def run(command, **kwargs):
        calls.append(command)
        return real_run(command, **kwargs)

    monkeypatch.setattr(gateway.subprocess, "run", run)
    if missing:
        environment["PATH"] = str(tmp_path / "empty-path")
    with pytest.raises(AshibaError) as caught:
        gateway.checked_conan("2.0.0", tmp_path / "out", environ=environment)
    assert "conan==2.0.0" in caught.value.next_action
    assert "uv tool install" in caught.value.next_action
    assert "global.conf" not in caught.value.next_action
    assert caught.value.operation == "check Conan version"
    assert all(command[1:] == ["--version"] for command in calls)
    assert bool(calls) != missing


@pytest.mark.req("SP-ASHIBA-057")
@pytest.mark.req("SP-ASHIBA-040")
def test_selected_conan_bypasses_path_lookup_and_runs_the_failure_probe(
    tmp_path, environment, monkeypatch, selected_conan_with_path_decoy
):
    """Version, failed install and its home probe use the exact selected path."""
    selected, search_path, decoy_ran = selected_conan_with_path_decoy
    environment["PATH"] = search_path
    calls = []
    real_run = subprocess.run

    def run(command, **kwargs):
        calls.append(command)
        return real_run(command, **kwargs)

    def reject_lookup(*args, **kwargs):
        pytest.fail("an explicitly selected Conan must bypass PATH lookup")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(shutil, "which", reject_lookup)
    conan = gateway.checked_conan(
        VERSION, tmp_path / "out", environ=environment, executable=selected
    )
    with pytest.raises(AshibaError) as caught:
        conan.install(
            (str(tmp_path / "missing-consumer"), "--no-remote"), tmp_path, offline=True
        )
    assert caught.value.operation == "install dependencies"
    assert [call[1] for call in calls] == ["--version", "install", "config"]
    assert calls[-1][1:] == ["config", "home"]
    assert all(call[0] == str(selected) for call in calls)
    assert not decoy_ran.exists()


@pytest.mark.req("SP-ASHIBA-007")
@pytest.mark.req("SP-ASHIBA-057")
@pytest.mark.parametrize("problem", ["relative", "missing", "unlaunchable", "version"])
def test_unusable_selected_conan_reports_the_supplied_path_without_fallback(
    tmp_path, environment, selected_conan_with_path_decoy, problem
):
    """An unusable explicit selection fails even with a matching Conan on PATH."""
    installed, search_path, decoy_ran = selected_conan_with_path_decoy
    environment["PATH"] = search_path
    selected = tmp_path / "selected-conan.exe"
    version = VERSION
    if problem == "relative":
        selected = Path(selected.name)
    elif problem == "unlaunchable":
        selected.write_text("This file is not a runnable program.\n", encoding="utf-8")
    elif problem == "version":
        selected, version = installed, "9.9.9"

    with pytest.raises(AshibaError) as caught:
        gateway.checked_conan(
            version, tmp_path / "out", environ=environment, executable=selected
        )
    assert caught.value.operation == "check Conan version"
    assert str(selected) in str(caught.value)
    assert "conan-executable" in caught.value.next_action
    assert "uv tool install" not in caught.value.next_action
    if problem == "version":
        assert f"pinned version {version}" in caught.value.reason
    assert not decoy_ran.exists()


@pytest.mark.req("SP-ASHIBA-012")
def test_unusable_storage_in_the_default_home_names_that_homes_configuration(
    tmp_path, environment
):
    """Without CONAN_HOME, a failed launch points to the user's default Conan home."""
    del environment["CONAN_HOME"]
    environment.update(HOME=str(tmp_path), USERPROFILE=str(tmp_path))
    blocked = tmp_path / "blocked storage"
    blocked.write_text("not a directory")
    conf = tmp_path / ".conan2" / "global.conf"
    conf.parent.mkdir()
    conf.write_text(f"core.cache:storage_path={blocked / 'packages'}\n")
    with pytest.raises(AshibaError) as caught:
        gateway.checked_conan(VERSION, tmp_path / "out", environ=environment)
    assert caught.value.operation == "check Conan version"
    assert str(conf) in caught.value.next_action


@pytest.mark.req("SP-ASHIBA-007")
@pytest.mark.req("SP-ASHIBA-058")
@pytest.mark.parametrize("explicit_home", [False, True])
def test_unwritable_home_is_handled_before_the_first_conan_process(
    tmp_path, environment, monkeypatch, explicit_home
):
    """The caller's unwritable HOME is bypassed with an explicit or output home."""
    home = tmp_path / "unwritable"
    home.mkdir()
    environment["HOME"] = str(home)
    if not explicit_home:
        del environment["CONAN_HOME"]
    real_access, real_run = os.access, subprocess.run
    observed = []

    def access(path, mode, *args, **kwargs):
        return False if Path(path) == home else real_access(path, mode, *args, **kwargs)

    def run(command, **kwargs):
        conan_home = Path(kwargs["env"]["CONAN_HOME"])
        observed.append((conan_home, conan_home.is_dir()))
        return real_run(command, **kwargs)

    monkeypatch.setattr(gateway.os, "access", access)
    monkeypatch.setattr(gateway.subprocess, "run", run)
    conan = gateway.checked_conan(VERSION, tmp_path / "out", environ=environment)
    expected = tmp_path / ("home" if explicit_home else "out/home")
    assert observed == [(expected, False)]
    assert expected.is_dir()
    assert conan.environment["CONAN_HOME"] == str(expected)
    assert not (home / ".conan2").exists()


@pytest.mark.req("SP-ASHIBA-008")
@pytest.mark.req("SP-ASHIBA-029")
@pytest.mark.parametrize("namespace", ["", "@sync-dev-org", "@sync-dev-org/stable"])
def test_recipe_cache_lookup_uses_the_exact_exported_revision(
    tmp_path, environment, monkeypatch, namespace
):
    """A real exported recipe is reused only at its complete locked reference."""
    recipe = tmp_path / "recipe"
    recipe.mkdir()
    (recipe / "conanfile.py").write_text(
        'from conan import ConanFile\nclass SDK(ConanFile):\n    name = "sdk"\n'
    )
    conan = gateway.checked_conan(VERSION, tmp_path / "out", environ=environment)
    wrong = f"sdk/1.2.3{namespace}#" + "0" * 32
    real_run = subprocess.run
    exports = []

    def run(command, **kwargs):
        if command[1] == "export":
            exports.append(command)
        return real_run(command, **kwargs)

    monkeypatch.setattr(gateway.subprocess, "run", run)
    reference = conan.export_recipe(recipe, wrong)
    assert reference.startswith(f"sdk/1.2.3{namespace}#")
    assert reference != wrong
    assert conan.recipe_cached(reference)
    assert not conan.recipe_cached(wrong)
    assert Path(environment["CONAN_HOME"]).is_dir()
    assert len(exports) == 1
    assert ("--user" in exports[0]) == bool(namespace)
    assert ("--channel" in exports[0]) == ("/stable" in namespace)


@pytest.mark.req("SP-ASHIBA-008")
@pytest.mark.req("SP-ASHIBA-040")
@pytest.mark.parametrize("level", [None, "quiet"], ids=["default", "quiet"])
@pytest.mark.parametrize("failure", ["exit", "json-error"])
def test_failed_recipe_lookup_reports_the_log_instead_of_a_cache_miss(
    tmp_path, environment, monkeypatch, level, failure
):
    """Both failed commands and errors in a successful listing stop preparation."""
    environment.pop("CONAN_LOG_LEVEL", None)
    if level:
        environment["CONAN_LOG_LEVEL"] = level
    output = tmp_path / "out"
    conan = gateway.checked_conan(VERSION, output, environ=environment)
    run = subprocess.run
    stdout = (
        json.dumps({"Local Cache": {"error": "lookup failed"}})
        if failure == "json-error"
        else ""
    )
    stderr = "" if level else "sample diagnostic"
    failures = []

    def fail_lookup(command, **kwargs):
        if command[1] == "list":
            failures.append(command)
            return subprocess.CompletedProcess(
                command, int(failure == "exit"), stdout, stderr
            )
        return run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", fail_lookup)
    with pytest.raises(AshibaError) as caught:
        conan.recipe_cached("sdk/1.0#" + "0" * 32)
    assert len(failures) == 1
    log = output / "logs" / "cache-path.log"
    assert str(log) in caught.value.reason and caught.value.next_action
    assert log.read_text(encoding="utf-8") == stdout + "\n" + stderr


@pytest.mark.req("SP-ASHIBA-008")
@pytest.mark.parametrize(
    "reference",
    [
        "sdk/1.2.3",
        "sdk/1.2.3#",
        "/1.2.3#abc",
        "sdk/#abc",
        "sdk/1.2.3@#abc",
        "sdk/1.2.3@/stable#abc",
        "sdk/1.2.3@sync-dev-org/#abc",
        "sdk/1.2.3@sync-dev-org/stable/extra#abc",
        "sdk/1.2.3@sync dev org#abc",
        "sdk/1.2.3@sync-dev-org#abc%1234",
    ],
)
def test_invalid_locked_recipe_references_stop_before_export(
    tmp_path, environment, monkeypatch, reference
):
    """Malformed locked references identify the input before Conan can export it."""
    conan = gateway.checked_conan(VERSION, tmp_path / "out", environ=environment)

    def run(command, **kwargs):
        pytest.fail("invalid references must stop before starting a process")

    monkeypatch.setattr(gateway.subprocess, "run", run)
    with pytest.raises(AshibaError) as caught:
        conan.export_recipe(tmp_path / "recipe", reference)
    assert caught.value.operation == "export recipe"
    assert caught.value.reason == "invalid locked recipe reference"
    assert "locked reference" in caught.value.next_action


@pytest.mark.req("SP-ASHIBA-040")
@pytest.mark.req("SP-ASHIBA-012")
@pytest.mark.parametrize("blocked_log", [False, True], ids=["recorded", "unwritable"])
def test_failed_export_records_both_streams_or_reports_the_original_failure(
    tmp_path, environment, blocked_log
):
    """Failed exports preserve both streams or report a log write failure."""
    if not blocked_log:
        # The recorded log includes Conan's diagnostic for the raised exception.
        environment.pop("CONAN_LOG_LEVEL", None)
    output = tmp_path / "preparation output"
    conan = gateway.checked_conan(VERSION, output, environ=environment)
    recipe = tmp_path / "broken-recipe"
    recipe.mkdir()
    (recipe / "conanfile.py").write_text(
        "from conan import ConanFile\nimport sys\n"
        "class Broken(ConanFile):\n"
        "    def export(self):\n"
        "        print('EXPORT_STDOUT 診断', file=sys.stdout)\n"
        "        print('EXPORT_STDERR 診断', file=sys.stderr)\n"
        "        raise Exception('fixture export failure')\n",
        encoding="utf-8",
    )
    log = output / "logs" / "export-recipe.log"
    if blocked_log:
        log.mkdir(parents=True)
    with pytest.raises(AshibaError) as caught:
        conan.export_recipe(recipe, "broken/1.0#" + "0" * 32)
    assert caught.value.operation == "export recipe"
    assert "external command failed" in caught.value.reason
    assert str(log) in str(caught.value)
    assert caught.value.next_action
    if blocked_log:
        assert "cannot write" in caught.value.reason
    else:
        diagnostic = log.read_text(encoding="utf-8")
        assert "EXPORT_STDOUT 診断" in diagnostic
        assert "EXPORT_STDERR 診断" in diagnostic
        assert "fixture export failure" in diagnostic


@pytest.mark.req("SP-ASHIBA-040")
def test_failed_conan_export_records_utf8_despite_the_callers_encoding(
    tmp_path, environment
):
    """Both output streams retain Unicode when the caller requests Latin-1."""
    # Enable Conan's exception diagnostic alongside the recipe's own output.
    environment.pop("CONAN_LOG_LEVEL", None)
    environment["PYTHONIOENCODING"] = "latin-1"
    before = dict(environment)
    output = tmp_path / "preparation output"
    conan = gateway.checked_conan(VERSION, output, environ=environment)
    recipe = tmp_path / "broken-recipe"
    recipe.mkdir()
    (recipe / "conanfile.py").write_text(
        "from conan import ConanFile\nimport sys\n"
        "class Broken(ConanFile):\n"
        "    def export(self):\n"
        "        print('EXPORT_STDOUT 診断', file=sys.stdout)\n"
        "        print('EXPORT_STDERR 診断', file=sys.stderr)\n"
        "        raise Exception('fixture export failure')\n",
        encoding="utf-8",
    )
    log = output / "logs" / "export-recipe.log"
    with pytest.raises(AshibaError) as caught:
        conan.export_recipe(recipe, "broken/1.0#" + "0" * 32)
    assert caught.value.operation == "export recipe"
    assert str(log) in str(caught.value)
    diagnostic = log.read_text(encoding="utf-8")
    assert "EXPORT_STDOUT 診断" in diagnostic
    assert "EXPORT_STDERR 診断" in diagnostic
    assert "fixture export failure" in diagnostic
    assert environment == before


@pytest.fixture
def failed_conan(tmp_path, monkeypatch):
    """Fail a Conan operation while letting tests supply local query responses."""
    home = tmp_path / "home"
    home.mkdir()
    environ = {"CONAN_HOME": str(home)}
    responses = {("config", "home"): (0, f"{home}\n", "fixture home diagnostic")}
    conan = gateway.Conan("fixture-conan", environ, tmp_path)

    def run(command, **kwargs):
        assert command[0] == conan.executable
        assert kwargs["env"] is environ
        if command[1] in {"export", "install", "graph"}:
            return subprocess.CompletedProcess(command, 1, "stdout 診断", "stderr 診断")
        return subprocess.CompletedProcess(command, *responses[tuple(command[1:])])

    monkeypatch.setattr(subprocess, "run", run)
    return conan, home, responses


@pytest.mark.req("SP-ASHIBA-040")
@pytest.mark.parametrize(
    "operation, log_name",
    [
        ("install dependencies", "install-dependencies.log"),
        ("check build tool binaries", "check-build-tool-binaries.log"),
    ],
)
@pytest.mark.parametrize("has_credentials", [False, True], ids=["anonymous", "auth"])
def test_failed_resolution_logs_both_streams_only_without_authentication(
    failed_conan, tmp_path, operation, log_name, has_credentials
):
    """Install and graph info report a log only when its raw output was saved."""
    conan, home, _ = failed_conan
    if has_credentials:
        (home / "source_credentials.json").touch()
    log = tmp_path / "logs" / log_name
    with pytest.raises(AshibaError) as caught:
        if operation == "install dependencies":
            conan.install((), tmp_path, offline=True)
        else:
            conan.require_cached_tools(())

    assert caught.value.operation == operation
    assert "ashiba prepare" in caught.value.next_action
    if has_credentials:
        assert not log.exists()
        assert log.name not in str(caught.value)
        assert "read the Conan log" not in caught.value.next_action
        assert "診断" not in str(caught.value)
    else:
        assert log.read_text(encoding="utf-8") == "stdout 診断\nstderr 診断"
        assert str(log) in str(caught.value)


def export_failure(conan, output):
    with pytest.raises(AshibaError) as caught:
        conan.export_recipe(output, "broken/1.0#" + "0" * 32)
    return caught.value


def assert_export_failure_omits_log(error, log):
    assert error.operation == "export recipe"
    assert "locked reference" in error.next_action
    assert "read the Conan log" not in error.next_action
    assert log.name not in str(error)
    assert "診断" not in str(error)
    assert "fixture home diagnostic" not in str(error)
    assert "fixture login diagnostic" not in str(error)


@pytest.mark.req("SP-ASHIBA-040")
@pytest.mark.parametrize(
    "entry",
    [
        "source_credentials.json",
        "credentials.json",
        "extensions/plugins/auth_source.py",
        "extensions/plugins/auth_remote.py",
    ],
)
def test_failed_export_does_not_record_output_with_a_conan_authentication_file(
    failed_conan, tmp_path, entry
):
    """Each recognized credential or plugin file independently suppresses the log."""
    conan, home, _ = failed_conan
    path = home / entry
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()

    assert_export_failure_omits_log(
        export_failure(conan, tmp_path), tmp_path / "logs" / "export-recipe.log"
    )
    assert not (tmp_path / "logs").exists()


@pytest.mark.req("SP-ASHIBA-040")
@pytest.mark.parametrize(
    "key",
    [
        "CONAN_LOGIN_USERNAME",
        "CONAN_LOGIN_USERNAME_EXAMPLE",
        "CONAN_PASSWORD",
        "CONAN_PASSWORD_EXAMPLE",
        "conan_password_example",
    ],
)
def test_failed_export_does_not_record_output_with_a_conan_login_environment_key(
    failed_conan, tmp_path, monkeypatch, key
):
    """The presence of a global or per-remote login key is enough to omit the log."""
    conan, _, responses = failed_conan
    if key.islower():
        monkeypatch.setattr(gateway, "_WINDOWS", True)
    conan.environment[key] = ""
    responses.clear()  # Login keys decide whether to log before any Conan query.

    assert_export_failure_omits_log(
        export_failure(conan, tmp_path), tmp_path / "logs" / "export-recipe.log"
    )
    assert not (tmp_path / "logs").exists()


@pytest.mark.req("SP-ASHIBA-009")
@pytest.mark.req("SP-ASHIBA-040")
@pytest.mark.parametrize("operation", ["export", "install"])
def test_failed_cache_only_commands_skip_saved_remote_login_checks(
    failed_conan, tmp_path, monkeypatch, operation
):
    """A local export or offline install can log even when a login database exists."""
    conan, home, _ = failed_conan
    database = home / ".conan.db"
    database.touch()
    stat_path = Path.stat

    def stat_without_login_database(path, **kwargs):
        if path == database:
            pytest.fail("a cache-only command must skip the remote login database")
        return stat_path(path, **kwargs)

    monkeypatch.setattr(Path, "stat", stat_without_login_database)
    if operation == "export":
        error = export_failure(conan, tmp_path)
        log = tmp_path / "logs" / "export-recipe.log"
    else:
        with pytest.raises(AshibaError) as caught:
            conan.install(("--no-remote",), tmp_path, offline=True)
        error = caught.value
        log = tmp_path / "logs" / "install-dependencies.log"

    assert str(log) in str(error)
    assert log.read_text(encoding="utf-8") == "stdout 診断\nstderr 診断"


@pytest.mark.req("SP-ASHIBA-040")
@pytest.mark.parametrize(
    ("exit_code", "reply"),
    [
        pytest.param(
            0,
            [{"name": "fixture", "user_name": None, "authenticated": True}],
            id="authenticated",
        ),
        pytest.param(
            0,
            [{"name": "fixture", "user_name": "fixture-user", "authenticated": False}],
            id="selected-user-only",
        ),
        pytest.param(1, "", id="query-failed"),
        pytest.param(0, "unparseable fixture", id="invalid-json"),
        pytest.param(
            0,
            "[" * 10_000 + "null" + "]" * 10_000,
            id="deeply-nested-json",
        ),
        pytest.param(
            0, [{"name": "fixture", "authenticated": False}], id="missing-user-field"
        ),
        pytest.param(
            0,
            [{"name": "fixture", "user_name": None, "authenticated": 0}],
            id="non-boolean-authenticated",
        ),
        pytest.param(0, [], id="no-remote-records"),
    ],
)
def test_failed_online_install_omits_log_for_present_or_uncertain_saved_login(
    failed_conan, tmp_path, exit_code, reply
):
    """An existing login database permits logging only after confirming anonymity."""
    conan, home, responses = failed_conan
    (home / ".conan.db").touch()
    responses["remote", "list-users", "--format=json"] = (
        exit_code,
        reply if isinstance(reply, str) else json.dumps(reply),
        "fixture login diagnostic",
    )

    with pytest.raises(AshibaError) as caught:
        conan.install((), tmp_path, offline=False)
    assert caught.value.operation == "install dependencies"
    assert "ashiba prepare --stage all" in caught.value.next_action
    assert "read the Conan log" not in caught.value.next_action
    assert "install-dependencies.log" not in str(caught.value)
    assert "診断" not in str(caught.value)
    assert "fixture login diagnostic" not in str(caught.value)
    assert not (tmp_path / "logs").exists()


@pytest.mark.req("SP-ASHIBA-040")
@pytest.mark.parametrize("failure", ["home-query-failed", "invalid-home", "stat-error"])
def test_failed_export_omits_log_when_home_authentication_cannot_be_checked(
    failed_conan, tmp_path, monkeypatch, failure
):
    """Unusable home responses and filesystem errors leave raw output unrecorded."""
    conan, home, responses = failed_conan
    if failure == "home-query-failed":
        responses["config", "home"] = (1, str(home), "fixture home diagnostic")
    elif failure == "invalid-home":
        responses["config", "home"] = (0, "relative-home\n", "fixture home diagnostic")
    else:
        stat_path = Path.stat

        def stat_with_denied_credentials(path, **kwargs):
            if path == home / "source_credentials.json":
                raise PermissionError("fixture permission failure")
            return stat_path(path, **kwargs)

        monkeypatch.setattr(Path, "stat", stat_with_denied_credentials)

    assert_export_failure_omits_log(
        export_failure(conan, tmp_path), tmp_path / "logs" / "export-recipe.log"
    )
    assert not (tmp_path / "logs").exists()


@pytest.mark.req("SP-ASHIBA-040")
def test_failed_export_with_authentication_preserves_the_previous_log(
    failed_conan, tmp_path
):
    """An earlier log survives a later failure for which no output can be recorded."""
    conan, home, _ = failed_conan
    log = tmp_path / "logs" / "export-recipe.log"
    log.parent.mkdir()
    original = b"earlier failure\r\n"
    log.write_bytes(original)
    (home / "credentials.json").touch()

    error = export_failure(conan, tmp_path)
    assert log.read_bytes() == original
    assert_export_failure_omits_log(error, log)


@pytest.mark.req("SP-ASHIBA-040")
@pytest.mark.parametrize("has_credentials", [False, True], ids=["anonymous", "auth"])
def test_failed_online_install_checks_the_home_selected_by_conanrc(
    tmp_path, environment, run_conan, monkeypatch, has_credentials
):
    """Conan can choose a different home whose login database may be anonymous."""
    cwd = tmp_path / "checkout"
    cwd.mkdir()
    selected = tmp_path / "effective home"
    (cwd / ".conanrc").write_text(
        f"conan_home={selected.as_posix()}\n", encoding="utf-8"
    )
    monkeypatch.chdir(cwd)
    conan = gateway.checked_conan(VERSION, tmp_path, environ=environment)
    run_conan(
        [conan.executable, "remote", "list-users", "--format=json"],
        env=conan.environment,
        capture_output=True,
        text=True,
        check=True,
    )
    assert (selected / ".conan.db").is_file()
    if has_credentials:
        (selected / "credentials.json").touch()
    queries = []

    def run(command, **kwargs):
        assert command[0] == conan.executable
        assert kwargs["env"] is conan.environment
        if command[1] == "install":
            return subprocess.CompletedProcess(command, 1, "stdout 診断", "stderr 診断")
        result = real_run(command, **kwargs)
        if command[1:3] == ["remote", "list-users"]:
            queries.append(json.loads(result.stdout))
        return result

    real_run = subprocess.run
    monkeypatch.setattr(subprocess, "run", run)
    log = tmp_path / "logs" / "install-dependencies.log"
    with pytest.raises(AshibaError) as caught:
        conan.install((), tmp_path, offline=False)
    error = caught.value
    if has_credentials:
        assert error.operation == "install dependencies"
        assert "ashiba prepare --stage all" in error.next_action
        assert log.name not in str(error)
        assert "診断" not in str(error)
        assert not log.exists()
        assert not queries
    else:
        assert str(log) in str(error)
        assert log.read_text(encoding="utf-8") == "stdout 診断\nstderr 診断"
        (users,) = queries
        assert users
        assert all(
            row["authenticated"] is False and row["user_name"] is None for row in users
        )


def install_graph_arguments(root):
    """Name the consumer and profile of an install graph directory for Conan."""
    profile = str(root / "profile")
    return (
        str(root / "conanfile.py"),
        "-pr:h",
        profile,
        "-pr:b",
        profile,
        "--no-remote",
    )


@pytest.fixture(scope="session")
def install_graph_template(tmp_path_factory, run_conan, write_profile):
    """Export a local graph with cached, host and build-context dependencies once."""
    root = tmp_path_factory.mktemp("install-graph")
    conan = gateway.checked_conan(
        VERSION, root / "out", environ={**os.environ, "CONAN_HOME": str(root / "home")}
    )
    profile = root / "profile"
    write_profile(profile)
    references = {}
    for name in ("cached", "zeta", "alpha"):
        folder = root / name
        folder.mkdir()
        (folder / "conanfile.py").write_text(
            "from conan import ConanFile\nclass Package(ConanFile):\n"
            f"    name = {name!r}\n    version = '1.0'\n"
            "    package_type = 'application'\n"
        )
        reference = name + ("/1.0@team/stable" if name == "zeta" else "/1.0")
        references[name] = conan.export_recipe(folder, reference + "#" + "0" * 32)
        if name == "cached":
            run_conan(
                [
                    conan.executable,
                    "create",
                    str(folder),
                    "-pr:h",
                    str(profile),
                    "-pr:b",
                    str(profile),
                    "--no-remote",
                ],
                env=conan.environment,
                capture_output=True,
                text=True,
                check=True,
            )
    (root / "conanfile.py").write_text(
        "from conan import ConanFile\nclass Consumer(ConanFile):\n"
        "    requires = 'zeta/1.0@team/stable', 'alpha/1.0', 'cached/1.0'\n"
        "    tool_requires = 'zeta/1.0@team/stable'\n"
        "    generators = 'VirtualBuildEnv'\n"
    )
    resolved = run_conan(
        [
            conan.executable,
            "graph",
            "info",
            *install_graph_arguments(root),
            "--format=json",
        ],
        env=conan.environment,
        capture_output=True,
        text=True,
        check=True,
    )
    nodes = json.loads(resolved.stdout)["graph"]["nodes"].values()
    expected = {
        node["name"]: references[node["name"]] + ":" + node["package_id"]
        for node in nodes
        if node["name"] in references
    }
    return root, expected


@pytest.fixture
def install_graph(install_graph_template, tmp_path, environment):
    """Copy the exported graph and its Conan home into the test's directory.

    The Conan cache database stores folders relative to the cache, so the copied
    home works in the test's directory.
    """
    template, expected = install_graph_template
    shutil.copytree(template, tmp_path, symlinks=True, dirs_exist_ok=True)
    output = tmp_path / "out"
    conan = gateway.checked_conan(VERSION, output, environ=environment)
    return conan, install_graph_arguments(tmp_path), output, expected


@pytest.mark.req("SP-ASHIBA-038")
@pytest.mark.parametrize(
    "cached, has_credentials",
    [
        pytest.param(False, False, id="missing-binaries"),
        pytest.param(True, False, id="all-cached"),
        pytest.param(False, True, id="authentication-file-present"),
    ],
)
def test_install_records_exact_graph_and_sorted_unique_built_references(
    install_graph, monkeypatch, cached, has_credentials
):
    """Install preserves Conan's JSON and reports only packages built from source."""
    conan, graph, output, expected = install_graph
    if has_credentials:
        (Path(conan.environment["CONAN_HOME"]) / "credentials.json").write_text(
            "{}", encoding="utf-8"
        )
    if cached:
        conan.install(graph, output, offline=False)
    stdout = []
    real_run = subprocess.run

    def run(command, **kwargs):
        result = real_run(command, **kwargs)
        if command[1:2] == ["install"]:
            stdout.append(result.stdout)
        return result

    monkeypatch.setattr(subprocess, "run", run)
    generators, graph_path, built_packages = conan.install(
        graph, output, offline=cached
    )
    assert generators == output
    assert graph_path == output / "install-graph.json"
    assert len(stdout) == 1
    assert graph_path.read_bytes() == stdout[0].encode("utf-8")
    assert built_packages == (() if cached else (expected["alpha"], expected["zeta"]))
    nodes = json.loads(stdout[0])["graph"]["nodes"].values()
    zeta = [node for node in nodes if node["name"] == "zeta"]
    assert {node["context"] for node in zeta} == {"host", "build"}
    assert all(node["binary"] == ("Cache" if cached else "Build") for node in zeta)


@pytest.mark.req("SP-ASHIBA-012")
def test_unwritable_install_graph_stops_with_operation_and_next_action(install_graph):
    """A recording failure is actionable even after Conan installs successfully."""
    conan, graph, output, _ = install_graph
    (output / "install-graph.json").mkdir(parents=True)
    with pytest.raises(AshibaError) as caught:
        conan.install(graph, output, offline=False)
    assert caught.value.operation == "record install graph"
    assert "install-graph.json" in caught.value.reason
    assert "output" in caught.value.next_action
    assert "writable" in caught.value.next_action


@pytest.mark.req("SP-ASHIBA-010")
@pytest.mark.parametrize(
    ("location", "needs_token"),
    [
        ("https://api.github.com/repos/example/fixture/releases/assets/123", True),
        ("https://example.invalid/archive.tar.gz", False),
        ("https://api.github.com.example.invalid/repos/a/b/releases/assets/123", False),
        ("https://api.github.com/repos/example/fixture/tarball/main", False),
        ("http://api.github.com/repos/example/fixture/releases/assets/123", False),
    ],
)
def test_only_github_release_asset_api_urls_receive_the_github_token(
    location, needs_token
):
    """Authentication is limited to the declared GitHub Release asset endpoint."""
    assert gateway._requires_token(location) == needs_token


@pytest.mark.req("SP-ASHIBA-010")
@pytest.mark.req("SP-ASHIBA-029")
@pytest.mark.req("SP-ASHIBA-040")
@pytest.mark.parametrize(
    ("private", "fails", "output_name"),
    [
        pytest.param(False, False, "out", id="anonymous-success"),
        pytest.param(False, True, "out", id="anonymous-download-failure"),
        pytest.param(True, False, "out", id="private-success"),
        pytest.param(True, True, "out", id="private-download-failure"),
        pytest.param(
            True,
            False,
            "output with conanrc",
            id="private-with-conanrc",
            marks=pytest.mark.req("SP-ASHIBA-059"),
        ),
        pytest.param(
            True,
            False,
            "output=with conanrc",
            id="private-with-conanrc-and-equals-in-path",
            marks=pytest.mark.req("SP-ASHIBA-059"),
        ),
        pytest.param(
            True,
            False,
            "output\nwith conanrc",
            id="private-with-conanrc-and-newline-in-path",
            marks=[
                pytest.mark.req("SP-ASHIBA-059"),
                pytest.mark.skipif(
                    os.name == "nt", reason="Windows paths cannot contain newlines"
                ),
            ],
        ),
    ],
)
def test_downloads_erase_credentials_and_do_not_expose_tokens(
    tmp_path, environment, monkeypatch, capsys, private, fails, output_name
):
    """Real Conan downloads leave no token in output, environments or files."""
    token = "fixture-only-download-token"
    content = b"recipe archive fixture"
    output_dir = tmp_path / output_name
    ancestor_home = tmp_path / "other home"
    observed_credentials, requests, process_checks = [], [], []
    environment["GH_TOKEN"] = token
    environment["GITHUB_TOKEN"] = token
    environment["GH_ENTERPRISE_TOKEN"] = token
    environment["GITHUB_ENTERPRISE_TOKEN"] = token
    before = dict(environment)
    real_run = subprocess.run
    auth_calls = []

    class Assets(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            requests.append(self.path)
            expected_header = "Bearer " + token if private else None
            if self.headers.get("Authorization") != expected_header:
                self.send_error(401)
                return
            credentials = list(tmp_path.rglob("source_credentials.json"))
            if private:
                (credential,) = credentials
                assert credential.parent.parent.parent == output_dir
                assert credential.parent.parent.name.startswith(".recipe-download-")
                observed_credentials.append(
                    (credential, stat.S_IMODE(credential.stat().st_mode))
                )
                assert self.headers["Accept"] == "application/octet-stream"
                assert (
                    json.loads(credential.read_text())["credentials"][0]["token"]
                    == token
                )
            else:
                assert not credentials
            self.send_response(403 if fails else 200)
            self.end_headers()
            self.wfile.write(token.encode() if fails else content)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Assets)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    location = f"http://127.0.0.1:{server.server_port}/assets/123"
    if private:
        monkeypatch.setattr(gateway, "_GITHUB_ASSET", re.compile(re.escape(location)))

    def run(command, **kwargs):
        if Path(command[0]).stem == "gh":
            auth_calls.append(command)
            assert command[1:] == ["auth", "token"]
            assert kwargs["env"]["GH_TOKEN"] == token
            assert kwargs["env"]["GITHUB_TOKEN"] == token
            return subprocess.CompletedProcess(command, 0, token + "\n", "")
        process_checks.append(
            token not in " ".join(command)
            and all(token not in value for value in kwargs["env"].values())
        )
        return real_run(command, **kwargs)

    monkeypatch.setattr(gateway.subprocess, "run", run)
    destination = output_dir / "archive.tar.gz"
    try:
        conan = gateway.checked_conan(VERSION, output_dir, environ=environment)
        if fails:
            with pytest.raises(AshibaError) as caught:
                conan.fetch_archive(location, destination, environ=environment)
            assert caught.value.operation == "fetch recipe archive"
            assert caught.value.next_action
            diagnostic = "".join(traceback.format_exception(caught.value))
            assert token not in diagnostic
            assert not destination.exists()
        else:
            with monkeypatch.context() as caller:
                if output_name != "out":
                    cwd = tmp_path / "checkout" / "caller"
                    cwd.mkdir(parents=True)
                    ancestor_home.mkdir()
                    (tmp_path / ".conanrc").write_text(
                        f"conan_home={ancestor_home.as_posix()}\n", encoding="utf-8"
                    )
                    caller.chdir(cwd)
                result = conan.fetch_archive(location, destination, environ=environment)
            assert result == destination
            assert result.read_bytes() == content
        # A later Conan operation has neither the credential nor the token.
        assert not conan.recipe_cached("absent/1.0#" + "0" * 32)
        assert token not in repr(conan.environment)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert requests == ["/assets/123"]
    assert len(auth_calls) == int(private)
    assert process_checks and all(process_checks)
    if private:
        assert observed_credentials
        assert all(not path.parent.parent.exists() for path, _ in observed_credentials)
        if os.name != "nt":
            assert all(mode == 0o600 for _, mode in observed_credentials)
    assert environment == before
    output = capsys.readouterr()
    assert token not in output.out + output.err
    assert not list(tmp_path.rglob("source_credentials.json"))
    assert not (output_dir / "logs").exists()
    if output_name != "out":
        assert list(ancestor_home.iterdir()) == []
    assert all(
        token.encode() not in path.read_bytes()
        for path in tmp_path.rglob("*")
        if path.is_file()
    )


@pytest.mark.req("SP-ASHIBA-010")
@pytest.mark.parametrize("failure", ["rejected", "empty", "os-error", "timeout"])
def test_authentication_failures_are_sanitized_and_remove_the_staging_directory(
    tmp_path, environment, monkeypatch, capsys, failure
):
    """Failed authentication cannot leak process diagnostics or retained files."""
    token = "fixture-only-auth-error-token"
    real_run = subprocess.run
    calls = []

    def run(command, **kwargs):
        if Path(command[0]).stem != "gh":
            calls.append(command[1])
            return real_run(command, **kwargs)
        if failure == "os-error":
            raise OSError(token)
        if failure == "timeout":
            raise subprocess.TimeoutExpired(command, 1, output=token, stderr=token)
        return subprocess.CompletedProcess(
            command,
            1 if failure == "rejected" else 0,
            token if failure == "rejected" else "",
            token,
        )

    monkeypatch.setattr(gateway.subprocess, "run", run)
    conan = gateway.checked_conan(VERSION, tmp_path / "out", environ=environment)
    destination = tmp_path / "out" / "archive"
    with pytest.raises(AshibaError) as caught:
        conan.fetch_archive(
            "https://api.github.com/repos/example/fixture/releases/assets/123",
            destination,
        )
    assert caught.value.operation == "fetch recipe archive"
    assert token not in "".join(traceback.format_exception(caught.value))
    assert calls == ["--version"]
    assert not destination.exists()
    assert not list((tmp_path / "out").iterdir())
    assert not list(tmp_path.rglob("source_credentials.json"))
    output = capsys.readouterr()
    assert token not in output.out + output.err


@pytest.mark.req("SP-ASHIBA-012")
def test_failed_recipe_export_has_a_safe_operation_and_next_action(
    tmp_path, environment, capsys
):
    """Conan's raw recipe failure output stays out of the displayed exception."""
    recipe = tmp_path / "broken"
    recipe.mkdir()
    marker = "fixture-only-recipe-output"
    (recipe / "conanfile.py").write_text(f'raise RuntimeError("{marker}")\n')
    conan = gateway.checked_conan(VERSION, tmp_path / "out", environ=environment)
    with pytest.raises(AshibaError) as caught:
        conan.export_recipe(recipe, "broken/1.0#" + "0" * 32)
    assert caught.value.operation == "export recipe"
    assert caught.value.next_action
    assert marker not in "".join(traceback.format_exception(caught.value))
    output = capsys.readouterr()
    assert marker not in output.out + output.err


@pytest.mark.req("SP-ASHIBA-011")
def test_build_environment_activates_all_conan_variables_without_changing_parent(
    tmp_path, environment
):
    """Activation preserves Conan variables and strips repository inputs."""
    prefix = str(tmp_path / "fixture tool path") + os.pathsep
    script = tmp_path / ("conanbuild.bat" if os.name == "nt" else "conanbuild.sh")
    script.write_text(
        'set "FIXTURE_UNRELATED_CONAN_VALUE=full environment"\n'
        f'set "PATH={prefix}%PATH%"\n'
        if os.name == "nt"
        else "export FIXTURE_UNRELATED_CONAN_VALUE='full environment'\n"
        f"export PATH='{prefix}'\"$PATH\"\n"
    )
    environment.update(GIT_WORK_TREE="/foreign/git", GH_TOKEN="fixture-secret")
    before = dict(environment)
    result = gateway.build_environment(tmp_path, environ=environment)
    assert result["FIXTURE_UNRELATED_CONAN_VALUE"] == "full environment"
    assert result["PATH"].startswith(prefix)
    assert "GH_TOKEN" not in result and "GIT_WORK_TREE" not in result
    assert environment == before
    assert "FIXTURE_UNRELATED_CONAN_VALUE" not in os.environ


@pytest.mark.req("SP-ASHIBA-039")
def test_run_environment_keeps_library_paths_set_by_conans_run_script(
    tmp_path, environment, run_conan, write_profile
):
    """Library search paths that Conan's run script prepends reach the result."""
    conan = gateway.checked_conan(VERSION, tmp_path / "out", environ=environment)
    libraries = tmp_path / "runtime" / "lib"
    libraries.mkdir(parents=True)
    variables = ("DYLD_LIBRARY_PATH", "LD_LIBRARY_PATH")
    consumer = tmp_path / "consumer"
    consumer.mkdir()
    (consumer / "conanfile.py").write_text(
        "from conan import ConanFile\nclass Consumer(ConanFile):\n"
        "    settings = 'os', 'arch', 'build_type'\n"
        "    generators = 'VirtualRunEnv'\n"
    )
    profile = tmp_path / "profile"
    write_profile(
        profile,
        settings={"build_type": "Release"},
        extra="[runenv]\n"
        + "".join(f"{name}=+(path){libraries}\n" for name in variables),
    )
    generators = tmp_path / "generators"
    run_conan(
        [
            conan.executable,
            "install",
            str(consumer),
            "--profile:host",
            str(profile),
            "--profile:build",
            str(profile),
            "--output-folder",
            str(generators),
            "--no-remote",
        ],
        env=dict(conan.environment),
        capture_output=True,
        text=True,
        check=True,
    )
    result = gateway.build_environment(generators, kind="run", environ=environment)
    for name in variables:
        assert result[name].split(os.pathsep)[0] == str(libraries)


@pytest.mark.req("SP-ASHIBA-039")
@pytest.mark.req("SP-ASHIBA-011")
@pytest.mark.skipif(os.name != "nt", reason="requires Windows batch activation")
@pytest.mark.parametrize("kind", ["build", "run"])
@pytest.mark.parametrize("explicit_base", [False, True], ids=["empty", "explicit"])
def test_windows_conan_environment_without_comspec(
    tmp_path, environment, run_conan, monkeypatch, kind, explicit_base
):
    """Conan's batch environments activate without COMSPEC in the supplied base."""
    conan = gateway.checked_conan(VERSION, tmp_path / "out", environ=environment)
    consumer = tmp_path / "consumer"
    consumer.mkdir()
    (consumer / "conanfile.py").write_text(
        "from conan import ConanFile\nclass Consumer(ConanFile):\n"
        "    settings = 'os', 'arch', 'build_type'\n"
        "    generators = 'VirtualBuildEnv', 'VirtualRunEnv'\n"
    )
    profile = tmp_path / "profile"
    profile.write_text(
        "[settings]\nos=Windows\narch=x86_64\nbuild_type=Release\n"
        "[buildenv]\nASHIBA_FIXTURE_BUILD=build value\n"
        "[runenv]\nASHIBA_FIXTURE_RUN=run value\n"
    )
    generators = tmp_path / "generators"
    run_conan(
        [
            conan.executable,
            "install",
            str(consumer),
            "--profile:host",
            str(profile),
            "--profile:build",
            str(profile),
            "--output-folder",
            str(generators),
            "--no-remote",
        ],
        env=conan.environment,
        capture_output=True,
        text=True,
        check=True,
    )
    assert (generators / "conanbuild.bat").is_file()
    assert (generators / "conanrun.bat").is_file()
    monkeypatch.setenv("ASHIBA_FIXTURE_PARENT", "parent only")
    base = {"ASHIBA_FIXTURE_BASE": "explicit"} if explicit_base else {}
    before, process = dict(base), dict(os.environ)
    result = gateway.build_environment(generators, kind=kind, environ=base)
    assert result[f"ASHIBA_FIXTURE_{kind.upper()}"] == f"{kind} value"
    if explicit_base:
        assert result["ASHIBA_FIXTURE_BASE"] == "explicit"
    else:
        assert "ASHIBA_FIXTURE_BASE" not in result
    assert "ASHIBA_FIXTURE_PARENT" not in result
    assert base == before
    assert dict(os.environ) == process


@pytest.mark.req("SP-ASHIBA-011")
def test_windows_environment_uses_the_aggregate_batch_script_once(
    tmp_path, environment, monkeypatch
):
    """The Windows command activates Conan's MSVC-inclusive aggregate through cmd."""
    monkeypatch.setattr(gateway, "_WINDOWS", True, raising=False)
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        assert "conanbuild.bat" in command
        assert "conanvcvars" not in command
        assert "&&" in command and "call " in command.lower()
        assert "executable" not in kwargs
        assert kwargs["shell"] is True
        assert sys.executable in command
        return subprocess.CompletedProcess(
            command, 0, '{"VCINSTALLDIR":"fixture-msvc"}', ""
        )

    monkeypatch.setattr(gateway.subprocess, "run", run)
    assert (
        gateway.build_environment(tmp_path, environ=environment)["VCINSTALLDIR"]
        == "fixture-msvc"
    )
    assert len(calls) == 1


@pytest.mark.req("SP-ASHIBA-012")
@pytest.mark.parametrize("failure", ["exit", "invalid-json"])
def test_activation_failure_is_sanitized(tmp_path, environment, failure, monkeypatch):
    """Failed or malformed activation reports the operation and next action."""
    marker = "fixture-only-activation-diagnostic"
    script = tmp_path / ("conanbuild.bat" if os.name == "nt" else "conanbuild.sh")
    script.write_text(
        f"echo {marker} >&2\n"
        + (
            ("exit /b 1\n" if os.name == "nt" else "exit 1\n")
            if failure == "exit"
            else f"echo {marker}\n"
        )
    )
    if failure == "invalid-json":
        monkeypatch.setattr(
            gateway.subprocess,
            "run",
            lambda command, **kwargs: subprocess.CompletedProcess(
                command, 0, marker, marker
            ),
        )
    with pytest.raises(AshibaError) as caught:
        gateway.build_environment(tmp_path, environ=environment)
    assert caught.value.operation == "read build environment"
    assert caught.value.next_action
    assert marker not in str(caught.value)


@pytest.mark.req("SP-ASHIBA-009")
@pytest.mark.req("SP-ASHIBA-033")
def test_cache_configuration_persists_storage_and_controls_remote_binaries(
    tmp_path, environment, run_conan
):
    """The importer and later Conan calls share storage and recipe-only policy."""
    conan = gateway.checked_conan(VERSION, tmp_path / "out", environ=environment)
    home = Path(environment["CONAN_HOME"])
    (home / "global.conf").write_text(
        f"core.download:parallel=2\ncore.cache:storage_path={tmp_path / 'previous'}\n"
    )
    storage = tmp_path / "package storage"
    for allow in (False, True):
        conan.configure_cache(storage, remote_binaries=allow, remotes=("conancenter",))
        remotes = json.loads(
            run_conan(
                [conan.executable, "remote", "list", "--format=json"],
                env=conan.environment,
                capture_output=True,
                text=True,
                check=True,
            ).stdout
        )
        assert remotes
        assert all(r["recipes_only"] is not allow for r in remotes if r["enabled"])
    assert (home / "global.conf").read_text() == (
        "core.download:parallel=2\n" + f"core.cache:storage_path={storage}\n"
    )
    assert storage.is_dir()


@pytest.mark.req("SP-ASHIBA-009")
@pytest.mark.req("SP-ASHIBA-043")
def test_default_conan_home_remote_changes_are_announced(tmp_path, environment, capsys):
    """The default home reports a remote policy change only when an update is needed."""
    environment["HOME"] = str(tmp_path)
    environment["CONAN_HOME"] = str(tmp_path / ".conan2")
    conan = gateway.checked_conan(VERSION, tmp_path / "out", environ=environment)
    for attempt in range(2):
        conan.configure_cache(
            tmp_path / "packages", remote_binaries=False, remotes=("conancenter",)
        )
        output = capsys.readouterr().out
        if attempt == 0:
            assert "remote" in output and str(tmp_path / ".conan2") in output
        else:
            assert output == ""


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.req("SP-ASHIBA-033")
@pytest.mark.req("SP-ASHIBA-043")
@pytest.mark.parametrize("value", ["plain", "normalized", "template"])
def test_matching_effective_storage_preserves_existing_configuration(
    tmp_path, environment, value
):
    """Equivalent storage leaves the configuration bytes and time alone."""
    conan = gateway.checked_conan(VERSION, tmp_path / "out", environ=environment)
    home = Path(environment["CONAN_HOME"])
    storage = tmp_path / "package storage"
    storage.mkdir()
    configured = {
        "plain": str(storage),
        "normalized": str(storage / ".." / storage.name),
        "template": (
            '{{ os.path.join(os.getenv("CONAN_HOME"), "..", "package storage") }}'
        ),
    }[value]
    conf = home / "global.conf"
    conf.write_text(
        "# Keep the user's formatting and other settings.\n"
        "core.download:parallel = 2\n"
        f"core.cache:storage_path={configured}\n\n"
    )
    os.utime(conf, ns=(1_600_000_000_000_000_000,) * 2)
    before = conf.read_bytes(), conf.stat().st_mtime_ns
    conan.configure_cache(storage, remote_binaries=None)
    assert (conf.read_bytes(), conf.stat().st_mtime_ns) == before


@pytest.mark.req("SP-ASHIBA-037")
@pytest.mark.req("SP-ASHIBA-009")
@pytest.mark.req("SP-ASHIBA-043")
@pytest.mark.parametrize("allow", [False, True])
def test_remote_policy_updates_only_declared_names_with_different_values(
    tmp_path, environment, monkeypatch, run_conan, allow
):
    """Only changed declared remotes are updated; repeated selection writes nothing."""
    conan = gateway.checked_conan(VERSION, tmp_path / "out", environ=environment)
    for name in ("change", "same", "other", "disabled"):
        directory = tmp_path / name
        (directory / "recipes").mkdir(parents=True)
        arguments = [conan.executable, "remote", "add"]
        recipes_only = not allow if name == "same" else allow
        if recipes_only:
            arguments.append("--recipes-only")
        run_conan(
            [*arguments, name, str(directory)],
            env=conan.environment,
            capture_output=True,
            text=True,
            check=True,
        )
    run_conan(
        [conan.executable, "remote", "disable", "disabled"],
        env=conan.environment,
        capture_output=True,
        text=True,
        check=True,
    )
    registrations = Path(environment["CONAN_HOME"]) / "remotes.json"
    before = json.loads(registrations.read_text())
    calls = []
    real_run = subprocess.run

    def run(command, **kwargs):
        calls.append(command)
        return real_run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    for attempt in range(2):
        os.utime(registrations, ns=(1_600_000_000_000_000_000,) * 2)
        unchanged = registrations.read_bytes(), registrations.stat().st_mtime_ns
        calls.clear()
        conan.configure_cache(
            tmp_path / "packages", remote_binaries=allow, remotes=("change", "same")
        )
        updates = [c[-1] for c in calls if c[1:3] == ["remote", "update"]]
        assert updates == (["change"] if attempt == 0 else [])
        after = json.loads(registrations.read_text())
        for old, new in zip(before["remotes"], after["remotes"], strict=True):
            if old["name"] == "change":
                assert new.get("recipes_only", False) is not allow
                assert {k: v for k, v in new.items() if k != "recipes_only"} == {
                    k: v for k, v in old.items() if k != "recipes_only"
                }
            else:
                assert new == old
        if attempt == 1:
            assert (
                registrations.read_bytes(),
                registrations.stat().st_mtime_ns,
            ) == unchanged


@pytest.mark.req("SP-ASHIBA-037")
@pytest.mark.req("SP-ASHIBA-019")
@pytest.mark.req("SP-ASHIBA-009")
@pytest.mark.req("SP-ASHIBA-043")
@pytest.mark.parametrize(
    ("declared", "other", "disabled", "windows"),
    [
        pytest.param(
            ("team*",),
            "team-extra",
            True,
            False,
            marks=pytest.mark.skipif(
                os.name == "nt",
                reason="Conan remote directories cannot contain * or ? on Windows",
            ),
        ),
        pytest.param(
            ("team?",),
            None,
            False,
            False,
            marks=pytest.mark.skipif(
                os.name == "nt",
                reason="Conan remote directories cannot contain * or ? on Windows",
            ),
        ),
        (("team[",), None, False, False),
        (("team]",), None, False, False),
        (("team",), "TEAM", False, False),
        (("team/dev",), "team\\dev", False, False),
        (("team",), "TEAM", True, True),
        (("TEAM", "team"), None, False, True),
    ],
)
def test_exact_remote_selection_preserves_registration_and_binary_policy(
    tmp_path, environment, monkeypatch, declared, other, disabled, windows, run_conan
):
    """Only enabled matches matter; overlapping declarations may select their union."""
    conan = gateway.checked_conan(VERSION, tmp_path / "out", environ=environment)
    names = ("conancenter", *((other,) if other else ()), *declared)
    for i, name in enumerate(names):
        directory = tmp_path / f"index-{i}"
        (directory / "recipes").mkdir(parents=True)
        run_conan(
            [conan.executable, "remote", "add", "--force", "--", name, str(directory)],
            env=conan.environment,
            capture_output=True,
            text=True,
            check=True,
        )
        if disabled and name == other:
            # Disable the other name before registering its case-sensitive peer;
            # Conan's disable command also uses platform-normalized patterns.
            run_conan(
                [conan.executable, "remote", "disable", "--", name],
                env=conan.environment,
                capture_output=True,
                text=True,
                check=True,
            )
    registrations = Path(environment["CONAN_HOME"]) / "remotes.json"
    before = json.loads(registrations.read_text())
    calls = []
    real_run = subprocess.run

    def run(command, **kwargs):
        calls.append(command)
        return real_run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    for allow in (False, True):
        calls.clear()
        with monkeypatch.context() as matching:
            matching.setattr(
                fnmatch,
                "os",
                SimpleNamespace(
                    path=SimpleNamespace(
                        normcase=ntpath.normcase if windows else posixpath.normcase
                    )
                ),
            )
            conan.configure_cache(
                tmp_path / "packages", remote_binaries=allow, remotes=declared
            )
        assert sum(c[1:3] == ["remote", "list"] for c in calls) == 1
        after = json.loads(registrations.read_text())
        for old, new in zip(before["remotes"], after["remotes"], strict=True):
            expected_policy = (
                old.get("recipes_only", False)
                if old.get("disabled", False) or old["name"] not in declared
                else not allow
            )
            assert new.get("recipes_only", False) == expected_policy
        assert [
            {k: v for k, v in remote.items() if k != "recipes_only"}
            for remote in after["remotes"]
        ] == [
            {k: v for k, v in remote.items() if k != "recipes_only"}
            for remote in before["remotes"]
        ]


@pytest.mark.req("SP-ASHIBA-018")
def test_recipe_folder_contains_the_exact_locked_export(tmp_path, environment):
    """The cache operation returns the exported recipe files at the locked revision."""
    recipe = tmp_path / "recipe"
    recipe.mkdir()
    (recipe / "conanfile.py").write_text(
        "from conan import ConanFile\nclass SDK(ConanFile):\n"
        '    name = "sdk"\n    exports = "patches/*"\n'
    )
    (recipe / "conandata.yml").write_text("sources: {}\n")
    (recipe / "patches").mkdir()
    (recipe / "patches" / "fix.patch").write_text("fixture patch\n")
    conan = gateway.checked_conan(VERSION, tmp_path / "out", environ=environment)
    reference = conan.export_recipe(recipe, "sdk/1.2.3#" + "0" * 32)
    folder = conan.recipe_folder(reference)
    assert folder.is_relative_to(tmp_path / "home")
    for name in ("conanfile.py", "conandata.yml", "patches/fix.patch"):
        assert (folder / name).read_bytes() == (recipe / name).read_bytes()
    with pytest.raises(AshibaError) as caught:
        conan.recipe_folder("sdk/1.2.3#" + "0" * 32)
    assert caught.value.operation == "locate recipe export"
    assert caught.value.next_action


@pytest.mark.req("SP-ASHIBA-018")
def test_recipe_source_folder_contains_the_exact_locked_export_sources(
    tmp_path, environment
):
    """Export sources come from the locked revision even when a newer one exists."""
    recipe = tmp_path / "recipe"
    recipe.mkdir()
    (recipe / "conanfile.py").write_text(
        "from conan import ConanFile\nclass SDK(ConanFile):\n"
        '    name = "sdk"\n    exports_sources = "sources/*"\n'
    )
    (recipe / "sources").mkdir()
    data = recipe / "sources" / "redist.json"
    data.write_text('{"revision": "locked"}\n')
    conan = gateway.checked_conan(VERSION, tmp_path / "out", environ=environment)
    reference = conan.export_recipe(recipe, "sdk/1.2.3#" + "0" * 32)
    data.write_text('{"revision": "newer"}\n')
    newer = conan.export_recipe(recipe, "sdk/1.2.3#" + "0" * 32)
    folder = conan.recipe_source_folder(reference)
    assert folder.is_relative_to(tmp_path / "home")
    assert (folder / "sources/redist.json").read_text() == '{"revision": "locked"}\n'
    assert (conan.recipe_source_folder(newer) / "sources/redist.json").read_bytes() == (
        data.read_bytes()
    )
    with pytest.raises(AshibaError) as caught:
        conan.recipe_source_folder("sdk/1.2.3#" + "0" * 32)
    assert caught.value.operation == "locate recipe export sources"
    assert caught.value.next_action


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.parametrize(
    "empty, quiet",
    [(False, False), (True, False), (False, True)],
    ids=["absent", "empty", "quiet-absent"],
)
def test_recipe_source_folder_is_optional_without_export_sources(
    tmp_path, environment, empty, quiet, run_conan
):
    """Absent and empty export-source directories do not change a recipe's contents."""
    if quiet:
        environment["CONAN_LOG_LEVEL"] = "quiet"
    recipe = tmp_path / "recipe"
    recipe.mkdir()
    (recipe / "conanfile.py").write_text(
        'from conan import ConanFile\nclass SDK(ConanFile):\n    name = "sdk"\n'
    )
    conan = gateway.checked_conan(VERSION, tmp_path / "out", environ=environment)
    reference = conan.export_recipe(recipe, "sdk/1.2.3#" + "0" * 32)
    result = run_conan(
        [conan.executable, "cache", "path", reference, "--folder", "export_source"],
        env=dict(conan.environment),
        capture_output=True,
        text=True,
        check=True,
    )
    folder = Path(result.stdout.strip())
    # Fault setup is limited to this test's disposable cache, addressed by the CLI.
    folder.mkdir(parents=True, exist_ok=True)
    if not empty:
        folder.rmdir()
    assert conan.recipe_source_folder(reference) is None
    assert not (tmp_path / "out" / "logs").exists()


@pytest.mark.req("SP-ASHIBA-012")
@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.parametrize("problem", ["unexpected-layout", "unreadable-parent"])
def test_recipe_sources_require_an_identifiable_readable_cache_entry(
    tmp_path, environment, monkeypatch, problem
):
    """An unknown or inaccessible cache layout cannot establish absent sources."""
    conan = gateway.checked_conan(VERSION, tmp_path / "out", environ=environment)
    recipe = tmp_path / "recipe"
    recipe.mkdir()
    (recipe / "conanfile.py").write_text(
        'from conan import ConanFile\nclass SDK(ConanFile):\n    name = "sdk"\n'
    )
    reference = conan.export_recipe(recipe, "sdk/1.2.3#" + "0" * 32)
    export = conan.recipe_folder(reference)
    if problem == "unexpected-layout":
        unexpected = shutil.copytree(export, export.with_name("different"))
        run = subprocess.run

        def other_layout(command, **kwargs):
            result = run(command, **kwargs)
            if command[1:3] == ["cache", "path"]:
                result.stdout = result.stdout.replace(str(export), str(unexpected))
            return result

        monkeypatch.setattr(subprocess, "run", other_layout)
    else:
        iterdir = Path.iterdir

        def deny_parent(path):
            if path == export.parent:
                raise PermissionError
            return iterdir(path)

        monkeypatch.setattr(Path, "iterdir", deny_parent)
    with pytest.raises(AshibaError) as caught:
        conan.recipe_source_folder(reference)
    assert caught.value.operation == "locate recipe export sources"
    assert caught.value.next_action
