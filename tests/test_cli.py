"""Prepare a native consumer through the command and the real Conan CLI."""

import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from ashiba import cli
from ashiba.preparation import PreparationResult, prepare


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "C++ project"
    root.mkdir()
    for name in os.environ:
        if name.startswith("ASHIBA_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("CONAN_HOME", str(root / "home"))
    (root / "conanfile.py").write_text(
        "from conan import ConanFile\nclass Consumer(ConanFile):\n"
        "    settings = 'os', 'arch', 'compiler', 'build_type'\n"
        "    generators = 'CMakeToolchain', 'VirtualBuildEnv'\n"
    )
    (root / "conan.lock").write_text(
        json.dumps({"version": "0.5", "requires": [], "build_requires": []})
    )
    profile = (
        "[settings]\nos=Linux\narch=x86_64\ncompiler=gcc\ncompiler.version=12\n"
        "compiler.libcxx=libstdc++11\ncompiler.cppstd=17\nbuild_type=Release\n"
    )
    for source in ("file", "env", "arg"):
        for role in ("host", "build"):
            (root / f"{source}-{role}").write_text(profile)
        (root / f"{source}-baseline.json").write_text("{}")
    (root / "ashiba.toml").write_text(
        'conan-version = "2.34.0"\nconsumer = "conanfile.py"\n'
        'lockfile = "conan.lock"\nhost-profile = "./file-host"\n'
        'build-profile = "./file-build"\noutput = "file-out"\n'
        'stage = "recipes"\nconan-home = "file-home"\n'
        'package-storage = "file-packages"\nbaseline = "file-baseline.json"\n'
    )
    return root


@pytest.fixture
def processes(monkeypatch):
    """Observe argv without copying process environments or command output."""
    real_run = subprocess.run
    calls = []

    def run(command, **kwargs):
        calls.append(list(command) if not isinstance(command, str) else command)
        assert Path(command[0]).stem != "gh", "test must not authenticate or fetch"
        return real_run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    return calls


def conan_calls(processes, command):
    return [
        c
        for c in processes
        if isinstance(c, list) and c[1 : 1 + len(command)] == command
    ]


@pytest.mark.req("SP-ASHIBA-002")
@pytest.mark.req("SP-ASHIBA-004")
@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.parametrize("python_project", [False, True])
def test_command_reads_native_and_python_inputs_and_uses_shared_preparation(
    project, python_project, processes, capsys, monkeypatch
):
    """Both input files drive the shared preparation with C++ purpose by default."""
    config = project / "ashiba.toml"
    contents = config.read_text() + '\n[purposes.cpp]\noutput = "cpp-out"\n'
    if python_project:
        contents = contents.replace('conan-version = "2.34.0"\n', "")
        contents = contents.replace("[purposes.cpp]", "[tool.ashiba.purposes.cpp]")
        config.unlink()
        config = project / "pyproject.toml"
        contents = (
            '[build-system]\nrequires = ["conan==2.34.0"]\n[tool.ashiba]\n' + contents
        )
    config.write_text(contents)
    monkeypatch.chdir(project)
    assert cli.main(["prepare"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert cli.prepare is prepare
    assert conan_calls(processes, ["--version"])
    assert report["output"] == str(project / "cpp-out")
    assert report["conan_home"] == str(project / "file-home")
    assert report["toolchain"] is None
    assert report["activation"] == {}


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.parametrize("source", ["file", "env", "arg"])
def test_build_choices_follow_arguments_then_environment_then_file(
    project, source, monkeypatch, processes, capsys
):
    """Output, both profiles, home and package storage use the selected source."""
    arguments = ["prepare", str(project), "--stage", "install"]
    keys = {
        "output": "out",
        "host-profile": "host",
        "build-profile": "build",
        "conan-home": "home",
        "package-storage": "packages",
    }
    for key, suffix in keys.items():
        if source != "file":
            monkeypatch.setenv(
                "ASHIBA_" + key.upper().replace("-", "_"), f"./env-{suffix}"
            )
        if source == "arg":
            arguments.extend(["--" + key, f"./arg-{suffix}"])
    assert cli.main(arguments) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["output"] == str(project / f"{source}-out")
    assert report["conan_home"] == str(project / f"{source}-home")
    assert report["package_storage"] == str(project / f"{source}-packages")
    (install,) = conan_calls(processes, ["install"])
    assert install[install.index("--profile:host") + 1] == str(
        project / f"{source}-host"
    )
    assert install[install.index("--profile:build") + 1] == str(
        project / f"{source}-build"
    )
    assert (
        str(project / f"{source}-packages")
        in (project / f"{source}-home" / "global.conf").read_text()
    )


@pytest.mark.req("SP-ASHIBA-009")
@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.parametrize("mode", ["development", "offline", "release"])
def test_mode_argument_overrides_the_environment_and_selects_install_policy(
    project, mode, monkeypatch, binary_source, capsys
):
    """The mode reaches real Conan install with offline or source build policy."""
    processes, _ = binary_source
    monkeypatch.setenv("ASHIBA_MODE", "offline" if mode != "offline" else "release")
    assert (
        cli.main(["prepare", str(project), "--mode", mode, "--stage", "install"]) == 0
    )
    capsys.readouterr()
    (install,) = conan_calls(processes, ["install"])
    assert ("--no-remote" in install) == (mode == "offline")
    assert ("--build=never" in install) == (mode == "offline")
    assert ("--build=missing:~cmake/*" in install) == (mode != "offline")


@pytest.mark.req("SP-ASHIBA-009")
@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.parametrize("remote", [False, True])
def test_remote_binary_switch_can_override_both_boolean_values(
    project, remote, monkeypatch, processes, capsys
):
    """Explicit enable and disable switches override ASHIBA_REMOTE_BINARIES."""
    monkeypatch.setenv("ASHIBA_REMOTE_BINARIES", "0" if remote else "1")
    assert (
        cli.main(
            [
                "prepare",
                str(project),
                "--stage",
                "install",
                "--remote-binaries" if remote else "--no-remote-binaries",
            ]
        )
        == 0
    )
    capsys.readouterr()
    updates = conan_calls(processes, ["remote", "update"])
    assert updates
    assert all(f"--recipes-only={not remote}" in call for call in updates)


@pytest.mark.req("SP-ASHIBA-009")
@pytest.mark.parametrize(
    "selection",
    [
        ["--offline", "--release"],
        ["--release", "--offline"],
        ["--mode", "offline", "--release"],
        ["--mode", "offline", "--mode", "release"],
        ["--mode", "release", "--mode", "offline"],
    ],
)
def test_conflicting_modes_stop_before_starting_conan(
    project, selection, processes, capsys
):
    """Mutually exclusive modes produce a nonzero argument error with no work."""
    with pytest.raises(SystemExit) as caught:
        cli.main(["prepare", str(project), *selection])
    assert caught.value.code == 2
    assert not processes
    captured = capsys.readouterr()
    assert "parse arguments" in captured.err
    assert "--help" in captured.err
    assert "Traceback" not in captured.err


@pytest.fixture
def binary_source(project, monkeypatch):
    """Replace only authenticated HTTP; execute Conan and the fetched tool."""
    config = project / "ashiba.toml"
    config.write_text(
        config.read_text()
        + '\n[binaries]\nrepository = "example/binaries"\ncatalog-tag = "v1"\n'
        + 'tool-commit = "'
        + "a" * 40
        + '"\n'
        + 'catalog-sha256 = "'
        + "a" * 64
        + '"\n'
    )
    token = "cli-fixture-secret"
    monkeypatch.setenv("GH_TOKEN", token)
    real_run = subprocess.run
    calls = []

    def run(command, **kwargs):
        calls.append(list(command) if not isinstance(command, str) else command)
        if Path(command[0]).stem == "gh":
            if command[1:3] == ["auth", "token"]:
                return subprocess.CompletedProcess(command, 0, token, "")
            assert command[1] == "api"
            return subprocess.CompletedProcess(
                command,
                0,
                "import json\nprint(json.dumps("
                "{'schema': 1, 'restored': [], 'misses': []}))\n",
                "",
            )
        return real_run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    return calls, token


@pytest.mark.req("SP-ASHIBA-009")
@pytest.mark.req("SP-ASHIBA-012")
@pytest.mark.req("SP-ASHIBA-033")
@pytest.mark.parametrize("tool", ["cmake", "ninja"])
def test_release_fetch_reports_missing_tools_and_keeps_restore_report(
    project, binary_source, capsys, tool
):
    """The command stops release fetch with a correction before installation."""
    calls, _ = binary_source
    folder = project / tool
    folder.mkdir()
    (folder / "conanfile.py").write_text(
        "from conan import ConanFile\nclass Tool(ConanFile):\n"
        f"    name = {tool!r}\n    version = '1.0'\n"
        "    package_type = 'application'\n"
    )
    consumer = project / "conanfile.py"
    consumer.write_text(consumer.read_text() + f"    tool_requires = '{tool}/1.0'\n")
    environment = {**os.environ, "CONAN_HOME": str(project / "file-home")}
    for arguments in (
        ["export", str(folder)],
        [
            "lock",
            "create",
            str(consumer),
            "--no-remote",
            "-pr:h",
            str(project / "file-host"),
            "-pr:b",
            str(project / "file-build"),
            "--lockfile-out",
            str(project / "conan.lock"),
        ],
    ):
        subprocess.run(
            [
                "conan",
                *arguments,
                "-cc",
                f"core.cache:storage_path={project / 'file-packages'}",
            ],
            env=environment,
            capture_output=True,
            text=True,
            check=True,
        )
    assert (
        cli.main(["prepare", str(project), "--mode", "release", "--stage", "fetch"])
        == 1
    )
    captured = capsys.readouterr()
    assert "check build tool binaries" in captured.err
    assert tool in captured.err
    assert "ashiba prepare" in captured.err
    assert json.loads((project / "file-out" / "restore.json").read_text()) == {
        "schema": 1,
        "restored": [],
        "misses": [],
    }
    assert not conan_calls(calls, ["install"])


@pytest.mark.req("SP-ASHIBA-033")
@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.parametrize("stage", ["recipes", "fetch", "install", "all"])
def test_stage_argument_selects_recipe_restore_and_install_stopping_points(
    project, stage, binary_source, monkeypatch, capsys
):
    """A requested stage overrides the environment and stops at its boundary."""
    calls, token = binary_source
    monkeypatch.setenv("ASHIBA_STAGE", "all" if stage != "all" else "recipes")
    monkeypatch.setenv("ASHIBA_BASELINE", "env-baseline.json")
    assert (
        cli.main(
            [
                "prepare",
                str(project),
                "--stage",
                stage,
                "--baseline",
                "arg-baseline.json",
            ]
        )
        == 0
    )
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert bool(conan_calls(calls, ["install"])) == (stage in ("install", "all"))
    restores = [c for c in calls if isinstance(c, list) and c[2:3] == ["restore"]]
    assert bool(restores) == (stage in ("fetch", "all"))
    assert bool(report["toolchain"]) == (stage in ("install", "all"))
    assert bool(report["restore_report"]) == (stage in ("fetch", "all"))
    if restores:
        (restore,) = restores
        assert restore[restore.index("--baseline") + 1] == str(
            project / "arg-baseline.json"
        )
    assert token not in captured.out + captured.err
    assert "environment" not in report


@pytest.mark.req("SP-ASHIBA-002")
@pytest.mark.req("SP-ASHIBA-010")
@pytest.mark.req("SP-ASHIBA-011")
def test_result_points_to_an_activation_script_that_applies_real_build_environment(
    project, capsys, monkeypatch
):
    """A shell can apply Conan's generated tool environment without an env dump."""
    tool = project / "tool"
    tool.mkdir()
    (tool / "conanfile.py").write_text(
        "from conan import ConanFile\nclass Tool(ConanFile):\n"
        "    name = 'cli-helper'\n    version = '1.0'\n"
        "    package_type = 'application'\n"
        "    def package_info(self):\n"
        "        self.buildenv_info.define('ASHIBA_CLI_TOOL', 'from-conan')\n"
    )
    subprocess.run(
        [
            "conan",
            "create",
            str(tool),
            "-pr:h",
            str(project / "file-host"),
            "-pr:b",
            str(project / "file-build"),
            "--no-remote",
        ],
        env={**os.environ, "CONAN_HOME": str(project / "file-home")},
        check=True,
        capture_output=True,
        text=True,
    )
    consumer = project / "conanfile.py"
    consumer.write_text(consumer.read_text() + "    tool_requires = 'cli-helper/1.0'\n")
    subprocess.run(
        [
            "conan",
            "lock",
            "create",
            str(consumer),
            "-pr:h",
            str(project / "file-host"),
            "-pr:b",
            str(project / "file-build"),
            "--no-remote",
            "--lockfile-out",
            str(project / "conan.lock"),
        ],
        env={**os.environ, "CONAN_HOME": str(project / "file-home")},
        check=True,
        capture_output=True,
        text=True,
    )
    monkeypatch.setenv("GH_TOKEN", "fixture-token-that-must-not-be-printed")
    assert (
        cli.main(
            [
                "prepare",
                str(project),
                "--stage",
                "install",
                "--package-storage",
                str(project / "file-home" / "p"),
            ]
        )
        == 0
    )
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    script = report["activation"]["sh"]
    assert Path(script).is_file()
    activated = subprocess.run(
        [
            "/bin/sh",
            "-c",
            '. "$1" >/dev/null && printf %s "$ASHIBA_CLI_TOOL"',
            "ashiba-cli-test",
            script,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert activated.stdout == "from-conan"
    assert "ASHIBA_CLI_TOOL" not in os.environ
    assert "fixture-token-that-must-not-be-printed" not in captured.out + captured.err
    assert "environment" not in report
    assert Path(report["toolchain"]).is_file()


@pytest.mark.req("SP-ASHIBA-002")
def test_windows_result_names_the_aggregate_batch_script(tmp_path):
    """Windows users receive the aggregate conanbuild.bat including MSVC."""
    toolchain = tmp_path / "conan_toolchain.cmake"
    toolchain.touch()
    batch = tmp_path / "conanbuild.bat"
    batch.write_text("@echo off\n")
    result = PreparationResult(
        tmp_path,
        toolchain,
        {"GH_TOKEN": "must-not-serialize"},
        tmp_path / "home",
        tmp_path / "packages",
    )
    report = cli._result_document(result)
    assert report["activation"] == {"cmd": str(batch)}
    assert "must-not-serialize" not in json.dumps(report)


@pytest.mark.req("SP-ASHIBA-012")
@pytest.mark.req("SP-ASHIBA-010")
@pytest.mark.parametrize("failure", ["version", "install"])
def test_external_failure_shows_operation_and_next_action_without_raw_output(
    project, failure, monkeypatch, capsys
):
    """External failure output and credentials never enter the CLI diagnostic."""
    real_run = subprocess.run

    def run(command, **kwargs):
        target = ["--version"] if failure == "version" else ["install"]
        if command[1:2] == target:
            return subprocess.CompletedProcess(
                command, 1, "RAW_STDOUT fixture-token", "RAW_STDERR fixture-token"
            )
        return real_run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    assert cli.main(["prepare", str(project), "--stage", "install"]) == 1
    captured = capsys.readouterr()
    operation = (
        "check Conan version" if failure == "version" else "install dependencies"
    )
    assert operation in captured.err
    assert "Next:" in captured.err
    next_action = (
        "uv tool install conan==2.34.0" if failure == "version" else "ashiba prepare"
    )
    assert next_action in captured.err
    assert not captured.out
    assert all(s not in captured.err for s in ["RAW_", "fixture-token", "Traceback"])


@pytest.mark.req("SP-ASHIBA-012")
@pytest.mark.req("SP-ASHIBA-014")
def test_missing_settings_stop_before_conan_with_a_correction(
    tmp_path, processes, capsys
):
    """Missing input files produce an actionable settings error without a traceback."""
    assert cli.main(["prepare", str(tmp_path)]) == 1
    assert not processes
    captured = capsys.readouterr()
    assert "read settings" in captured.err
    assert "ashiba.toml" in captured.err
    assert "Next:" in captured.err
    assert "Traceback" not in captured.err


@pytest.mark.req("SP-ASHIBA-002")
def test_installed_command_entry_point_and_module_exit_codes(project):
    """The package script points to main and a process returns its failure code."""
    root = Path(__file__).resolve().parents[1]
    document = tomllib.loads((root / "pyproject.toml").read_text())
    assert document["project"]["scripts"] == {"ashiba": "ashiba.cli:main"}
    result = subprocess.run(
        [sys.executable, "-m", "ashiba.cli", "prepare", str(project / "missing")],
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 1
    assert "read settings" in result.stderr
    assert "Next:" in result.stderr
    assert "Traceback" not in result.stderr
