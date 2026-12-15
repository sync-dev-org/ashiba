"""Prepare a native consumer through the command and the real Conan CLI."""

import json
import os
import platform
import subprocess
import sys
import tomllib
from importlib.metadata import version
from pathlib import Path

import pytest

from ashiba import cli
from ashiba.preparation import PreparationResult, prepare


@pytest.fixture
def project(tmp_path, monkeypatch, write_profile):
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
    for source in ("file", "env", "arg"):
        for role in ("host", "build"):
            write_profile(
                root / f"{source}-{role}",
                settings={"compiler.cppstd": "17", "build_type": "Release"},
            )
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


@pytest.mark.req("SP-ASHIBA-055")
def test_command_reports_the_home_mismatch_before_configuring_cache(
    project, tmp_path, monkeypatch, processes, capsys
):
    """Command preparation stops when the working directory selects another home."""
    actual = tmp_path / "other home"
    (project / ".conanrc").write_text(
        f"conan_home={actual.as_posix()}\n", encoding="utf-8"
    )
    monkeypatch.chdir(project)

    assert cli.main(["prepare"]) == 1

    captured = capsys.readouterr()
    assert "check Conan home" in captured.err
    assert str(project / "file-home") in captured.err
    assert str(actual) in captured.err
    assert [call[1:] for call in processes] == [["--version"], ["config", "home"]]
    assert not (project / "file-out").exists()


@pytest.mark.req("SP-ASHIBA-033")
@pytest.mark.req("SP-ASHIBA-062")
def test_command_stages_keep_the_storage_for_the_same_conan_home(
    project, monkeypatch, capsys
):
    """Both stages use the cache selected by the original CONAN_HOME spelling."""
    monkeypatch.chdir(project)
    home = project / "home"
    home.mkdir()
    monkeypatch.setenv("CONAN_HOME", f"{home}{os.sep}")
    configuration = project / "ashiba.toml"
    original = configuration.read_text(encoding="utf-8")
    configuration.write_text(
        original.replace('conan-home = "file-home"\n', "").replace(
            'package-storage = "file-packages"\n', ""
        ),
        encoding="utf-8",
    )
    template = "core.cache:storage_path={{ conan_home_folder }}-packages\n"
    conf = home / "global.conf"
    conf.write_text(template, encoding="utf-8")

    for stage in ("fetch", "install"):
        assert cli.main(["prepare", "--offline", "--stage", stage]) == 0
        report = json.loads(capsys.readouterr().out)
        assert Path(report["package_storage"]) == (home / "-packages").resolve()
        assert report["conan_home"] == str(home)
    assert conf.read_text(encoding="utf-8") == template


@pytest.mark.req("SP-ASHIBA-050")
@pytest.mark.parametrize("generator", [None, "Ninja Multi-Config"])
def test_command_preserves_the_msvc_consumers_generator(project, generator, capsys):
    """Command preparation preserves MSVC's default and explicit profile generators."""
    (project / "file-host").write_text(
        "[settings]\nos=Windows\narch=x86_64\ncompiler=msvc\n"
        "compiler.version=194\ncompiler.runtime=dynamic\n"
        "compiler.runtime_type=Release\ncompiler.cppstd=17\nbuild_type=Release\n"
        + (
            f"[conf]\ntools.cmake.cmaketoolchain:generator={generator}\n"
            if generator
            else ""
        )
    )
    assert cli.main(["prepare", str(project), "--stage", "all", "--offline"]) == 0
    result = json.loads(capsys.readouterr().out)
    toolchain = Path(result["toolchain"])
    presets = json.loads((toolchain.parent / "CMakePresets.json").read_text())[
        "configurePresets"
    ]
    assert {preset["generator"] for preset in presets} == {
        generator or "Visual Studio 17 2022"
    }
    if generator is None:
        assert 'set(CMAKE_GENERATOR_PLATFORM "x64"' in toolchain.read_text()


@pytest.mark.req("SP-ASHIBA-038")
@pytest.mark.parametrize("stage", ["recipes", "fetch", "install", "all"])
def test_command_reports_install_graph_and_built_packages(
    project, stage, monkeypatch, capsys, run_conan
):
    """JSON reports the saved graph and full source-built references after install."""
    folder = project / "dependency"
    folder.mkdir()
    (folder / "conanfile.py").write_text(
        "from conan import ConanFile\nclass Package(ConanFile):\n"
        "    name = 'dependency'\n    version = '1.0'\n"
        "    package_type = 'application'\n"
    )
    environment = {**os.environ, "CONAN_HOME": str(project / "file-home")}
    exported = run_conan(
        [
            "conan",
            "export",
            str(folder),
            "--format=json",
            "-cc",
            f"core.cache:storage_path={project / 'file-packages'}",
        ],
        env=environment,
        capture_output=True,
        text=True,
        check=True,
    )
    reference = json.loads(exported.stdout)["reference"]
    (project / "conan.lock").write_text(
        json.dumps({"version": "0.5", "requires": [reference], "build_requires": []})
    )
    consumer = project / "conanfile.py"
    consumer.write_text(consumer.read_text() + "    requires = 'dependency/1.0'\n")
    monkeypatch.setenv("GH_TOKEN", "fixture-token-must-not-appear")
    assert cli.main(["prepare", str(project), "--stage", stage]) == 0
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    if stage in ("install", "all"):
        graph = project / "file-out" / "install-graph.json"
        assert report["install_graph"] == str(graph)
        nodes = json.loads(graph.read_text())["graph"]["nodes"].values()
        (built,) = [node for node in nodes if node["name"] == "dependency"]
        assert report["built_packages"] == [reference + ":" + built["package_id"]]
    else:
        assert report["install_graph"] is None
        assert report["built_packages"] == []
    assert "fixture-token-must-not-appear" not in captured.out + captured.err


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
    assert f"--profile:host={project / f'{source}-host'}" in install
    assert f"--profile:build={project / f'{source}-build'}" in install
    assert (
        str(project / f"{source}-packages")
        in (project / f"{source}-home" / "global.conf").read_text()
    )


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.req("SP-ASHIBA-042")
@pytest.mark.parametrize(
    "python_project", [True, False], ids=["pyproject", "standalone"]
)
@pytest.mark.parametrize("source", ["file", "env", "arg"])
def test_prepare_installs_with_the_host_profile_when_build_profile_is_omitted(
    project, monkeypatch, processes, capsys, python_project, source
):
    """Real Conan install receives the selected host profile for both contexts."""
    config = project / "ashiba.toml"
    contents = config.read_text().replace('build-profile = "./file-build"\n', "")
    if python_project:
        config.unlink()
        config = project / "pyproject.toml"
        contents = (
            '[build-system]\nrequires = ["conan==2.34.0"]\n[tool.ashiba]\n'
            + contents.replace('conan-version = "2.34.0"\n', "")
        )
    config.write_text(contents)
    arguments = ["prepare", str(project), "--stage", "install"]
    if source != "file":
        monkeypatch.setenv("ASHIBA_HOST_PROFILE", "./env-host")
    if source == "arg":
        arguments += ["--host-profile", "./arg-host"]
    assert cli.main(arguments) == 0
    assert json.loads(capsys.readouterr().out)["toolchain"]
    (install,) = conan_calls(processes, ["install"])
    for role in ("host", "build"):
        assert f"--profile:{role}={project / f'{source}-host'}" in install


@pytest.mark.req("SP-ASHIBA-053")
@pytest.mark.req("SP-ASHIBA-014")
def test_prepare_requires_the_declared_profile_argument(project, processes, capsys):
    """A missing profile supplied by argument stops before any Conan process."""
    bundled = project / "profiles/host"
    bundled.parent.mkdir()
    bundled.write_bytes((project / "file-host").read_bytes())

    assert (
        cli.main(["prepare", str(project), "--host-profile", "../profiles/host"]) == 1
    )
    error = capsys.readouterr().err
    assert "host-profile" in error
    assert str(project.parent / "profiles/host") in error
    assert "provide the file at the declared path" in error
    assert not processes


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
    assert ("--build=missing" in install) == (mode != "offline")


@pytest.mark.req("SP-ASHIBA-009")
@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.parametrize("remote", [False, True])
def test_remote_binary_switch_can_override_both_boolean_values(
    project, remote, monkeypatch, capsys, run_conan
):
    """Either switch changes a remote that already has the environment's policy."""
    environment = {**os.environ, "CONAN_HOME": str(project / "file-home")}

    def conan_remote(*arguments):
        return run_conan(
            ["conan", "remote", *arguments],
            env=environment,
            capture_output=True,
            text=True,
            check=True,
        ).stdout

    conan_remote("update", f"--recipes-only={remote}", "conancenter")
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
    (conancenter,) = json.loads(conan_remote("list", "--format=json"))
    assert conancenter["name"] == "conancenter"
    assert conancenter["recipes_only"] is not remote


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
    project, binary_source, capsys, tool, run_conan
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
        run_conan(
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
    project, capsys, monkeypatch, run_conan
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
    run_conan(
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
    run_conan(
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
    script = report["activation"]["cmd" if os.name == "nt" else "sh"]
    assert Path(script).is_file()
    command = (
        f'call "{script}" >nul && "{sys.executable}" -c '
        "\"import os, sys; sys.stdout.write(os.environ['ASHIBA_CLI_TOOL'])\""
        if os.name == "nt"
        else [
            "/bin/sh",
            "-c",
            '. "$1" >/dev/null && printf %s "$ASHIBA_CLI_TOOL"',
            "ashiba-cli-test",
            script,
        ]
    )
    options = {"shell": True} if os.name == "nt" else {}
    activated = subprocess.run(
        command,
        capture_output=True,
        text=True,
        check=True,
        **options,
    )
    assert activated.stdout == "from-conan"
    assert "ASHIBA_CLI_TOOL" not in os.environ
    assert "fixture-token-that-must-not-be-printed" not in captured.out + captured.err
    assert "environment" not in report
    assert Path(report["toolchain"]).is_file()


@pytest.mark.req("SP-ASHIBA-002")
@pytest.mark.req("SP-ASHIBA-041")
def test_windows_result_names_the_aggregate_batch_script(tmp_path):
    """Windows users receive the build and run aggregate batch paths."""
    toolchain = tmp_path / "conan_toolchain.cmake"
    toolchain.touch()
    batch = tmp_path / "conanbuild.bat"
    batch.write_text("@echo off\n")
    run_batch = tmp_path / "conanrun.bat"
    run_batch.write_text("@echo off\n")
    result = PreparationResult(
        tmp_path,
        toolchain,
        {"GH_TOKEN": "must-not-serialize"},
        tmp_path / "home",
        tmp_path / "packages",
    )
    report = cli._result_document(result)
    assert report["activation"] == {"cmd": str(batch), "run_cmd": str(run_batch)}
    assert "must-not-serialize" not in json.dumps(report)


@pytest.mark.req("SP-ASHIBA-041")
@pytest.mark.parametrize("stage", ["recipes", "fetch", "all"])
@pytest.mark.parametrize("run_scripts", [False, True])
def test_command_reports_only_generated_build_and_run_activation_paths(
    project, capsys, stage, run_scripts
):
    """Full preparation reports run scripts when enabled; earlier stages omit them."""
    consumer = project / "conanfile.py"
    consumer.write_text(
        consumer.read_text()
        + "    def generate(self):\n"
        + f"        self.virtualrunenv = {run_scripts!r}\n"
    )
    assert cli.main(["prepare", str(project), "--stage", stage]) == 0
    report = json.loads(capsys.readouterr().out)
    activation = report["activation"]
    if stage != "all":
        assert activation == {}
        return
    directory = Path(report["toolchain"]).parent
    key, suffix = ("cmd", "bat") if os.name == "nt" else ("sh", "sh")
    assert activation[key] == str(directory / f"conanbuild.{suffix}")
    if run_scripts:
        assert activation[f"run_{key}"] == str(directory / f"conanrun.{suffix}")
        assert Path(activation[f"run_{key}"]).is_file()
    else:
        assert not any(key.startswith("run_") for key in activation)
        assert not (directory / f"conanrun.{suffix}").exists()


@pytest.mark.req("SP-ASHIBA-040")
@pytest.mark.req("SP-ASHIBA-012")
@pytest.mark.parametrize(
    ("mode", "operation", "filename"),
    [
        ("offline", "install dependencies", "install-dependencies.log"),
        ("development", "check build tool binaries", "check-build-tool-binaries.log"),
    ],
)
def test_failed_resolution_records_the_missing_reference_and_reports_the_log(
    project, mode, operation, filename, capsys, run_conan
):
    """A real Conan failure leaves its missing reference in the reported log."""
    reference = "unavailable-fixture/999.0"
    consumer = project / "conanfile.py"
    consumer.write_text(consumer.read_text() + f"    requires = {reference!r}\n")
    (project / "conan.lock").write_text(
        json.dumps({"version": "0.5", "requires": [reference + "#" + "0" * 32]})
    )
    if mode == "development":
        index = project / "empty-index"
        (index / "recipes").mkdir(parents=True)
        run_conan(
            ["conan", "remote", "add", "--force", "conancenter", str(index)],
            env={**os.environ, "CONAN_HOME": str(project / "file-home")},
            capture_output=True,
            text=True,
            check=True,
        )
    assert (
        cli.main(["prepare", str(project), "--stage", "install", "--mode", mode]) == 1
    )
    captured = capsys.readouterr()
    log = project / "file-out" / "logs" / filename
    assert operation in captured.err
    assert str(log) in captured.err
    assert "ashiba prepare" in captured.err
    assert not captured.out
    diagnostic = log.read_text(encoding="utf-8")
    assert "ERROR" in diagnostic and reference in diagnostic
    assert not list((project / "file-out").rglob("conan_toolchain.cmake"))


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
@pytest.mark.req("SP-ASHIBA-043")
def test_unusable_storage_in_the_selected_home_reports_the_setting_to_repair(
    project, capsys
):
    """A home naming unusable storage is preserved and its repair is shown first."""
    # A file as the parent makes the configured directory unusable on every OS.
    blocked = project / "blocked storage"
    blocked.write_text("not a directory")
    conf = project / "file-home" / "global.conf"
    conf.parent.mkdir()
    conf.write_text(f"core.cache:storage_path={blocked / 'packages'}\n")
    os.utime(conf, ns=(1_600_000_000_000_000_000,) * 2)
    before = conf.read_bytes(), conf.stat().st_mtime_ns
    assert cli.main(["prepare", str(project)]) == 1
    assert (conf.read_bytes(), conf.stat().st_mtime_ns) == before
    captured = capsys.readouterr()
    assert not captured.out
    _, next_action = captured.err.split("Next:")
    repair, install = next_action.split("uv tool install conan==2.34.0")
    assert str(conf) in repair
    assert "core.cache:storage_path" in repair
    assert "correct" in repair and "remove" in repair
    assert "another Conan home" in repair
    assert not install.strip()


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


@pytest.mark.req("SP-ASHIBA-045")
def test_version_prints_one_line_without_settings_or_conan(
    tmp_path, processes, monkeypatch, capsys
):
    """The installed version is one stdout line, even in a narrow terminal."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COLUMNS", "12")
    with pytest.raises(SystemExit) as caught:
        cli.main(["--version"])
    assert caught.value.code == 0
    captured = capsys.readouterr()
    assert captured.out == f"ashiba {version('ashiba')}\n"
    assert captured.err == ""
    assert not processes
    assert not list(tmp_path.iterdir())


@pytest.mark.req("SP-ASHIBA-002")
def test_prepare_succeeds_without_installed_package_metadata(project):
    """Preparation runs from a source tree that has no distribution metadata."""
    source = Path(__file__).resolve().parents[1] / "src"
    # -S leaves out site-packages, where the installed metadata is stored.
    script = (
        "import sys; from importlib.metadata import distributions; "
        f"sys.path.insert(0, {str(source)!r}); "
        "assert not list(distributions(name='ashiba')); "
        "from ashiba.cli import main; raise SystemExit(main(sys.argv[1:]))"
    )
    result = subprocess.run(
        [sys.executable, "-S", "-c", script, "prepare", str(project)],
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["output"] == str(project / "file-out")


@pytest.mark.req("SP-ASHIBA-002")
@pytest.mark.parametrize(
    "arguments",
    [[], ["--unknown-value"], ["unknown-value"], ["--version=unknown-value"]],
    ids=["missing-command", "option", "command", "version-value"],
)
def test_invalid_top_level_arguments_show_the_next_action(arguments, processes, capsys):
    """Argument errors exit with 2 and do not repeat the given values."""
    with pytest.raises(SystemExit) as caught:
        cli.main(arguments)
    assert caught.value.code == 2
    assert not processes
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "parse arguments" in captured.err
    assert "Next: run ashiba prepare --help" in captured.err
    assert "unknown-value" not in captured.err


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.req("SP-ASHIBA-060")
@pytest.mark.parametrize(
    "flag", ["--host-profile-overlays", "--build-profile-overlays"]
)
def test_prepare_does_not_accept_profile_overlays_as_arguments(flag, processes, capsys):
    """The command rejects the Python-only profile overlay flags before Conan."""
    with pytest.raises(SystemExit) as caught:
        cli.main(["prepare", flag, "common"])
    assert caught.value.code == 2
    assert "parse arguments" in capsys.readouterr().err
    assert not processes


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


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.parametrize(
    "python_project", [True, False], ids=["pyproject", "standalone"]
)
@pytest.mark.parametrize(
    "purpose", [None, "wheel", "test"], ids=["default-cpp", "wheel", "test"]
)
def test_command_selects_the_platform_row_for_each_purpose(
    project, monkeypatch, processes, capsys, python_project, purpose, host_executables
):
    """Default C++ and explicit wheel/test purposes install with their own profiles."""
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    config = project / "ashiba.toml"
    contents = config.read_text()
    prefix = "tool.ashiba." if python_project else ""
    if python_project:
        config.unlink()
        config = project / "pyproject.toml"
        contents = (
            '[build-system]\nrequires = ["conan==2.34.0"]\n[tool.ashiba]\n'
            + contents.replace('conan-version = "2.34.0"\n', "")
        )
    contents += f"[{prefix}platforms.linux-x86_64]\n"
    for name in ("cpp", "wheel", "test"):
        for role in ("host", "build"):
            (project / f"{name}-{role}").write_bytes(
                (project / f"file-{role}").read_bytes()
            )
        contents += (
            f"[{prefix}purposes.{name}.platforms.linux-x86_64]\n"
            f'host-profile = "./{name}-host"\nbuild-profile = "./{name}-build"\n'
            f'output = "{name}-out"\nstage = "install"\n'
        )
    config.write_text(contents)
    arguments = ["prepare", str(project)]
    if purpose:
        arguments += ["--purpose", purpose]
    assert cli.main(arguments) == 0
    selected = purpose or "cpp"
    assert json.loads(capsys.readouterr().out)["output"] == str(
        project / f"{selected}-out"
    )
    (install,) = conan_calls(processes, ["install"])
    for role in ("host", "build"):
        assert f"--profile:{role}={project / f'{selected}-{role}'}" in install
