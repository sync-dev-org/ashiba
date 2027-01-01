"""Consumer wrappers prepare native dependencies once before the wheel backend."""

import email
import errno
import hashlib
import importlib.util
import io
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.metadata import version
from pathlib import Path
from threading import Thread

import pytest
from packaging.version import Version
from scikit_build_core import build as delegate

from ashiba import build, cli
from ashiba.errors import AshibaError
from ashiba.gateway import checked_conan


def assert_environment_restored(previous):
    """Report only variable names if environment restoration differs."""
    changed = sorted(
        name
        for name in os.environ.keys() | previous.keys()
        if os.environ.get(name) != previous.get(name)
    )
    assert changed == []


@pytest.fixture(autouse=True)
def sdist_temp(tmp_path, monkeypatch):
    """Keep each hook's retained failure logs in the test's temporary directory."""
    root = tmp_path / "t"
    root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    return root


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["conan==2.34.0"]\nbuild-backend = "backend"\n'
        'backend-path = ["_build"]\n'
        '[project]\nname = "tiny-consumer"\nversion = "1.0"\n'
        "[tool.scikit-build]\nwheel.packages = []\nsdist.include = "
        '["CMakeLists.txt", "tiny.cpp", "conanfile.py", "conan.lock", '
        '"profile", "_build/backend.py"]\n'
        '[tool.ashiba]\nconsumer = "conanfile.py"\nlockfile = "conan.lock"\n'
        'host-profile = "./profile"\nbuild-profile = "./profile"\n'
        f"output = {json.dumps(str(tmp_path / 'output'))}\n"
    )
    (root / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.20)\n"
        "project(tiny LANGUAGES CXX)\n"
        'if(NOT "$ENV{ASHIBA_FIXTURE_ENV}" STREQUAL "from-conan")\n'
        '  message(FATAL_ERROR "missing Conan environment")\nendif()\n'
        "add_library(tiny SHARED tiny.cpp)\n"
        "install(TARGETS tiny LIBRARY DESTINATION tiny RUNTIME DESTINATION tiny)\n"
    )
    (root / "tiny.cpp").write_text('extern "C" int tiny() { return 42; }\n')
    wrapper = root / "_build"
    wrapper.mkdir()
    (wrapper / "backend.py").write_text("from ashiba.build import *\n")
    monkeypatch.chdir(root)
    monkeypatch.delenv("CONAN_HOME", raising=False)
    return root


def observe_processes(monkeypatch, *, export_homes=None, restore_homes=None):
    """Retain command arguments, excluding environment mappings and secret values."""
    real_run = subprocess.run
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        if export_homes is not None and command[1:2] == ["export"]:
            assert "--no-remote" in command
            export_homes.append(Path(kwargs["env"]["CONAN_HOME"]))
        if restore_homes is not None and command[1:3] == ["cache", "restore"]:
            restore_homes.append(Path(kwargs["env"]["CONAN_HOME"]))
        return real_run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    return calls


@pytest.fixture
def conan_home_settings(project):
    """Load settings for a wrapper that does not need to prepare a graph."""
    for name in ("conanfile.py", "conan.lock", "profile"):
        (project / name).touch()
    return build.load_settings(project, environ={})


@pytest.mark.req("SP-ASHIBA-011")
@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.req("SP-ASHIBA-017")
@pytest.mark.req("SP-ASHIBA-056")
@pytest.mark.parametrize("source", ["setting", "ashiba-env", "conan-env", "default"])
def test_wrapper_checks_the_home_with_the_preparations_cli_environment_and_cwd(
    conan_home_settings, project, tmp_path, monkeypatch, source
):
    """Only the pinned CLI's version and home probes run before preparation."""
    settings = conan_home_settings
    caller_path = os.pathsep.join((str(tmp_path / "first on PATH"), os.environ["PATH"]))
    conan = shutil.which("conan", path=caller_path)
    assert conan is not None
    ignored = (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_COMMON_DIR",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_CEILING_DIRECTORIES",
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "GH_ENTERPRISE_TOKEN",
        "GITHUB_ENTERPRISE_TOKEN",
    )
    environ = {name: "fixture" for name in ignored}
    environ.update(
        (name, os.environ[name])
        for name in ("SYSTEMROOT", "WINDIR")
        if name in os.environ
    )
    environ["PATH"] = caller_path
    chosen = tmp_path / "wrapper home"
    if source != "default":
        environ["CONAN_HOME"] = str(chosen)
    if source in ("setting", "ashiba-env"):
        environ["CONAN_HOME"] = str(tmp_path / "lower priority home")
        chosen = tmp_path / "higher priority home"
        if source == "setting":
            settings = replace(settings, conan_home=chosen)
        else:
            environ["ASHIBA_CONAN_HOME"] = str(chosen)
            settings = build.load_settings(project, environ=environ)
    if source == "default":
        chosen = settings.output / "home"
    before = dict(environ)
    caller = dict(os.environ)
    expected_path = caller_path
    if os.name == "nt":
        expected_path = os.pathsep.join((str(Path(sys.executable).parent), caller_path))
    calls = []
    real_run = subprocess.run

    def run(command, **kwargs):
        child = kwargs["env"]
        assert not child.keys() & set(ignored)
        assert child["CONAN_HOME"] == str(chosen)
        assert child["PATH"] == expected_path
        assert Path(kwargs.get("cwd") or Path.cwd()) == project
        calls.append((command, dict(child)))
        return real_run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)

    assert build.check_conan_home(settings, environ=environ) == chosen
    assert [command for command, _ in calls] == [
        [conan, "--version"],
        [conan, "config", "home"],
    ]
    assert calls[0][1] == calls[1][1]
    assert (chosen / "global.conf").is_file()
    assert not (settings.output / "packages").exists()
    assert environ == before
    assert_environment_restored(caller)


@pytest.mark.req("SP-ASHIBA-056")
@pytest.mark.req("SP-ASHIBA-062")
def test_wrapper_reuses_configured_conan_home_for_preparation_and_extraction(
    conan_home_settings, tmp_path, monkeypatch
):
    """A wrapper's home lookup, preparation and extraction use the same Conan home."""
    home = tmp_path / "wrapper cache"
    selected = f"{home}/"
    environment = {
        name: os.environ[name]
        for name in ("PATH", "SYSTEMROOT", "WINDIR")
        if name in os.environ
    }
    environment["ASHIBA_CONAN_HOME"] = selected
    settings = build.load_settings(conan_home_settings.config_file, environ=environment)
    settings = replace(settings, mode="offline", stage="recipes")
    archive = tmp_path / "recipe.tar.gz"
    recipe = b"from conan import ConanFile\n"
    with tarfile.open(archive, "w:gz") as package:
        entry = tarfile.TarInfo("recipes/sdk/conanfile.py")
        entry.size = len(recipe)
        package.addfile(entry, io.BytesIO(recipe))
    calls = []
    real_run = subprocess.run

    def run(command, **kwargs):
        if not isinstance(command, str) and Path(command[0]).stem == "conan":
            calls.append((command[1:], kwargs["env"]["CONAN_HOME"]))
        return real_run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)

    assert build.check_conan_home(settings, environ=environment) == home
    assert calls == [(["--version"], selected), (["config", "home"], selected)]

    calls.clear()
    result = build.prepare(settings, environ=environment)
    assert result.conan_home == home
    assert calls and {value for _, value in calls} == {selected}

    calls.clear()
    destination = build.extract_recipe_archive(
        archive,
        hashlib.sha256(archive.read_bytes()).hexdigest(),
        tmp_path / "extracted",
        conan_version=settings.conan_version,
        environ=result.environment,
    )
    assert (destination / "recipes" / "sdk" / "conanfile.py").read_bytes() == recipe
    assert calls == [(["--version"], selected)]

    calls.clear()
    new_home = tmp_path / "replacement cache"
    assert build.check_conan_home(replace(settings, conan_home=new_home)) == new_home
    assert {value for _, value in calls} == {str(new_home)}


@pytest.mark.req("SP-ASHIBA-056")
def test_wrapper_stops_when_cwd_selects_a_different_home(
    conan_home_settings, project, tmp_path, monkeypatch
):
    """An ancestor of the working directory can override the wrapper's home."""
    chosen = tmp_path / "selected home"
    actual = tmp_path / "effective home"
    (tmp_path / ".conanrc").write_text(
        f"conan_home={actual.as_posix()}\n", encoding="utf-8"
    )
    calls = observe_processes(monkeypatch)

    with pytest.raises(AshibaError) as caught:
        build.check_conan_home(replace(conan_home_settings, conan_home=chosen))

    assert caught.value.operation == "check Conan home"
    assert str(chosen) in caught.value.reason and str(actual) in caught.value.reason
    assert ".conanrc" in caught.value.next_action
    assert [call[1:] for call in calls] == [["--version"], ["config", "home"]]
    assert Path.cwd() == project


@pytest.mark.req("SP-ASHIBA-007")
@pytest.mark.req("SP-ASHIBA-040")
@pytest.mark.req("SP-ASHIBA-056")
@pytest.mark.parametrize(
    "failure",
    [
        "version",
        "nonzero",
        "timeout",
        "empty",
        "multiple",
        "relative",
        "nul",
        "decoding",
    ],
)
def test_wrapper_stops_without_disclosing_failed_home_probe_output(
    conan_home_settings, tmp_path, monkeypatch, capsys, failure
):
    """An unreadable or invalid result never becomes a verified home or a log."""
    chosen = tmp_path / "selected home"
    settings = replace(conan_home_settings, conan_home=chosen)
    if failure == "version":
        settings = replace(settings, conan_version="9.9.9")
    diagnostic = "fixture private probe diagnostic"
    calls = []
    real_run = subprocess.run

    def run(command, **kwargs):
        calls.append(command[1:])
        if command[1:] != ["config", "home"]:
            return real_run(command, **kwargs)
        if failure == "timeout":
            raise subprocess.TimeoutExpired(
                command, 300, output=diagnostic, stderr=diagnostic
            )
        stdout = {
            "nonzero": f"{chosen}\n",
            "empty": "",
            "multiple": f"{chosen}\n{diagnostic}\n",
            "relative": diagnostic,
            "nul": f"{chosen}\0{diagnostic}",
            "decoding": f"{chosen}\ufffd{diagnostic}",
        }[failure]
        return subprocess.CompletedProcess(
            command, int(failure == "nonzero"), stdout, diagnostic
        )

    monkeypatch.setattr(subprocess, "run", run)

    with pytest.raises(AshibaError) as caught:
        build.check_conan_home(settings)

    if failure == "version":
        assert caught.value.operation == "check Conan version"
        assert calls == [["--version"]]
    else:
        assert caught.value.operation == "check Conan home"
        assert str(chosen) in caught.value.reason
        assert ".conanrc" in caught.value.next_action
        assert calls == [["--version"], ["config", "home"]]
    captured = capsys.readouterr()
    assert diagnostic not in str(caught.value) + captured.out + captured.err
    assert not (settings.output / "logs").exists()


@pytest.mark.req("SP-ASHIBA-015")
@pytest.mark.req("SP-ASHIBA-055")
def test_wheel_stops_for_a_different_conan_home_before_installing(
    conan_home_settings, project, tmp_path, monkeypatch
):
    """The normal wheel hook checks the home before doing dependency work."""
    chosen = tmp_path / "selected home"
    actual = tmp_path / "effective home"
    (project / ".conanrc").write_text(
        f"conan_home={actual.as_posix()}\n", encoding="utf-8"
    )
    settings = replace(conan_home_settings, conan_home=chosen, mode="offline")
    calls = observe_processes(monkeypatch)

    with pytest.raises(AshibaError) as caught:
        build.Backend(settings=settings).build_wheel(tmp_path / "dist")

    assert caught.value.operation == "check Conan home"
    assert [call[1:] for call in calls] == [["--version"], ["config", "home"]]
    assert not (tmp_path / "dist").exists()


@pytest.mark.req("SP-ASHIBA-058")
@pytest.mark.parametrize("value", ["relative-home", ""], ids=["relative", "empty"])
def test_wheel_rejects_invalid_conan_home_before_starting_conan(
    conan_home_settings, project, tmp_path, monkeypatch, value
):
    """A wheel build reports the correction before launching the Conan CLI."""
    monkeypatch.setenv("CONAN_HOME", value)
    calls = observe_processes(monkeypatch)
    settings = replace(conan_home_settings, mode="offline")
    before = set(project.iterdir())

    with pytest.raises(AshibaError) as caught:
        build.Backend(settings=settings).build_wheel(tmp_path / "dist")

    assert calls == []
    assert "CONAN_HOME" in str(caught.value)
    assert "absolute path" in caught.value.next_action
    assert "~" in caught.value.next_action
    assert set(project.iterdir()) == before
    assert not (tmp_path / "dist").exists()


@pytest.mark.req("SP-ASHIBA-055")
@pytest.mark.req("SP-ASHIBA-058")
def test_wheel_rejects_an_unverifiable_configured_home_before_launch(
    conan_home_settings, tmp_path, monkeypatch
):
    """A wheel build reports the selected setting even with a usable CONAN_HOME."""
    chosen = tmp_path / "cache\nname"
    monkeypatch.setenv("CONAN_HOME", str(tmp_path / "other"))
    settings = replace(conan_home_settings, conan_home=chosen, mode="offline")
    calls = observe_processes(monkeypatch)

    with pytest.raises(AshibaError) as caught:
        build.Backend(settings=settings).build_wheel(tmp_path / "dist")

    assert calls == []
    assert not chosen.exists()
    assert "conan-home" in caught.value.next_action
    assert not (tmp_path / "dist").exists()


@pytest.fixture(scope="session")
def native_compiler_paths():
    """Windows native tests require the INCLUDE and LIB inherited from vcvars64."""
    values = {"INCLUDE": "fixture-msvc-include", "LIB": "fixture-msvc-lib"}
    if os.name == "nt":
        inherited = {name: os.environ.get(name) for name in values}
        missing = [name for name, value in inherited.items() if not value]
        if missing:
            pytest.fail(
                "Windows native tests require vcvars64.bat to set "
                + ", ".join(missing),
                pytrace=False,
            )
        values = {
            name: os.pathsep.join([value, inherited[name]])
            for name, value in values.items()
        }
    return values


@pytest.fixture(scope="session")
def native_project_template(
    tmp_path_factory,
    run_conan,
    write_profile,
    python_command,
    native_compiler_paths,
):
    """Package local CMake/Ninja launchers and lock a consumer in a real cache once.

    The template has the test directory's layout: the Conan home, the launcher
    sources, and the profile, recipe and lock in the consumer project.
    """
    root = tmp_path_factory.mktemp("native-project")
    project = root / "project"
    project.mkdir()
    conan = checked_conan(
        "2.34.0",
        root / "output",
        environ={**os.environ, "CONAN_HOME": str(root / "home")},
    )
    profile = project / "profile"
    write_profile(
        profile,
        settings={"compiler.cppstd": "17", "build_type": "Release"},
        extra="[conf]\ntools.build:jobs=1\n",
    )
    for name in ("cmake", "ninja"):
        executable = shutil.which(name)
        assert executable, f"the host needs {name} for the tiny native fixture"
        source = root / (name + "-source")
        source.mkdir()
        launcher = (
            "import subprocess, sys\n"
            f"sys.exit(subprocess.run([{executable!r}, *sys.argv[1:]]).returncode)\n"
        )
        python_command(source / "launchers", name, launcher)
        (source / "conanfile.py").write_text(
            "from conan import ConanFile\nfrom conan.tools.files import copy\n"
            "import os\nclass Tool(ConanFile):\n"
            f'    name = {name!r}\n    version = "1.0"\n'
            '    package_type = "application"\n'
            '    exports_sources = "launchers/*"\n'
            "    def package(self):\n"
            "        launchers = os.path.join(self.source_folder, 'launchers')\n"
            "        copy(self, '*', src=launchers,\n"
            "             dst=os.path.join(self.package_folder, 'bin'))\n"
            "    def package_info(self):\n"
            '        self.buildenv_info.prepend_path("PATH",\n'
            '            os.path.join(self.package_folder, "bin"))\n'
            '        self.buildenv_info.define("ASHIBA_FIXTURE_ENV", "from-conan")\n'
            '        self.buildenv_info.define("INCLUDE",\n'
            f"                                  {native_compiler_paths['INCLUDE']!r})\n"
            '        self.buildenv_info.define("LIB",\n'
            f"                                  {native_compiler_paths['LIB']!r})\n"
        )
        run_conan(
            [
                conan.executable,
                "create",
                str(source),
                "-pr:h",
                str(profile),
                "-pr:b",
                str(profile),
                "--no-remote",
            ],
            env=dict(conan.environment),
            capture_output=True,
            text=True,
            check=True,
        )
    (project / "conanfile.py").write_text(
        "from conan import ConanFile\nclass Consumer(ConanFile):\n"
        '    settings = "os", "arch", "compiler", "build_type"\n'
        '    tool_requires = "cmake/1.0", "ninja/1.0"\n'
        '    generators = "CMakeToolchain", "VirtualBuildEnv"\n'
    )
    run_conan(
        [
            conan.executable,
            "lock",
            "create",
            str(project),
            "-pr:h",
            str(profile),
            "-pr:b",
            str(profile),
            "--no-remote",
            "--lockfile-out",
            str(project / "conan.lock"),
        ],
        env=dict(conan.environment),
        capture_output=True,
        text=True,
        check=True,
    )
    return root


@pytest.fixture
def native_project(native_project_template, project, tmp_path, monkeypatch):
    """Copy the packaged launchers and locked consumer into a test-private cache.

    The Conan cache database stores package folders relative to the cache, so the
    copied home works in the test's directory.
    """
    shutil.copytree(
        native_project_template, tmp_path, symlinks=True, dirs_exist_ok=True
    )
    monkeypatch.setenv("CONAN_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("ASHIBA_PACKAGE_STORAGE", str(tmp_path / "home" / "p"))
    return project


@pytest.fixture
def prepared_tools(project, tmp_path, monkeypatch, python_command):
    """Exercise backend settings with real native tools and a prepared environment."""
    for name in ("conanfile.py", "conan.lock", "profile"):
        (project / name).touch()
    storage = tmp_path / "packages"
    tools = {}
    for name in ("cmake", "ninja"):
        executable = shutil.which(name)
        assert executable, f"the host needs {name} for the native build fixture"
        tools[name] = python_command(
            storage,
            name,
            "import subprocess, sys\n"
            f"sys.exit(subprocess.run([{executable!r}, *sys.argv[1:]]).returncode)\n",
        )
    (tmp_path / "conan_toolchain.cmake").touch()
    (tmp_path / "CMakePresets.json").write_text(
        '{"configurePresets": [{"generator": "Ninja"}]}', encoding="utf-8"
    )

    def prepare(settings, *, toolchain=None):
        assert toolchain is None
        return build.PreparationResult(
            output=tmp_path,
            toolchain=tmp_path / "conan_toolchain.cmake",
            environment={
                **os.environ,
                "PATH": str(storage) + os.pathsep + os.environ["PATH"],
                "ASHIBA_FIXTURE_ENV": "from-conan",
            },
            conan_home=tmp_path / "home",
            package_storage=storage,
        )

    monkeypatch.setattr(build, "prepare", prepare)
    return tools


@pytest.fixture
def msvc_profile(native_project):
    """Generate Windows toolchain inputs without compiling for another test host."""
    profile = native_project / "msvc-profile"
    profile.write_text(
        "[settings]\nos=Windows\narch=x86_64\ncompiler=msvc\n"
        "compiler.version=194\ncompiler.runtime=dynamic\n"
        "compiler.runtime_type=Release\ncompiler.cppstd=17\nbuild_type=Release\n"
    )
    return profile


@pytest.mark.req("SP-ASHIBA-015")
@pytest.mark.parametrize("name", ["wheel", "editable", "sdist"])
@pytest.mark.parametrize("prefix", ["", "skbuild."])
def test_requirements_do_not_prepare_or_request_python_native_tools(
    project,
    monkeypatch,
    name,
    prefix,
):
    """Requirements work with no Conan inputs and cannot request CMake or Ninja."""
    calls = observe_processes(monkeypatch)
    settings = {
        "cmake.version": ">=999",
        "ninja.version": ">=999",
        "wheel.cmake": "true",
        "sdist.cmake": "true",
        "build.requires": ["wrapper-helper>=2"],
    }
    settings = {prefix + key: value for key, value in settings.items()}
    previous = dict(os.environ)
    requirements = getattr(build, "get_requires_for_build_" + name)(settings)
    assert requirements == ["wrapper-helper>=2"]
    assert calls == []
    assert settings[prefix + "wheel.cmake"] == "true"
    assert settings[prefix + "sdist.cmake"] == "true"
    assert_environment_restored(previous)


@pytest.mark.req("SP-ASHIBA-015")
@pytest.mark.req("SP-ASHIBA-011")
@pytest.mark.parametrize("name", ["wheel", "editable", "sdist"])
@pytest.mark.parametrize("variable", ["SKBUILD_WHEEL_CMAKE", "SKBUILD_SDIST_CMAKE"])
def test_requirements_ignore_native_tool_environment_and_restore_caller(
    project, monkeypatch, name, variable
):
    """Caller CMake flags cannot add native tools or change the caller environment."""
    for key in (
        "SKBUILD_WHEEL_CMAKE",
        "SKBUILD_SDIST_CMAKE",
        "CMAKE_EXECUTABLE",
        "CMAKE_MAKE_PROGRAM",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv(variable, "true")
    monkeypatch.setenv("CMAKE_GENERATOR", "Ninja")
    settings = {
        "cmake.version": ">=999",
        "ninja.version": ">=999",
        "build.requires": ["wrapper-helper>=2"],
    }
    previous = dict(os.environ)
    requirements = getattr(build, "get_requires_for_build_" + name)(settings)
    assert_environment_restored(previous)
    assert requirements == ["wrapper-helper>=2"]


@pytest.mark.req("SP-ASHIBA-011")
@pytest.mark.parametrize("name", ["wheel", "editable", "sdist"])
@pytest.mark.parametrize("value", [None, "false", "true"])
def test_requirements_backend_failure_restores_native_tool_environment(
    project, monkeypatch, capsys, name, value
):
    """A real backend failure restores both caller flags, including absent values."""
    for variable in ("SKBUILD_WHEEL_CMAKE", "SKBUILD_SDIST_CMAKE"):
        if value is None:
            monkeypatch.delenv(variable, raising=False)
        else:
            monkeypatch.setenv(variable, value)
    previous = dict(os.environ)
    with pytest.raises((KeyError, SystemExit)) as error:
        getattr(build, "get_requires_for_build_" + name)(
            {"build.requires": ["{fixture_missing_build_requirement}"]}
        )
    assert_environment_restored(previous)
    assert (
        "fixture_missing_build_requirement"
        in str(error.value) + capsys.readouterr().err
    )


@pytest.mark.req("SP-ASHIBA-005")
@pytest.mark.req("SP-ASHIBA-011")
@pytest.mark.req("SP-ASHIBA-015")
@pytest.mark.req("SP-ASHIBA-052")
@pytest.mark.parametrize("hook", ["build_wheel", "build_editable"])
def test_native_build_uses_one_install_and_restores_environment(
    native_project,
    tmp_path,
    monkeypatch,
    hook,
    native_compiler_paths,
):
    """A real Conan environment reaches scikit-build-core and produces a wheel."""
    seen = []
    real_hook = getattr(delegate, hook)

    def check_backend(*args, **kwargs):
        seen.append(os.environ["ASHIBA_FIXTURE_ENV"])
        assert os.environ["INCLUDE"] == native_compiler_paths["INCLUDE"]
        assert os.environ["LIB"] == native_compiler_paths["LIB"]
        assert str(tmp_path / "home" / "p") in os.environ["CMAKE_EXECUTABLE"]
        assert "GIT_DIR" not in os.environ
        return real_hook(*args, **kwargs)

    monkeypatch.setattr(delegate, hook, check_backend)
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "unrelated-git"))
    previous = dict(os.environ)
    calls = observe_processes(monkeypatch)
    directory = tmp_path / (hook + "-native")
    result = getattr(build, hook)(
        str(tmp_path / "dist"),
        {"build-dir": str(directory)},
        None,
    )
    assert seen == ["from-conan"]
    assert sum(isinstance(c, list) and c[1:2] == ["install"] for c in calls) == 1
    assert directory.is_dir()
    cache = (directory / "CMakeCache.txt").read_text(encoding="utf-8")
    ninja = Path(re.search(r"^CMAKE_MAKE_PROGRAM:[^=]+=(.+)$", cache, re.M)[1])
    assert ninja.resolve().is_relative_to(tmp_path / "home" / "p")
    configure = next(
        command
        for command in calls
        if Path(command[0]).stem == "cmake" and str(command[1]).startswith("-S")
    )
    assert Path(configure[0]).resolve().is_relative_to(tmp_path / "home" / "p")
    assert list((tmp_path / "output").rglob("conan_toolchain.cmake"))
    with zipfile.ZipFile(tmp_path / "dist" / result) as wheel:
        assert any(n.endswith("/METADATA") for n in wheel.namelist())
        assert any(n.endswith("/WHEEL") for n in wheel.namelist())
        if hook == "build_wheel":
            # The fixture's shared library uses the running host's suffix.
            suffix = (
                ".dll"
                if os.name == "nt"
                else ".dylib"
                if sys.platform == "darwin"
                else ".so"
            )
            assert any(n.endswith(suffix) for n in wheel.namelist())
    assert_environment_restored(previous)
    assert not (native_project / "CMakeUserPresets.json").exists()


@pytest.mark.req("SP-ASHIBA-052")
@pytest.mark.req("SP-ASHIBA-012")
@pytest.mark.parametrize(
    "hook,source,setting",
    [
        ("build_wheel", "define", "cmake.define"),
        ("build_editable", "alias", "cmake.define"),
        ("build_wheel", "split_arg", "-D"),
        ("build_editable", "env_arg", "CMAKE_ARGS"),
        ("build_wheel", "skbuild_args", "SKBUILD_CMAKE_ARGS"),
        ("build_editable", "skbuild_define", "SKBUILD_CMAKE_DEFINE"),
        ("build_wheel", "project_args", "cmake.args"),
        ("build_editable", "project_env", "CMAKE_ARGS"),
        ("build_wheel", "wrapper", "cmake.define"),
        ("build_editable", "wrapper_typed", "cmake.define.CMAKE_MAKE_PROGRAM:FILEPATH"),
    ],
)
def test_build_rejects_an_effective_ninja_override_before_configure(
    prepared_tools, project, tmp_path, monkeypatch, hook, source, setting
):
    """An effective external Ninja is rejected with the input to correct."""
    outside = shutil.which("ninja")
    define = f"CMAKE_MAKE_PROGRAM={outside}"
    typed = f"CMAKE_MAKE_PROGRAM:FILEPATH={outside}"
    config = {}
    if source == "define":
        config["cmake.define.CMAKE_MAKE_PROGRAM"] = outside
    elif source == "alias":
        config["skbuild.cmake.define.CMAKE_MAKE_PROGRAM"] = outside
    elif source == "split_arg":
        config["cmake.args"] = ["-D", typed]
    elif source == "env_arg":
        monkeypatch.setenv("CMAKE_ARGS", shlex.join(["-D", typed]))
    elif source == "skbuild_args":
        monkeypatch.setenv("SKBUILD_CMAKE_ARGS", f"-D{define}")
    elif source == "skbuild_define":
        monkeypatch.setenv("SKBUILD_CMAKE_DEFINE", define)
    elif source == "project_args":
        with (project / "pyproject.toml").open("a", encoding="utf-8") as stream:
            stream.write(
                f"\n[tool.scikit-build.cmake]\nargs = {json.dumps(['-D', typed])}\n"
            )
    elif source == "project_env":
        monkeypatch.setenv(
            "CMAKE_ARGS",
            shlex.join([f"-DCMAKE_MAKE_PROGRAM={prepared_tools['ninja']}"]),
        )
        monkeypatch.setenv("EXTRA_CMAKE_ARGS", shlex.join(["-D", typed]))
        with (project / "pyproject.toml").open("a", encoding="utf-8") as stream:
            stream.write(
                "\n[tool.scikit-build.env]\n"
                'CMAKE_ARGS = { env = "EXTRA_CMAKE_ARGS", force = true }\n'
            )

    def configure(result, config):
        if source == "wrapper":
            return {**config, "cmake.define.CMAKE_MAKE_PROGRAM": outside}
        if source == "wrapper_typed":
            return {**config, "cmake.define.CMAKE_MAKE_PROGRAM:FILEPATH": outside}
        return config

    backend = build.Backend(configure=configure)
    calls = observe_processes(monkeypatch)
    previous = dict(os.environ)
    original_config = dict(config)
    with pytest.raises(AshibaError) as caught:
        getattr(backend, hook)(str(tmp_path / "dist"), config)
    assert repr(outside) in caught.value.reason
    assert "CMAKE_MAKE_PROGRAM" in caught.value.reason
    assert setting in caught.value.next_action
    assert "remove" in caught.value.next_action
    assert calls == []
    assert config == original_config
    assert_environment_restored(previous)


@pytest.mark.req("SP-ASHIBA-052")
@pytest.mark.req("SP-ASHIBA-050")
@pytest.mark.parametrize(
    "hook,source,setting",
    [
        ("build_wheel", "split_arg", "-G"),
        ("build_editable", "env_arg", "CMAKE_ARGS"),
        ("build_wheel", "typed_define", "-D"),
        ("build_wheel", "arg_define_conflict", "-D"),
        ("build_editable", "define", "cmake.define"),
        ("build_wheel", "wrapper_generator", "CMAKE_GENERATOR"),
        ("build_editable", "wrapper_executable", "CMAKE_EXECUTABLE"),
    ],
)
def test_build_rejects_an_effective_cmake_or_generator_override_before_configure(
    prepared_tools, tmp_path, monkeypatch, hook, source, setting
):
    """Wrapper and CMake argument overrides cannot change the native selection."""
    generator = "Ninja Multi-Config"
    executable = shutil.which("cmake")
    config = {}
    if source == "split_arg":
        config["cmake.args"] = ["-G", generator]
    elif source == "env_arg":
        monkeypatch.setenv("CMAKE_ARGS", shlex.join([f"-G{generator}"]))
    elif source == "typed_define":
        config["cmake.args"] = [f"-DCMAKE_GENERATOR:STRING={generator}"]
    elif source == "arg_define_conflict":
        config["cmake.args"] = ["-GNinja", f"-DCMAKE_GENERATOR:STRING={generator}"]
    elif source == "define":
        config["cmake.define.CMAKE_GENERATOR"] = generator

    def configure(result, config):
        if source == "wrapper_generator":
            os.environ["CMAKE_GENERATOR"] = generator
        elif source == "wrapper_executable":
            os.environ["CMAKE_EXECUTABLE"] = executable
        return config

    calls = observe_processes(monkeypatch)
    previous = dict(os.environ)
    backend = build.Backend(configure=configure)
    with pytest.raises(AshibaError) as caught:
        getattr(backend, hook)(str(tmp_path / "dist"), config)
    assert repr(executable if source == "wrapper_executable" else generator) in (
        caught.value.reason
    )
    assert setting in caught.value.next_action
    assert "remove" in caught.value.next_action
    assert calls == []
    assert_environment_restored(previous)


@pytest.mark.req("SP-ASHIBA-052")
@pytest.mark.req("SP-ASHIBA-012")
@pytest.mark.parametrize("pattern", ["CMAKE_MAKE_PROGRAM", "CMAKE_?AKE_*"])
def test_build_rejects_a_final_argument_that_unsets_the_make_program(
    prepared_tools, tmp_path, monkeypatch, pattern
):
    """A final cache removal stops before CMake can select a different tool."""
    monkeypatch.setenv("CMAKE_ARGS", shlex.join([f"-U{pattern}"]))
    calls = observe_processes(monkeypatch)
    with pytest.raises(AshibaError) as caught:
        build.build_editable(str(tmp_path / "dist"))
    assert "CMAKE_MAKE_PROGRAM" in caught.value.reason
    assert "-U" in caught.value.next_action
    assert pattern in caught.value.next_action
    assert "CMAKE_ARGS" in caught.value.next_action
    assert "remove" in caught.value.next_action
    assert calls == []


@pytest.mark.req("SP-ASHIBA-052")
@pytest.mark.req("SP-ASHIBA-013")
@pytest.mark.req("SP-ASHIBA-032")
@pytest.mark.parametrize("selection", ["matching_path", "matching_name", "later_args"])
def test_build_keeps_conan_tools_when_the_effective_settings_match(
    prepared_tools, tmp_path, monkeypatch, selection
):
    """A matching path or a later matching argument reaches real CMake."""
    ninja = prepared_tools["ninja"]
    directory = tmp_path / "native"
    config = {"build-dir": str(directory)}
    if selection == "matching_path":
        config["skbuild.cmake.define.CMAKE_MAKE_PROGRAM"] = str(
            ninja.parent / ".." / ninja.parent.name / ninja.name
        )
    elif selection == "matching_name":
        config["cmake.define.CMAKE_MAKE_PROGRAM"] = ninja.name
    else:
        config["cmake.define.CMAKE_MAKE_PROGRAM"] = shutil.which("ninja")
        config["cmake.args"] = ["-G", "Ninja Multi-Config", "-U", "CMAKE_MAKE_PROGRAM"]
        monkeypatch.setenv(
            "CMAKE_ARGS",
            shlex.join(["-GNinja", "-D", f"CMAKE_MAKE_PROGRAM:FILEPATH={ninja}"]),
        )

    calls = observe_processes(monkeypatch)
    wheel = build.build_wheel(str(tmp_path / "dist"), config)
    assert (tmp_path / "dist" / wheel).is_file()
    cache = (directory / "CMakeCache.txt").read_text(encoding="utf-8")
    assert "CMAKE_GENERATOR:INTERNAL=Ninja\n" in cache
    cached_ninja = Path(re.search(r"^CMAKE_MAKE_PROGRAM:[^=]+=(.+)$", cache, re.M)[1])
    if selection == "matching_name":
        assert cached_ninja == Path(ninja.name)
    else:
        assert cached_ninja.samefile(ninja)
    configure = next(
        command
        for command in calls
        if Path(command[0]).stem == "cmake" and str(command[1]).startswith("-S")
    )
    assert Path(configure[0]).samefile(prepared_tools["cmake"])


@pytest.mark.req("SP-ASHIBA-050")
@pytest.mark.parametrize("hook", ["build_wheel", "build_editable"])
@pytest.mark.parametrize(
    "selection",
    ["default", "recipe", "profile", "conf", "consumer-conf"],
)
def test_build_hook_generates_ninja_for_the_msvc_consumer(
    native_project, msvc_profile, tmp_path, hook, selection
):
    """Wheel preparation overrides consumer choices, including MSVC's default."""
    if selection == "profile":
        with msvc_profile.open("a") as destination:
            destination.write(
                "[conf]\ntools.cmake.cmaketoolchain:generator=Visual Studio 17 2022\n"
            )
    if selection == "recipe":
        recipe = native_project / "conanfile.py"
        recipe.write_text(
            recipe.read_text().replace(
                '    generators = "CMakeToolchain", "VirtualBuildEnv"\n',
                '    generators = "VirtualBuildEnv"\n'
                "    def generate(self):\n"
                "        from conan.tools.cmake import CMakeToolchain\n"
                "        CMakeToolchain(self, generator='Visual Studio 17 2022')"
                ".generate()\n",
            )
        )
    settings = replace(
        build.load_settings(native_project), host_profile=str(msvc_profile)
    )
    generator = "tools.cmake.cmaketoolchain:generator"
    if selection == "conf":
        settings = replace(settings, conf={generator: "Visual Studio 17 2022"})
    elif selection == "consumer-conf":
        settings = replace(settings, conf={"&:" + generator: "Visual Studio 17 2022"})
    original_conf = dict(settings.conf)
    observed = []

    def configure(result, config):
        presets = json.loads(
            (result.toolchain.parent / "CMakePresets.json").read_text()
        )["configurePresets"]
        assert {preset["generator"] for preset in presets} == {"Ninja"}
        toolchain = result.toolchain.read_text()
        assert "CMAKE_GENERATOR_PLATFORM" not in toolchain
        assert "CMAKE_GENERATOR_TOOLSET" not in toolchain
        assert os.environ["CMAKE_GENERATOR"] == "Ninja"
        observed.append(result)
        # Generation can use a Windows host profile on every test host. Native
        # compilation with that profile is covered on Windows before release.
        return {**config, "wheel.cmake": "false"}

    backend = build.Backend(settings=settings, configure=configure)
    wheel = getattr(backend, hook)(str(tmp_path / "dist"))
    assert (tmp_path / "dist" / wheel).is_file()
    assert len(observed) == 1
    assert settings.conf == original_conf


@pytest.mark.req("SP-ASHIBA-050")
@pytest.mark.req("SP-ASHIBA-012")
@pytest.mark.parametrize("hook", ["build_wheel", "build_editable"])
def test_build_hook_reports_profile_order_that_overrides_the_consumer_generator(
    native_project, msvc_profile, tmp_path, monkeypatch, hook
):
    """A conflicting profile stops before CMake and explains the conf to correct."""
    with msvc_profile.open("a") as destination:
        destination.write(
            "[conf]\n"
            "&:tools.cmake.cmaketoolchain:generator=Visual Studio 17 2022\n"
            "*:tools.cmake.cmaketoolchain:generator=Visual Studio 17 2022\n"
        )
    settings = replace(
        build.load_settings(native_project), host_profile=str(msvc_profile)
    )
    calls = observe_processes(monkeypatch)
    previous = dict(os.environ)
    with pytest.raises(AshibaError) as caught:
        # Without validation, the real backend would succeed with CMake off.
        # The failure must therefore come from checking the generated preset.
        getattr(build.Backend(settings=settings), hook)(
            str(tmp_path / "dist"), {"wheel.cmake": "false"}
        )
    assert "generator" in caught.value.operation.lower()
    assert "Visual Studio 17 2022" in caught.value.reason
    assert "Ninja" in caught.value.reason
    action = caught.value.next_action
    assert str(msvc_profile) in action
    assert "[conf]" in action and "&:" in action
    assert "generator" in action and "after" in action
    assert not any(Path(command[0]).stem in ("cmake", "ninja") for command in calls)
    assert not (tmp_path / "dist").exists()
    assert_environment_restored(previous)


@pytest.mark.req("SP-ASHIBA-050")
@pytest.mark.req("SP-ASHIBA-060")
def test_build_hook_reports_host_profile_overlays_in_generator_error(
    native_project, msvc_profile, tmp_path, monkeypatch
):
    """The generator error leads to a fix for a later profile's broader conf."""
    generator_conf = "tools.cmake.cmaketoolchain:generator"
    with msvc_profile.open("a", encoding="utf-8") as destination:
        destination.write(f"[conf]\n&:{generator_conf}=Ninja\n")
    first, last = native_project / "common-overlay", native_project / "product-overlay"
    first.touch()
    last.write_text(
        f"[conf]\n*:{generator_conf}=Visual Studio 17 2022\n", encoding="utf-8"
    )
    settings = build.load_settings(
        native_project,
        overrides={
            "host-profile": str(msvc_profile),
            "host-profile-overlays": [first, last],
        },
    )

    calls = observe_processes(monkeypatch)
    backend = build.Backend(settings=settings)
    dist = tmp_path / "dist"
    with pytest.raises(AshibaError) as caught:
        backend.build_wheel(str(dist), {"wheel.cmake": "false"})

    assert "Visual Studio 17 2022" in caught.value.reason
    action = caught.value.next_action
    assert all(str(profile) in action for profile in (msvc_profile, first, last))
    assert (
        action.index(str(msvc_profile))
        < action.index(str(first))
        < action.index(str(last))
    )
    assert not any(Path(command[0]).stem in ("cmake", "ninja") for command in calls)
    assert not dist.exists()

    last.write_text("[conf]\n", encoding="utf-8")
    wheel = backend.build_wheel(str(dist), {"wheel.cmake": "false"})
    assert (dist / wheel).is_file()
    assert "remove" in action and f"*:{generator_conf}" in action
    assert "[conf]" in action and f"&:{generator_conf}=Ninja" in action


@pytest.mark.req("SP-ASHIBA-050")
@pytest.mark.req("SP-ASHIBA-033")
def test_build_hook_passes_the_same_consumer_generator_to_restore_and_install(
    native_project, tmp_path, monkeypatch
):
    """Binary restoration and installation receive identical Conan graph inputs."""
    baseline = native_project / "baseline.json"
    baseline.write_text('{"host": [], "build": []}')
    config = native_project / "pyproject.toml"
    with config.open("a") as destination:
        destination.write(
            'baseline = "baseline.json"\n'
            '[tool.ashiba.binaries]\nrepository = "example/dependencies"\n'
            'catalog-tag = "binary-v1"\n'
            f'catalog-sha256 = "{"a" * 64}"\n'
            f'tool-commit = "{"b" * 40}"\n'
        )
    graph_file = tmp_path / "restore-graph.json"
    real_run = subprocess.run
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        if command[:3] == ["gh", "auth", "token"]:
            return subprocess.CompletedProcess(command, 0, "fixture-token", "")
        if command[:2] == ["gh", "api"]:
            return subprocess.CompletedProcess(
                command,
                0,
                "import json, sys\nfrom pathlib import Path\n"
                f"Path({str(graph_file)!r}).write_text(\n"
                "    json.dumps(sys.argv[sys.argv.index('--') + 1:]))\n"
                "print(json.dumps({'schema': 1, 'restored': [], 'misses': []}))\n",
                "",
            )
        return real_run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    wheel = build.build_wheel(str(tmp_path / "dist"), {"wheel.cmake": "false"})
    assert (tmp_path / "dist" / wheel).is_file()
    (install,) = [call for call in calls if call[1:2] == ["install"]]
    restored = json.loads(graph_file.read_text())
    assert restored == install[2 : install.index("--output-folder")]
    assert "&:tools.cmake.cmaketoolchain:generator=Ninja" in restored


@pytest.mark.req("SP-ASHIBA-050")
@pytest.mark.parametrize("selection", ["profile", "recipe"])
def test_build_hook_keeps_the_generator_of_a_source_built_dependency(
    native_project, tmp_path, run_conan, selection
):
    """Only the consumer uses Ninja; a dependency builds with its selected generator."""
    source = tmp_path / "generator-dependency"
    source.mkdir()
    (source / "conanfile.py").write_text(
        "from conan import ConanFile\n"
        "from conan.tools.cmake import CMakeToolchain\n"
        "from conan.tools.files import copy\n"
        "class Dependency(ConanFile):\n"
        "    name = 'generator-dependency'\n    version = '1.0'\n"
        "    package_type = 'application'\n"
        "    settings = 'os', 'arch', 'compiler', 'build_type'\n"
        "    def generate(self):\n"
        "        CMakeToolchain(self, generator='Ninja Multi-Config').generate()\n"
        "    def package(self):\n"
        "        copy(self, 'CMakePresets.json', src=self.generators_folder,\n"
        "             dst=self.package_folder)\n"
    )
    environment = dict(os.environ)
    run_conan(
        ["conan", "export", str(source)],
        env=environment,
        capture_output=True,
        text=True,
        check=True,
    )
    recipe = native_project / "conanfile.py"
    recipe.write_text(
        recipe.read_text() + '    requires = "generator-dependency/1.0"\n'
    )
    profile = native_project / "profile"
    if selection == "profile":
        text = profile.read_text()
        assert "tools.build:jobs=1\n" in text
        profile.write_text(
            text.replace(
                "tools.build:jobs=1\n",
                "tools.build:jobs=1\n"
                "tools.cmake.cmaketoolchain:generator=Unix Makefiles\n",
            )
        )
    run_conan(
        [
            "conan",
            "lock",
            "create",
            str(native_project),
            "-pr:h",
            str(profile),
            "-pr:b",
            str(profile),
            "--no-remote",
            "--lockfile-out",
            str(native_project / "conan.lock"),
        ],
        env=environment,
        capture_output=True,
        text=True,
        check=True,
    )
    observed = []

    def configure(result, config):
        graph = json.loads(result.install_graph.read_text())["graph"]["nodes"]
        dependency = next(
            node
            for node in graph.values()
            if (node.get("ref") or "").startswith("generator-dependency/1.0#")
        )
        assert dependency["binary"] == "Build"
        presets = json.loads(
            (Path(dependency["package_folder"]) / "CMakePresets.json").read_text()
        )["configurePresets"]
        expected = "Unix Makefiles" if selection == "profile" else "Ninja Multi-Config"
        assert {preset["generator"] for preset in presets} == {expected}
        consumer = json.loads(
            (result.toolchain.parent / "CMakePresets.json").read_text()
        )["configurePresets"]
        assert {preset["generator"] for preset in consumer} == {"Ninja"}
        observed.append(result)
        return {**config, "wheel.cmake": "false"}

    wheel = build.Backend(configure=configure).build_wheel(str(tmp_path / "dist"))
    assert (tmp_path / "dist" / wheel).is_file()
    assert len(observed) == 1


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.req("SP-ASHIBA-042")
@pytest.mark.parametrize("hook", ["build_wheel", "build_editable"])
@pytest.mark.parametrize(
    "python_project", [True, False], ids=["pyproject", "standalone"]
)
def test_build_hook_installs_with_the_host_profile_when_build_profile_is_omitted(
    native_project, tmp_path, monkeypatch, hook, python_project
):
    """Wheel hooks pass the final host profile to both real Conan install contexts."""
    (native_project / "env-host").write_bytes((native_project / "profile").read_bytes())
    config = native_project / "pyproject.toml"
    contents, inputs = config.read_text().split("[tool.ashiba]\n")
    inputs = inputs.replace('build-profile = "./profile"\n', "")
    if python_project:
        config.write_text(contents + "[tool.ashiba]\n" + inputs)
    else:
        config.write_text(contents)
        (native_project / "ashiba.toml").write_text(
            'conan-version = "2.34.0"\n' + inputs
        )
    monkeypatch.setenv("ASHIBA_HOST_PROFILE", "./env-host")
    calls = observe_processes(monkeypatch)
    result = getattr(build, hook)(str(tmp_path / "dist"))
    assert (tmp_path / "dist" / result).is_file()
    installs = [
        call for call in calls if isinstance(call, list) and call[1:2] == ["install"]
    ]
    (install,) = installs
    for role in ("host", "build"):
        assert f"--profile:{role}={native_project / 'env-host'}" in install


@pytest.mark.req("SP-ASHIBA-036")
@pytest.mark.req("SP-ASHIBA-012")
@pytest.mark.parametrize("hook", ["build_wheel", "build_editable"])
def test_catalog_verification_failure_never_reaches_install_or_cmake(
    native_project, tmp_path, monkeypatch, hook
):
    """A rejected catalog stops the build before Conan install or backend dispatch."""
    catalog = tmp_path / "catalog.json"
    catalog.write_text('{"schema": 1, "packages": []}')
    checksum = hashlib.sha256(catalog.read_bytes()).hexdigest()
    catalog.write_text('{"schema": 1, "packages": ["changed"]}')
    (native_project / "baseline.json").write_text('{"host": [], "build": []}')
    config = native_project / "pyproject.toml"
    with config.open("a") as destination:
        destination.write(
            'baseline = "baseline.json"\n'
            '[tool.ashiba.binaries]\nrepository = "example/dependencies"\n'
            f'catalog-tag = "binary-v1"\ncatalog-sha256 = "{checksum}"\n'
            f'tool-commit = "{"a" * 40}"\n'
        )
    real_run = subprocess.run
    real_hook = getattr(delegate, hook)
    calls, backend_calls = [], []

    def run(command, **kwargs):
        calls.append(command)
        if command[:3] == ["gh", "auth", "token"]:
            return subprocess.CompletedProcess(command, 0, "fixture-token", "")
        if command[:2] == ["gh", "api"]:
            return subprocess.CompletedProcess(
                command,
                0,
                "import hashlib, json, sys\nfrom pathlib import Path\n"
                "expected = sys.argv[sys.argv.index('--catalog-sha256') + 1]\n"
                f"catalog = Path({str(catalog)!r})\n"
                "if hashlib.sha256(catalog.read_bytes()).hexdigest() != expected:\n"
                "    sys.exit('catalog SHA-256 mismatch')\n"
                "print(json.dumps({'schema': 1, 'restored': [], 'misses': []}))\n",
                "",
            )
        return real_run(command, **kwargs)

    def observe_backend(*args, **kwargs):
        backend_calls.append(hook)
        return real_hook(*args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(delegate, hook, observe_backend)
    with pytest.raises(AshibaError) as caught:
        getattr(build, hook)(str(tmp_path / "dist"))
    assert caught.value.operation == "restore dependency binaries"
    assert "catalog-sha256" in caught.value.next_action
    (restore,) = [c for c in calls if c[2:3] == ["restore"]]
    assert restore[restore.index("--catalog-sha256") + 1] == checksum
    assert not any(c[1:2] == ["install"] for c in calls)
    assert not any(Path(c[0]).stem == "cmake" for c in calls)
    assert not backend_calls


@pytest.mark.req("SP-ASHIBA-011")
def test_failed_backend_restores_environment(native_project, tmp_path, monkeypatch):
    """A configure failure restores every caller variable and removes new ones."""
    with (native_project / "CMakeLists.txt").open("a") as stream:
        stream.write('message(FATAL_ERROR "fixture configure failure")\n')
    monkeypatch.setenv("INCLUDE", "caller-include")
    previous = dict(os.environ)
    with pytest.raises(SystemExit):
        build.build_wheel(str(tmp_path / "dist"))
    assert_environment_restored(previous)


@pytest.mark.req("SP-ASHIBA-013")
@pytest.mark.req("SP-ASHIBA-015")
@pytest.mark.req("SP-ASHIBA-058")
@pytest.mark.parametrize(
    "conan_home", [None, "", "relative-home"], ids=["valid", "empty", "relative"]
)
@pytest.mark.parametrize(
    "key", ["cmake.define.CMAKE_TOOLCHAIN_FILE", "cmake.toolchain-file"]
)
def test_supplied_toolchain_skips_install_and_remains_after_hook(
    native_project,
    tmp_path,
    monkeypatch,
    key,
    conan_home,
):
    """The wrapper can reuse an existing toolchain without additional Conan work."""
    prepared = build.prepare(
        replace(
            build.load_settings(native_project),
            conf={"&:tools.cmake.cmaketoolchain:generator": "Ninja"},
        )
    )
    calls = observe_processes(monkeypatch)
    previous = dict(os.environ)
    external_ninja = shutil.which("ninja")
    directory = tmp_path / "native"
    with monkeypatch.context() as active:
        for name in set(os.environ) - prepared.environment.keys():
            active.delenv(name)
        for name, value in prepared.environment.items():
            active.setenv(name, value)
        if conan_home is not None:
            active.setenv("CONAN_HOME", conan_home)
        result = build.build_wheel(
            str(tmp_path / "dist"),
            {
                key: str(prepared.toolchain),
                "build-dir": str(directory),
                "cmake.define.CMAKE_MAKE_PROGRAM": external_ninja,
            },
        )
    assert (tmp_path / "dist" / result).is_file()
    assert prepared.toolchain.is_file()
    cache = (directory / "CMakeCache.txt").read_text(encoding="utf-8")
    toolchain = Path(re.search(r"^CMAKE_TOOLCHAIN_FILE:[^=]+=(.+)$", cache, re.M)[1])
    assert toolchain.samefile(prepared.toolchain)
    ninja = Path(re.search(r"^CMAKE_MAKE_PROGRAM:[^=]+=(.+)$", cache, re.M)[1])
    assert ninja.samefile(external_ninja)
    assert not any(isinstance(c, list) and Path(c[0]).stem == "conan" for c in calls)
    assert_environment_restored(previous)


@pytest.mark.req("SP-ASHIBA-052")
@pytest.mark.req("SP-ASHIBA-061")
@pytest.mark.parametrize("hook", ["build_wheel", "build_editable"])
@pytest.mark.parametrize(
    "source", ["environment", "setting", "definition", "config-args", "env-args"]
)
def test_build_reuses_the_toolchain_reported_to_wrappers(
    project, tmp_path, monkeypatch, hook, source
):
    """Wrappers and builds take the same toolchain from competing inputs."""
    paths = {
        name: project / f"{name} toolchain.cmake"
        for name in (
            "environment",
            "wheel",
            "editable",
            "definition",
            "config-args",
            "env-args",
        )
    }
    for name, path in paths.items():
        path.write_text(f'set(ASHIBA_TOOLCHAIN_SOURCE "{name}" CACHE STRING "")\n')
    (project / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.20)\nproject(tiny LANGUAGES NONE)\n"
    )

    state = hook.removeprefix("build_")
    monkeypatch.setenv("CMAKE_TOOLCHAIN_FILE", paths["environment"].as_posix())
    monkeypatch.delenv("CMAKE_ARGS", raising=False)
    if source != "environment":
        with (project / "pyproject.toml").open("a") as pyproject:
            for kind in ("wheel", "editable"):
                pyproject.write(
                    "\n[[tool.scikit-build.overrides]]\n"
                    f'if.state = "^{kind}$"\n'
                    f"cmake.toolchain-file = {json.dumps(paths[kind].as_posix())}\n"
                )
    directory = tmp_path / "native"
    config = {"build-dir": str(directory)}
    if source in ("definition", "config-args", "env-args"):
        config["skbuild.cmake.define.CMAKE_TOOLCHAIN_FILE"] = paths[
            "definition"
        ].as_posix()
    if source in ("config-args", "env-args"):
        config["cmake.args"] = [
            f"-DCMAKE_TOOLCHAIN_FILE={paths['definition'].as_posix()}",
            "-D",
            f"CMAKE_TOOLCHAIN_FILE:FILEPATH={paths['config-args'].as_posix()}",
        ]
    if source == "env-args":
        monkeypatch.setenv(
            "CMAKE_ARGS",
            shlex.join(
                [
                    f"-DCMAKE_TOOLCHAIN_FILE={paths['environment'].as_posix()}",
                    f"-DCMAKE_TOOLCHAIN_FILE={paths['env-args'].as_posix()}",
                ]
            ),
        )

    calls = observe_processes(monkeypatch)
    expected = state if source == "setting" else source
    with monkeypatch.context() as query:
        query.setenv("PATH", str(tmp_path / "empty-path"))
        assert shutil.which("conan") is None
        assert build.supplied_toolchain(hook, config) == paths[expected]
    assert calls == []

    for name in ("conanfile.py", "conan.lock", "profile"):
        (project / name).touch()
    name = getattr(build, hook)(str(tmp_path / "dist"), config)
    assert (tmp_path / "dist" / name).is_file()
    cache = (directory / "CMakeCache.txt").read_text(encoding="utf-8")
    assert f"ASHIBA_TOOLCHAIN_SOURCE:STRING={expected}\n" in cache
    assert not any(isinstance(c, list) and Path(c[0]).stem == "conan" for c in calls)


@pytest.mark.req("SP-ASHIBA-052")
@pytest.mark.req("SP-ASHIBA-061")
@pytest.mark.parametrize("hook", ["build_wheel", "build_editable"])
def test_build_prepares_dependencies_when_wrapper_has_no_supplied_toolchain(
    native_project, tmp_path, monkeypatch, hook
):
    """The absence of a caller toolchain leaves Conan preparation to the build."""
    monkeypatch.delenv("CMAKE_TOOLCHAIN_FILE", raising=False)
    monkeypatch.delenv("CMAKE_ARGS", raising=False)
    calls = observe_processes(monkeypatch)
    assert build.supplied_toolchain(hook) is None
    assert calls == []

    name = getattr(build, hook)(str(tmp_path / "dist"))
    assert (tmp_path / "dist" / name).is_file()
    assert sum(command[1:2] == ["install"] for command in calls) == 1


@pytest.mark.req("SP-ASHIBA-061")
@pytest.mark.parametrize(
    "hook",
    [
        "build_sdist",
        "prepare_metadata_for_build_wheel",
        "get_requires_for_build_editable",
    ],
)
def test_toolchain_query_identifies_an_unsupported_hook(hook, tmp_path, monkeypatch):
    """The error identifies the invalid hook and tells the wrapper what to pass."""
    monkeypatch.chdir(tmp_path)
    with pytest.raises(AshibaError) as caught:
        build.supplied_toolchain(hook)
    assert hook in str(caught.value)
    assert "build_wheel" in caught.value.next_action
    assert "build_editable" in caught.value.next_action


@pytest.mark.req("SP-ASHIBA-017")
def test_wrapper_changes_preparation_inputs_and_backend_settings(
    native_project,
    tmp_path,
    monkeypatch,
):
    """A wrapper uses only build's public API to customize inputs and consume output."""
    wrapper = native_project / "_build/backend.py"
    wrapper.write_text("""from dataclasses import replace
from ashiba.build import Backend, load_settings
seen = []
def inputs(config):
    return replace(load_settings("."), conf={"tools.build:jobs": "1"})
def configure(result, config):
    seen.append((result.output, result.environment["ASHIBA_FIXTURE_ENV"]))
    return {**config, "cmake.define.WRAPPER_SETTING": "enabled"}
backend = Backend(settings=inputs, configure=configure)
build_wheel = backend.build_wheel
""")
    spec = importlib.util.spec_from_file_location("fixture_wrapper", wrapper)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    directory = tmp_path / "native"
    calls = observe_processes(monkeypatch)
    wheel = module.build_wheel(str(tmp_path / "dist"), {"build-dir": str(directory)})
    assert (tmp_path / "dist" / wheel).is_file()
    assert module.seen == [(tmp_path / "output", "from-conan")]
    install = next(c for c in calls if isinstance(c, list) and c[1:2] == ["install"])
    assert "tools.build:jobs=1" in install
    assert (
        "WRAPPER_SETTING:UNINITIALIZED=enabled"
        in (directory / "CMakeCache.txt").read_text()
    )


@pytest.mark.req("SP-ASHIBA-017")
@pytest.mark.req("SP-ASHIBA-055")
@pytest.mark.req("SP-ASHIBA-057")
def test_wrapper_home_check_and_wheel_use_the_selected_conan(
    native_project, tmp_path, monkeypatch, selected_conan_with_path_decoy
):
    """A Python wrapper's home lookup and build hook use the same selected CLI."""
    selected, search_path, decoy_ran = selected_conan_with_path_decoy
    monkeypatch.setenv("PATH", search_path)
    settings = build.load_settings(
        native_project, overrides={"conan-executable": selected}
    )
    calls = observe_processes(monkeypatch)
    assert build.check_conan_home(settings) == tmp_path / "home"
    assert calls == [[str(selected), "--version"], [str(selected), "config", "home"]]
    output = tmp_path / "dist"
    wheel = build.Backend(settings=settings).build_wheel(
        str(output), {"wheel.cmake": "false"}
    )
    assert (output / wheel).is_file()
    commands = [c for c in calls if isinstance(c, list) and Path(c[0]).stem == "conan"]
    assert all(c[0] == str(selected) for c in commands)
    assert sum(c[1] == "install" for c in commands) == 1
    assert not decoy_ran.exists()


@pytest.mark.req("SP-ASHIBA-057")
@pytest.mark.parametrize("problem", ["relative", "missing", "unlaunchable", "version"])
def test_extract_recipe_archive_names_the_argument_to_fix(
    tmp_path, selected_conan_with_path_decoy, problem
):
    """The public archive API names its executable argument in the correction."""
    installed, search_path, decoy_ran = selected_conan_with_path_decoy
    selected = tmp_path / "selected-conan.exe"
    version = "2.34.0"
    if problem == "relative":
        selected = Path(selected.name)
    elif problem == "unlaunchable":
        selected.write_text("This file is not executable.\n", encoding="utf-8")
    elif problem == "version":
        selected, version = installed, "9.9.9"
    environment = {
        **os.environ,
        "PATH": search_path,
        "CONAN_HOME": str(tmp_path / "home"),
    }

    with pytest.raises(AshibaError) as caught:
        build.extract_recipe_archive(
            tmp_path / "unused.tar.gz",
            "0" * 64,
            tmp_path / "out",
            conan_version=version,
            conan_executable=selected,
            environ=environment,
        )
    action = caught.value.next_action
    assert caught.value.operation == "check Conan version"
    assert str(selected) in str(caught.value)
    assert "conan_executable" in action
    assert "conan-executable" not in action
    assert "absolute path" in action
    assert f"working Conan {version}" in action
    assert not decoy_ran.exists()


@pytest.mark.req("SP-ASHIBA-017")
def test_wrapper_can_wrap_each_hook_and_use_preparation_without_backend(
    native_project,
    tmp_path,
    monkeypatch,
):
    """A wrapper surrounds all hooks and can pass preparation to another backend."""
    wrapper = native_project / "_build/backend.py"
    wrapper.write_text("""from pathlib import Path
from ashiba.build import Backend, prepare, load_settings, PreparationResult, Settings
backend = Backend()
events = []
def around(hook):
    def invoke(*args, **kwargs):
        path = Path("LICENSE.fixture")
        previous = path.read_text()
        events.append((hook.__name__, "start"))
        try:
            path.write_text("wrapper license")
            return hook(*args, **kwargs)
        finally:
            path.write_text(previous)
            events.append((hook.__name__, "end"))
    return invoke
get_requires_for_build_wheel = around(backend.get_requires_for_build_wheel)
get_requires_for_build_editable = around(backend.get_requires_for_build_editable)
get_requires_for_build_sdist = around(backend.get_requires_for_build_sdist)
build_wheel = around(backend.build_wheel)
build_editable = around(backend.build_editable)
build_sdist = around(backend.build_sdist)
def prepare_for_other_backend():
    settings = load_settings(".")
    assert isinstance(settings, Settings)
    result = prepare(settings)
    assert isinstance(result, PreparationResult)
    return result
""")
    spec = importlib.util.spec_from_file_location("all_hooks_wrapper", wrapper)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    sentinel = native_project / "LICENSE.fixture"
    sentinel.write_text("original license")
    for hook in (
        "get_requires_for_build_wheel",
        "get_requires_for_build_editable",
        "get_requires_for_build_sdist",
    ):
        assert getattr(module, hook)() == []
        assert sentinel.read_text() == "original license"
    for hook in ("build_wheel", "build_editable"):
        name = getattr(module, hook)(str(tmp_path / hook))
        assert (tmp_path / hook / name).is_file()
        assert sentinel.read_text() == "original license"
    sdist = module.build_sdist(
        str(tmp_path / "sdist"),
        {"sdist.include": ["LICENSE.fixture"]},
    )
    with tarfile.open(tmp_path / "sdist" / sdist) as archive:
        assert any(n.endswith("/_build/backend.py") for n in archive.getnames())
        license_name = next(
            n for n in archive.getnames() if n.endswith("/LICENSE.fixture")
        )
        assert archive.extractfile(license_name).read() == b"wrapper license"
    assert sentinel.read_text() == "original license"
    assert len(module.events) == 12
    assert all(
        start[0] == end[0] and start[1] == "start" and end[1] == "end"
        for start, end in zip(module.events[::2], module.events[1::2], strict=True)
    )
    # A different backend consumes the same preparation result without using
    # scikit-build-core hooks or importing an internal ashiba module.
    result = module.prepare_for_other_backend()
    assert result.toolchain.is_file()
    assert result.environment["ASHIBA_FIXTURE_ENV"] == "from-conan"


@pytest.mark.req("SP-ASHIBA-016")
@pytest.mark.req("SP-ASHIBA-015")
@pytest.mark.parametrize("kind", ["wheel", "editable"])
@pytest.mark.parametrize("binding", ["module", "backend"])
def test_metadata_does_not_prepare_or_start_native_tools(
    project, tmp_path, monkeypatch, kind, binding
):
    """Metadata needs no preparation inputs, callbacks, or native tools."""

    def unused(*args):
        pytest.fail("metadata must not consult preparation callbacks")

    target = (
        build
        if binding == "module"
        else build.Backend(settings=unused, configure=unused)
    )
    hook = "prepare_metadata_for_build_" + kind
    assert hook in build.__all__
    monkeypatch.setenv("SKBUILD_WHEEL_CMAKE", "true")
    monkeypatch.setenv("SKBUILD_SDIST_CMAKE", "true")
    config = {"skbuild.wheel.cmake": ["true"], "cmake.version": ">=999"}
    calls = observe_processes(monkeypatch)
    previous = dict(os.environ)
    directory = tmp_path / "metadata"
    name = getattr(target, hook)(directory, config)
    assert (directory / name / "METADATA").read_text().startswith("Metadata-Version:")
    assert b"Root-Is-Purelib: false" in (directory / name / "WHEEL").read_bytes()
    assert calls == []
    assert config == {"skbuild.wheel.cmake": ["true"], "cmake.version": ">=999"}
    assert_environment_restored(previous)


@pytest.mark.req("SP-ASHIBA-016")
@pytest.mark.parametrize("kind", ["wheel", "editable"])
@pytest.mark.parametrize(
    ("case", "toml", "config", "environment", "purelib"),
    [
        ("native", "", {}, {}, False),
        ("python-only", "wheel.cmake = false\n", {}, {}, True),
        (
            "explicit-platlib",
            "wheel.cmake = false\nwheel.platlib = true\n",
            {},
            {},
            False,
        ),
        ("explicit-purelib", "wheel.platlib = false\n", {}, {}, True),
        (
            "tags",
            "",
            {"wheel.py-api": "py3", "wheel.build-tag": "7custom"},
            {},
            False,
        ),
        ("dynamic-version", "", {}, {}, False),
        ("alias", "", {"skbuild.wheel.cmake": "false"}, {}, True),
        (
            "environment-cmake",
            "",
            {"wheel.cmake": "true"},
            {"SKBUILD_WHEEL_CMAKE": "false"},
            True,
        ),
        (
            "environment-platlib",
            "",
            {"wheel.platlib": "true"},
            {"SKBUILD_WHEEL_PLATLIB": "false"},
            True,
        ),
        (
            "override",
            "\n[[tool.scikit-build.overrides]]\n"
            'if.env.ASHIBA_FIXTURE_PURE = "yes"\nwheel.cmake = false\n',
            {},
            {"ASHIBA_FIXTURE_PURE": "yes"},
            True,
        ),
        (
            "build-state-override",
            "\n[[tool.scikit-build.overrides]]\n"
            'if.state = "^(wheel|editable)$"\nwheel.cmake = false\n',
            {},
            {},
            True,
        ),
        (
            "override-wheel-cmake",
            "\n[[tool.scikit-build.overrides]]\n"
            'if.env.SKBUILD_WHEEL_CMAKE = true\nwheel.build-tag = "5native"\n',
            {},
            {"SKBUILD_WHEEL_CMAKE": "true"},
            False,
        ),
        (
            "override-sdist-cmake",
            "\n[[tool.scikit-build.overrides]]\n"
            'if.env.SKBUILD_SDIST_CMAKE = true\nwheel.build-tag = "5native"\n',
            {},
            {"SKBUILD_SDIST_CMAKE": "true"},
            False,
        ),
        (
            "override-platlib",
            "\n[[tool.scikit-build.overrides]]\n"
            'if.env.SKBUILD_WHEEL_PLATLIB = "^on$"\n'
            'wheel.build-tag = "5native"\n',
            {},
            {"SKBUILD_WHEEL_PLATLIB": "on"},
            False,
        ),
    ],
    ids=[
        "native",
        "python-only",
        "explicit-platlib",
        "explicit-purelib",
        "tags",
        "dynamic-version",
        "alias",
        "environment-cmake",
        "environment-platlib",
        "override",
        "build-state-override",
        "override-wheel-cmake",
        "override-sdist-cmake",
        "override-platlib",
    ],
)
def test_prepared_metadata_matches_built_wheel(
    native_project,
    tmp_path,
    monkeypatch,
    kind,
    case,
    toml,
    config,
    environment,
    purelib,
):
    """Prepared METADATA and WHEEL match the real build and its frontend handoff."""
    pyproject = native_project / "pyproject.toml"
    text = pyproject.read_text().replace("[tool.ashiba]", toml + "\n[tool.ashiba]")
    if case == "dynamic-version":
        text = text.replace('version = "1.0"', 'dynamic = ["version"]')
        text += (
            "\n[[tool.dynamic-metadata]]\n"
            'provider = "scikit_build_core.metadata.regex"\n'
            'field = "version"\ninput = "version.py"\n'
        )
        (native_project / "version.py").write_text('__version__ = "2.3.4"\n')
    pyproject.write_text(text)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    previous = dict(os.environ)
    directory = tmp_path / "metadata"
    hook = getattr(build, "prepare_metadata_for_build_" + kind)
    name = hook(metadata_directory=str(directory), config_settings=config)
    dist_info = directory / name
    wheel_name = getattr(build, "build_" + kind)(
        str(tmp_path / "dist"),
        config_settings=config,
        metadata_directory=str(dist_info),
    )
    with zipfile.ZipFile(tmp_path / "dist" / wheel_name) as wheel:
        for filename in ("METADATA", "WHEEL"):
            assert (dist_info / filename).read_bytes() == wheel.read(
                name + "/" + filename
            )
    assert (
        f"Root-Is-Purelib: {str(purelib).lower()}" in (dist_info / "WHEEL").read_text()
    )
    if case == "tags":
        assert "Build: 7custom" in (dist_info / "WHEEL").read_text()
        assert "Tag: py3-none-" in (dist_info / "WHEEL").read_text()
    if case == "dynamic-version":
        assert "Version: 2.3.4" in (dist_info / "METADATA").read_text()
    assert_environment_restored(previous)


@pytest.mark.req("SP-ASHIBA-016")
@pytest.mark.skipif(
    Version(version("scikit-build-core")) < Version("1.2"),
    reason="scikit-build-core 1.1 lacks config-setting overrides for metadata",
)
@pytest.mark.parametrize("kind", ["wheel", "editable"])
def test_prepared_metadata_matches_config_setting_override(
    native_project, tmp_path, kind
):
    """Both metadata hooks agree with a build using the same summary override."""
    pyproject = native_project / "pyproject.toml"
    pyproject.write_text(
        pyproject.read_text().replace(
            'version = "1.0"', 'version = "1.0"\ndynamic = ["description"]'
        )
        + '\n[tool.scikit-build.config-setting]\n"fixture.summary" = {}\n'
        "\n[[tool.dynamic-metadata]]\n"
        'provider = "scikit_build_core.metadata.template"\n'
        'field = "description"\nresult = "static"\n'
        "[tool.dynamic-metadata.tool.scikit-build.config-setting]\n"
        'result = "fixture.summary"\n'
    )
    config = {"fixture.summary": "from-config"}

    directory = tmp_path / "metadata"
    name = getattr(build, "prepare_metadata_for_build_" + kind)(directory, config)
    dist = tmp_path / "dist"
    wheel_name = getattr(build, "build_" + kind)(dist, config)
    with zipfile.ZipFile(dist / wheel_name) as wheel:
        built_metadata = wheel.read(f"{name}/METADATA")

    assert email.message_from_bytes(built_metadata)["Summary"] == "from-config"
    assert (directory / name / "METADATA").read_bytes() == built_metadata


@pytest.mark.req("SP-ASHIBA-016")
@pytest.mark.parametrize("kind", ["wheel", "editable"])
@pytest.mark.parametrize(
    ("config", "diagnostic"),
    [
        ({"fixture-unknown-setting": "bad"}, "fixture-unknown-setting"),
        ({"fail": "true"}, "fail setting"),
        (
            {"fail": "true", "messages.after-failure": "fixture metadata disabled"},
            "fixture metadata disabled",
        ),
    ],
    ids=["unknown-setting", "fail", "failure-message"],
)
def test_metadata_retains_backend_validation_and_failure(
    project, tmp_path, monkeypatch, capsys, kind, config, diagnostic
):
    """Invalid settings and explicit failure stop metadata before native work."""
    calls = observe_processes(monkeypatch)
    previous = dict(os.environ)
    with pytest.raises(SystemExit) as error:
        getattr(build, "prepare_metadata_for_build_" + kind)(
            str(tmp_path / "metadata"), config
        )
    assert error.value.code == 7
    output = capsys.readouterr()
    assert diagnostic in output.out + output.err
    assert calls == []
    assert not (tmp_path / "metadata").exists()
    assert_environment_restored(previous)


@pytest.mark.req("SP-ASHIBA-016")
@pytest.mark.parametrize("kind", ["wheel", "editable"])
def test_metadata_handoff_retains_backend_mismatch_check(
    native_project, tmp_path, kind
):
    """A configure callback can set tags; scikit-build-core checks the handoff."""
    configured = []

    def configure(result, config):
        configured.append(result.output)
        return {**config, "wheel.build-tag": "1changed"}

    backend = build.Backend(configure=configure)
    directory = tmp_path / "metadata"
    name = getattr(backend, "prepare_metadata_for_build_" + kind)(directory)
    assert configured == []
    with pytest.raises(AssertionError, match="Metadata mismatch in WHEEL"):
        getattr(backend, "build_" + kind)(
            str(tmp_path / "dist"), metadata_directory=str(directory / name)
        )
    assert configured == [tmp_path / "output"]


@pytest.mark.req("SP-ASHIBA-016")
@pytest.mark.req("SP-ASHIBA-015")
@pytest.mark.parametrize("kind", ["wheel", "editable"])
def test_failed_override_stops_metadata_without_build_fallback(project, tmp_path, kind):
    """A fresh frontend reports why an if.failed project cannot prepare metadata."""
    with (project / "pyproject.toml").open("a") as stream:
        stream.write(
            "\n[[tool.scikit-build.overrides]]\nif.failed = true\nwheel.cmake = false\n"
        )
    script = """import subprocess
import sys
from pathlib import Path
from ashiba import build
from ashiba.errors import AshibaError
from scikit_build_core import build as delegate
hook = "prepare_metadata_for_build_" + sys.argv[1]
assert not hasattr(delegate, hook)
def no_native(*args, **kwargs):
    raise AssertionError("metadata must not launch a process")
subprocess.run = no_native
try:
    getattr(build, hook)(sys.argv[2])
except AshibaError as error:
    assert error.operation == hook
    assert "scikit-build-core" in error.reason
    assert "if.failed" in error.reason
    assert "override" in error.next_action
    assert not Path(sys.argv[2]).exists()
else:
    raise AssertionError("an unavailable metadata hook must fail")
"""
    subprocess.run(
        [sys.executable, "-c", script, kind, str(tmp_path / "metadata")],
        capture_output=True,
        text=True,
        check=True,
    )


@pytest.mark.req("SP-ASHIBA-004")
@pytest.mark.req("SP-ASHIBA-005")
@pytest.mark.req("SP-ASHIBA-039")
def test_preparation_only_wrapper_imports_without_scikit_build_core(tmp_path):
    """Import needs no wheel backend; a hook names ashiba's dependency, not a range."""
    script = """import importlib.abc
import re
import sys
class Block(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.startswith("scikit_build_core"):
            raise ModuleNotFoundError(fullname, name="scikit_build_core")
sys.meta_path.insert(0, Block())
from ashiba.build import *
from ashiba.errors import AshibaError
assert callable(prepare)
assert callable(extract_recipe_archive)
assert callable(conan_environment)
try:
    Backend().get_requires_for_build_wheel()
except AshibaError as error:
    assert "scikit-build-core" in error.next_action
    assert "ashiba" in error.next_action
    assert "dependencies" in error.next_action
    # The version range lives only in ashiba's distribution metadata.
    assert not re.search(r"[0-9]", error.next_action), error.next_action
else:
    raise AssertionError("missing backend must fail")
"""
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.req("SP-ASHIBA-004")
@pytest.mark.req("SP-ASHIBA-047")
def test_wheel_metadata_limits_scikit_build_core_to_the_tested_minor(tmp_path):
    """ashiba's wheel declares the range of tested scikit-build-core minors."""
    root = Path(__file__).resolve().parents[1]
    uv = os.environ.get("UV") or shutil.which("uv")
    assert uv, "the development environment is created with uv"
    # uv sync builds ashiba with the same backend, so the uv cache already holds
    # it; --offline keeps this build off the network.
    result = subprocess.run(
        [uv, "build", "--wheel", "--offline", "--out-dir", str(tmp_path), str(root)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    (wheel,) = tmp_path.glob("ashiba-*.whl")
    with zipfile.ZipFile(wheel) as archive:
        (member,) = (n for n in archive.namelist() if n.endswith(".dist-info/METADATA"))
        metadata = email.message_from_bytes(archive.read(member))
    requirements = {}
    for requirement in metadata.get_all("Requires-Dist", []):
        name, specifier = re.fullmatch(r"([\w.-]+)(.*)", requirement).groups()
        requirements[name] = sorted(specifier.split(","))
    assert requirements.get("scikit-build-core") == ["<1.3", ">=1.1"]


@pytest.mark.req("SP-ASHIBA-011")
@pytest.mark.parametrize(
    "hook",
    [
        "get_requires_for_build_wheel",
        "get_requires_for_build_editable",
        "get_requires_for_build_sdist",
        "build_sdist",
        pytest.param(
            "prepare_metadata_for_build_wheel", marks=pytest.mark.req("SP-ASHIBA-016")
        ),
        pytest.param(
            "prepare_metadata_for_build_editable",
            marks=pytest.mark.req("SP-ASHIBA-016"),
        ),
    ],
)
def test_query_and_sdist_delegate_failure_restores_caller_environment(
    project,
    tmp_path,
    monkeypatch,
    hook,
):
    """A backend/plugin failure cannot leak temporary environment changes."""

    def failed(*args, **kwargs):
        os.environ["ASHIBA_FIXTURE_TEMPORARY"] = "temporary"
        os.environ.pop("PATH", None)
        raise RuntimeError("external backend/plugin failed")

    if hook.startswith("prepare_metadata_for_build_"):
        from scikit_build_core.build import wheel

        monkeypatch.setattr(wheel, "_build_wheel_impl_impl", failed)
    else:
        monkeypatch.setattr(delegate, hook, failed)
    previous = dict(os.environ)
    with pytest.raises(RuntimeError, match="external backend/plugin failed"):
        if hook == "build_sdist":
            getattr(build, hook)(str(tmp_path / "sdist"))
        elif hook.startswith("prepare_metadata_for_build_"):
            getattr(build, hook)(str(tmp_path / "metadata"))
        else:
            getattr(build, hook)()
    assert_environment_restored(previous)


@pytest.mark.req("SP-ASHIBA-015")
def test_project_build_directory_is_preserved(native_project, tmp_path):
    """The build directory declared in pyproject persists after a wheel build."""
    directory = tmp_path / "project-native"
    pyproject = native_project / "pyproject.toml"
    pyproject.write_text(
        pyproject.read_text().replace(
            "[tool.scikit-build]\n",
            f"[tool.scikit-build]\nbuild-dir = {json.dumps(str(directory))}\n",
        )
    )
    name = build.build_wheel(str(tmp_path / "dist"))
    assert (tmp_path / "dist" / name).is_file()
    assert (directory / "CMakeCache.txt").is_file()
    assert list((tmp_path / "output").rglob("conan_toolchain.cmake"))


@pytest.mark.req("SP-ASHIBA-013")
@pytest.mark.req("SP-ASHIBA-015")
def test_project_toolchain_definition_avoids_second_install(
    native_project,
    tmp_path,
    monkeypatch,
):
    """A project-level toolchain definition is reused without another install."""
    result = build.prepare(
        replace(
            build.load_settings(native_project),
            conf={"&:tools.cmake.cmaketoolchain:generator": "Ninja"},
        )
    )
    pyproject = native_project / "pyproject.toml"
    pyproject.write_text(
        pyproject.read_text().replace(
            "[tool.scikit-build]\n",
            "[tool.scikit-build]\ncmake.define.CMAKE_TOOLCHAIN_FILE = "
            + json.dumps(str(result.toolchain))
            + "\n",
        )
    )
    for name in set(os.environ) - result.environment.keys():
        monkeypatch.delenv(name)
    for name, value in result.environment.items():
        monkeypatch.setenv(name, value)
    calls = observe_processes(monkeypatch)
    name = build.build_wheel(str(tmp_path / "dist"))
    assert (tmp_path / "dist" / name).is_file()
    assert result.toolchain.is_file()
    assert not any(isinstance(c, list) and Path(c[0]).stem == "conan" for c in calls)


def sdist_members(path):
    """Read data and tar metadata without dropping any original archive entries."""
    with tarfile.open(path) as archive:
        return {
            member.name: (
                member.type,
                member.mode,
                member.mtime,
                member.uid,
                member.gid,
                member.uname,
                member.gname,
                member.linkname,
                member.pax_headers,
                archive.extractfile(member).read() if member.isfile() else None,
            )
            for member in archive
        }


def saved_files(archive, name):
    """Read the two separate trees from a single bundled cache archive."""
    root = archive.getnames()[0].split("/", 1)[0]
    prefix = f"{root}/ashiba-recipes/{name}/"
    members = [m for m in archive if m.name.startswith(prefix)]
    assert [m.name for m in members] == [prefix + "recipe.tgz"]
    assert members[0].isfile()
    with tarfile.open(fileobj=archive.extractfile(members[0]), mode="r:gz") as cache:
        listing = json.load(cache.extractfile("pkglist.json"))
        (recipe,) = listing
        assert recipe.split("/")[0] == name
        (entry,) = listing[recipe]["revisions"].values()
        assert not entry.get("packages")
        folder = entry["recipe_folder"] + "/"
        return {
            m.name.removeprefix(folder): cache.extractfile(m).read()
            for m in cache
            if m.isfile() and m.name != "pkglist.json"
        }


def seed_conan(root):
    """Check the pinned CLI for the Conan home that holds the recipe export."""
    return checked_conan(
        "2.34.0",
        root / "seed-output",
        environ={**os.environ, "CONAN_HOME": str(root / "seed-home")},
    )


@pytest.fixture(scope="session")
def recipe_project_template(tmp_path_factory):
    """Export a recipe and archive its source once, in the test directory's layout."""
    root = tmp_path_factory.mktemp("recipe-project")
    conan = seed_conan(root)
    source = root / "recipes" / "sdk"
    source.mkdir(parents=True)
    (source / "conanfile.py").write_text(
        "from conan import ConanFile\nclass SDK(ConanFile):\n"
        '    name = "sdk"\n    exports = "RECIPES-NOTICE", "patches/*"\n'
    )
    license_file = Path(__file__).resolve().parents[1] / "LICENSE"
    shutil.copyfile(license_file, source / "RECIPES-NOTICE")
    (source / "conandata.yml").write_text("sources: {}\n")
    (source / "patches").mkdir()
    (source / "patches" / "fix.patch").write_text("fixture patch\n")
    (source / "not-exported.txt").write_text("must not enter the sdist\n")
    reference = conan.export_recipe(source, "sdk/1.2.3#" + "0" * 32)
    folder = conan.recipe_folder(reference)
    with tarfile.open(root / "recipes.tgz", "w:gz") as destination:
        destination.add(license_file, arcname="LICENSE")
        destination.add(source, arcname="recipes/sdk")
    contents = {
        p.relative_to(folder).as_posix(): p.read_bytes()
        for p in folder.rglob("*")
        if p.is_file()
    }
    return root, reference, contents, folder.relative_to(root)


@pytest.fixture
def recipe_project(recipe_project_template, project, tmp_path):
    """An archive contains the exact Conan export plus a file Conan does not export.

    The test gets its own copy of the recipe source, the archive and the Conan home
    with the export. Conan stores export paths relative to the cache, so the
    path found by the CLI in the template also locates the test's own copy.
    """
    template, reference, contents, relative_export = recipe_project_template
    shutil.copytree(template, tmp_path, symlinks=True, dirs_exist_ok=True)
    archive = tmp_path / "recipes.tgz"
    (project / "conanfile.py").write_text("# consumer\n")
    (project / "conan.lock").write_text(json.dumps({"requires": [reference]}))
    (project / "profile").write_text("[settings]\n")
    import hashlib

    with (project / "pyproject.toml").open("a") as stream:
        # Deliberately select output inside the source tree. The sdist hook must
        # stage recipes in temporary storage instead of creating this directory.
        stream.write(
            '[tool.ashiba.purposes.wheel]\noutput = "source-output"\n'
            "[tool.ashiba.recipes]\n"
            f"location = {json.dumps(str(archive))}\n"
            f'sha256 = "{hashlib.sha256(archive.read_bytes()).hexdigest()}"\n'
            'names = ["sdk"]\ninclude-sdist = true\n'
        )
    return tmp_path / relative_export, reference, contents, archive


@pytest.mark.req("SP-ASHIBA-017")
@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-054")
def test_sdist_uses_the_wrapper_recipe_declaration_from_an_install_setting(
    project, recipe_project, tmp_path, monkeypatch
):
    """A wrapper can retain its recipe declaration for sdist creation after loading."""
    _, _, contents, archive = recipe_project
    monkeypatch.setenv("CONAN_HOME", str(tmp_path / "seed-home"))
    config = project / "pyproject.toml"
    config.write_text(
        config.read_text()
        .split("[tool.ashiba.recipes]")[0]
        .replace("[tool.ashiba]\n", '[tool.ashiba]\nrecipes = "missing.json"\n')
    )
    settings = build.load_settings(
        config,
        overrides={
            "stage": "install",
            "mode": "offline",
            "recipes": {
                "location": str(archive),
                "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
                "names": ["sdk"],
                "include-sdist": True,
            },
        },
    )
    archive.unlink()
    output = tmp_path / "sdist"
    name = build.Backend(settings=settings).build_sdist(output)
    with tarfile.open(output / name) as sdist:
        assert saved_files(sdist, "sdk")["e/conanfile.py"] == contents["conanfile.py"]


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-034")
@pytest.mark.req("SP-ASHIBA-063")
@pytest.mark.parametrize("cached", [False, True], ids=["from-archive", "from-cache"])
@pytest.mark.parametrize("binding", ["default", "object", "callable"])
def test_sdist_bundles_locked_cache_exports_without_changing_source(
    project, recipe_project, tmp_path, monkeypatch, cached, binding
):
    """A real sdist restores complete locked recipes in a fresh home."""
    _, reference, contents, original_archive = recipe_project
    target_home = tmp_path / ("seed-home" if cached else "build-home")
    monkeypatch.setenv("CONAN_HOME", str(target_home))
    if cached:
        # Cache reuse must not depend on reading the archive.
        original_archive.write_bytes(b"archive must not be opened")
    baseline = delegate.build_sdist(str(tmp_path / "baseline"))
    original_members = sdist_members(tmp_path / "baseline" / baseline)
    before = {
        p.relative_to(project): p.read_bytes() if p.is_file() else None
        for p in project.rglob("*")
    }
    calls = observe_processes(monkeypatch)
    previous = dict(os.environ)
    if binding == "default":
        hook = build.build_sdist
    else:
        settings = build.load_settings(project)
        backend = build.Backend(
            settings=(lambda config: settings) if binding == "callable" else settings
        )
        hook = backend.build_sdist
    name = hook(str(tmp_path / "sdist"))
    path = tmp_path / "sdist" / name
    members = sdist_members(path)
    assert {n: members[n] for n in original_members} == original_members
    root = name.removesuffix(".tar.gz")
    with tarfile.open(path) as archive:
        included = saved_files(archive, "sdk")
    target_conan = checked_conan(
        "2.34.0",
        tmp_path / "check-output",
        environ={**os.environ, "CONAN_HOME": str(target_home)},
    )
    folder = target_conan.recipe_folder(reference)
    assert (folder / "conanmanifest.txt").is_file()
    assert included == {
        "e/" + p.relative_to(folder).as_posix(): p.read_bytes()
        for p in folder.rglob("*")
        if p.is_file()
    }
    assert {k: v for k, v in included.items() if k != "e/conanmanifest.txt"} == {
        "e/" + n: data for n, data in contents.items() if n != "conanmanifest.txt"
    }
    assert sum(c[1] == "export" for c in calls) == int(not cached)
    assert sum(c[1:3] == ["cache", "save"] and "--no-source" in c for c in calls) == 1
    calls.clear()
    assert len(members) > len(original_members)
    assert before == {
        p.relative_to(project): p.read_bytes() if p.is_file() else None
        for p in project.rglob("*")
    }
    assert not any(
        c[1] in ("install", "source") or Path(c[0]).stem == "gh" for c in calls
    )
    assert_environment_restored(previous)
    extracted = tmp_path / "unpacked"
    with tarfile.open(path) as archive:
        archive.extractall(extracted, filter="data")
    original_archive.unlink()
    unpacked = extracted / root
    from dataclasses import replace

    settings = build.load_settings(unpacked)
    result = build.prepare(
        replace(
            settings,
            stage="recipes",
            output=tmp_path / "rebuilt-output",
            conan_home=tmp_path / "fresh-home",
            package_storage=tmp_path / "fresh-packages",
        )
    )
    assert result.recipe_references == (reference,)
    assert (
        result.recipe_folders["sdk"] / "patches/fix.patch"
    ).read_text() == "fixture patch\n"
    assert not any(
        c[1] in ("source", "export") or Path(c[0]).stem == "gh" for c in calls
    )
    assert sum(c[1:3] == ["cache", "restore"] for c in calls) == 2


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.parametrize(
    "cached",
    [
        pytest.param(False, id="from-archive"),
        pytest.param(True, id="from-cache", marks=pytest.mark.req("SP-ASHIBA-008")),
    ],
)
def test_sdist_preserves_recipe_notice_when_prepared_in_a_fresh_home(
    recipe_project, tmp_path, monkeypatch, cached
):
    """An sdist preserves the exported notice when it restores the locked recipe."""
    _, reference, _, original_archive = recipe_project
    notice = "RECIPES-NOTICE"
    with tarfile.open(original_archive) as archive:
        license_bytes = archive.extractfile("LICENSE").read()
        assert archive.extractfile(f"recipes/sdk/{notice}").read() == license_bytes

    monkeypatch.setenv(
        "CONAN_HOME", str(tmp_path / ("seed-home" if cached else "build-home"))
    )
    if cached:
        original_archive.write_bytes(b"cache reuse must not read this archive")
    name = build.build_sdist(str(tmp_path / "sdist"))
    root = name.removesuffix(".tar.gz")
    unpacked = tmp_path / "unpacked"
    with tarfile.open(tmp_path / "sdist" / name) as archive:
        assert saved_files(archive, "sdk")["e/" + notice] == license_bytes
        archive.extractall(unpacked, filter="data")
    original_archive.unlink()

    fresh_home = tmp_path / "fresh-home"
    fresh_packages = tmp_path / "fresh-packages"
    result = build.prepare(
        replace(
            build.load_settings(unpacked / root),
            stage="recipes",
            output=tmp_path / "rebuilt-output",
            conan_home=fresh_home,
            package_storage=fresh_packages,
        )
    )
    assert result.recipe_references == (reference,)
    assert (result.recipe_folders["sdk"] / notice).read_bytes() == license_bytes
    fresh = checked_conan(
        "2.34.0",
        result.output,
        environ={**result.environment, "CONAN_HOME": str(fresh_home)},
    )
    export_folder = fresh.recipe_folder(reference).resolve()
    assert export_folder.is_relative_to(fresh_packages.resolve())


@pytest.mark.req("SP-ASHIBA-018")
def test_sdist_bundles_user_only_references_for_preparation_in_a_fresh_cache(
    project, recipe_project, tmp_path, monkeypatch
):
    """A bundled user-only recipe matches the lock without its original archive."""
    conan = seed_conan(tmp_path)
    _, _, _, original_archive = recipe_project
    reference = conan.export_recipe(
        tmp_path / "recipes" / "sdk", "sdk/1.2.3@sync-dev-org#" + "0" * 32
    )
    (project / "conan.lock").write_text(json.dumps({"requires": [reference]}))
    monkeypatch.setenv("CONAN_HOME", str(tmp_path / "build-home"))
    calls = observe_processes(monkeypatch)
    name = build.build_sdist(str(tmp_path / "sdist"))
    assert any(command[1] == "export" for command in calls)
    extracted = tmp_path / "unpacked"
    with tarfile.open(tmp_path / "sdist" / name) as archive:
        archive.extractall(extracted, filter="data")
    original_archive.unlink()
    unpacked = extracted / name.removesuffix(".tar.gz")
    from dataclasses import replace

    calls.clear()
    result = build.prepare(
        replace(
            build.load_settings(unpacked),
            stage="recipes",
            output=tmp_path / "rebuilt-output",
            conan_home=tmp_path / "fresh-home",
            package_storage=tmp_path / "fresh-packages",
        )
    )
    assert result.recipe_references == (reference,)
    assert (
        result.recipe_folders["sdk"] / "patches/fix.patch"
    ).read_text() == "fixture patch\n"
    fresh = checked_conan(
        "2.34.0",
        tmp_path / "check-output",
        environ={**os.environ, "CONAN_HOME": str(tmp_path / "fresh-home")},
    )
    assert fresh.recipe_cached(reference)
    assert any(command[1:3] == ["cache", "restore"] for command in calls)
    assert not any(
        command[1] in ("export", "source", "install") or Path(command[0]).stem == "gh"
        for command in calls
    )


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.parametrize("declaration", [False, True])
def test_sdist_without_inclusion_is_the_unmodified_backend_archive(
    project, tmp_path, monkeypatch, declaration
):
    """No inclusion request leaves the backend archive bytes and behavior unchanged."""
    if declaration:
        with (project / "pyproject.toml").open("a") as stream:
            stream.write("[tool.ashiba.recipes]\ninclude-sdist = false\n")
    calls = observe_processes(monkeypatch)
    baseline = delegate.build_sdist(str(tmp_path / "baseline"))
    name = build.build_sdist(str(tmp_path / "sdist"))
    assert (tmp_path / "sdist" / name).read_bytes() == (
        tmp_path / "baseline" / baseline
    ).read_bytes()
    assert calls == []


@pytest.mark.req("SP-ASHIBA-017")
@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.parametrize("binding", ["object", "callable"])
@pytest.mark.parametrize("case", ["valid", "missing-lock", "relative-home", "no-cli"])
def test_wrapper_selecting_no_recipe_names_preserves_the_backend_archive(
    project, recipe_project, tmp_path, monkeypatch, binding, case
):
    """A wrapper selecting no recipes gets the original sdist without using Conan."""
    home = Path("relative-home") if case == "relative-home" else tmp_path / "new-home"
    monkeypatch.setenv("CONAN_HOME", str(home))
    monkeypatch.setenv("ASHIBA_PACKAGE_STORAGE", str(tmp_path / "packages"))
    settings = build.load_settings(project)
    empty = replace(settings, recipes=replace(settings.recipes, names=()))
    if case == "missing-lock":
        empty = replace(empty, lockfile=tmp_path / "absent.lock")
    if case == "no-cli":
        monkeypatch.setenv("PATH", str(tmp_path / "no-tools"))
    backend = build.Backend(settings=empty if binding == "object" else lambda _: empty)
    baseline = delegate.build_sdist(str(tmp_path / "baseline"))
    calls = observe_processes(monkeypatch)
    name = backend.build_sdist(tmp_path / "sdist")
    assert (tmp_path / "sdist" / name).read_bytes() == (
        tmp_path / "baseline" / baseline
    ).read_bytes()
    assert calls == []
    assert not (home / "global.conf").exists()
    assert not home.exists()


@pytest.mark.req("SP-ASHIBA-017")
@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-054")
@pytest.mark.parametrize("wrapper_settings", [False, True], ids=["default", "wrapper"])
@pytest.mark.parametrize("include", ["false", '"false"'], ids=["boolean", "string"])
def test_sdist_default_and_wrapper_use_the_same_recipe_inclusion_flag(
    project, tmp_path, monkeypatch, wrapper_settings, include
):
    """A disabled bundle needs only the boolean, even with wrapper settings."""
    (project / "conanfile.py").write_text("# consumer\n")
    (project / "conan.lock").write_text('{"requires": []}')
    (project / "profile").write_text("[settings]\n")
    config = project / "pyproject.toml"
    with config.open("a") as file:
        file.write(f"[tool.ashiba.recipes]\ninclude-sdist = {include}\n")
    backend = build.Backend(
        settings=build.load_settings(config) if wrapper_settings else None
    )
    calls = observe_processes(monkeypatch)
    output = tmp_path / "sdist"
    if include == "false":
        name = backend.build_sdist(output)
        with tarfile.open(output / name) as archive:
            assert any(
                entry.endswith("/pyproject.toml") for entry in archive.getnames()
            )
            assert not any("/ashiba-recipes/" in entry for entry in archive.getnames())
    else:
        with pytest.raises(AshibaError) as caught:
            backend.build_sdist(output)
        assert "include-sdist" in caught.value.reason
        assert "boolean" in caught.value.reason
        assert caught.value.next_action
        assert not output.exists()
    assert calls == []


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-008")
@pytest.mark.req("SP-ASHIBA-034")
@pytest.mark.parametrize("cached", [False, True], ids=["from-archive", "from-cache"])
def test_sdist_bundles_export_sources_and_restores_the_locked_revision(
    project, recipe_project, tmp_path, monkeypatch, cached
):
    """Exports and export sources retain their paths and revision in a fresh cache."""
    from dataclasses import replace

    conan = seed_conan(tmp_path)
    _, _, _, original_archive = recipe_project
    source = tmp_path / "recipes" / "sdk"
    with (source / "conanfile.py").open("a") as stream:
        stream.write('    exports_sources = "sources/*", "patches/*"\n')
    sources = source / "sources"
    sources.mkdir()
    (sources / "redist.json").write_text('{"source": "fixture"}\n')
    (sources / "prepare.sh").write_text("#!/bin/sh\nexit 0\n")
    (sources / "prepare.sh").chmod(0o755)
    reference = conan.export_recipe(source, "sdk/1.2.3#" + "0" * 32)
    with tarfile.open(original_archive, "w:gz") as archive:
        archive.add(source, arcname="recipes/sdk")
    config = project / "pyproject.toml"
    text = config.read_text()
    text = text.replace(
        next(line for line in text.splitlines() if line.startswith("sha256 =")),
        f'sha256 = "{hashlib.sha256(original_archive.read_bytes()).hexdigest()}"',
    )
    config.write_text(text)
    (project / "conan.lock").write_text(json.dumps({"requires": [reference]}))
    monkeypatch.setenv(
        "CONAN_HOME", str(tmp_path / ("seed-home" if cached else "build-home"))
    )
    if cached:
        original_archive.write_bytes(b"cache reuse must not read this archive")
    baseline = delegate.build_sdist(str(tmp_path / "baseline"))
    original_members = sdist_members(tmp_path / "baseline" / baseline)
    before = {
        p.relative_to(project): p.read_bytes() if p.is_file() else None
        for p in project.rglob("*")
    }
    calls = observe_processes(monkeypatch)
    name = build.build_sdist(str(tmp_path / "sdist"))
    path = tmp_path / "sdist" / name
    members = sdist_members(path)
    assert {n: members[n] for n in original_members} == original_members
    root = name.removesuffix(".tar.gz")
    prefix = root + "/ashiba-recipes/sdk/"
    timestamp = members[root + "/PKG-INFO"][2]
    assert members[prefix + "recipe.tgz"][1:7] == (0o644, timestamp, 0, 0, "", "")
    with tarfile.open(path) as archive:
        files = saved_files(archive, "sdk")
        for relative in ("conanfile.py", "conandata.yml", "patches/fix.patch"):
            assert files["e/" + relative] == (source / relative).read_bytes()
        for relative in (
            "patches/fix.patch",
            "sources/redist.json",
            "sources/prepare.sh",
        ):
            assert files["es/" + relative] == (source / relative).read_bytes()
        assert "e/not-exported.txt" not in files
        archive.extractall(tmp_path / "unpacked", filter="data")
    assert before == {
        p.relative_to(project): p.read_bytes() if p.is_file() else None
        for p in project.rglob("*")
    }
    original_archive.unlink()
    settings = build.load_settings(tmp_path / "unpacked" / root)
    result = build.prepare(
        replace(
            settings,
            stage="recipes",
            output=tmp_path / "rebuilt-output",
            conan_home=tmp_path / "fresh-home",
            package_storage=tmp_path / "fresh-packages",
        )
    )
    assert result.recipe_references == (reference,)
    fresh = checked_conan("2.34.0", result.output, environ=result.environment)
    assert fresh.recipe_cached(reference)
    assert (result.recipe_folders["sdk"] / "sources/redist.json").read_bytes() == (
        sources / "redist.json"
    ).read_bytes()
    script = fresh.recipe_source_folder(reference) / "sources/prepare.sh"
    assert bool(script.stat().st_mode & 0o111) == (os.name != "nt")
    assert sum(c[1] == "export" for c in calls) == int(not cached)
    assert not any(
        c[1] in ("install", "source") or Path(c[0]).stem == "gh" for c in calls
    )


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-040")
def test_quiet_sdist_round_trip_without_export_sources(
    recipe_project, tmp_path, monkeypatch
):
    """A quiet build and reader can populate empty caches without export sources."""
    _, locked, contents, original = recipe_project
    monkeypatch.setenv("CONAN_LOG_LEVEL", "quiet")
    monkeypatch.setenv("CONAN_HOME", str(tmp_path / "writer"))
    output = tmp_path / "sdist"
    name = build.build_sdist(output)
    original.unlink()
    with tarfile.open(output / name) as package:
        package.extractall(tmp_path / "unpacked", filter="data")
    unpacked = tmp_path / "unpacked" / name.removesuffix(".tar.gz")
    settings = build.load_settings(unpacked, overrides={"stage": "recipes"})
    result = build.prepare(replace(settings, conan_home=tmp_path / "reader"))
    assert result.recipe_references == (locked,)
    assert (result.recipe_folders["sdk"] / "conanfile.py").read_bytes() == (
        contents["conanfile.py"]
    )
    assert not (result.output / "logs").exists()


def restore_distinct_trees(tmp_path, conan, reference):
    """Restore both trees before requesting a combined folder for a wrapper."""
    output = tmp_path / "sdist"
    name = build.build_sdist(output)
    with tarfile.open(output / name) as archive:
        archive.extractall(tmp_path / "unpacked", filter="data")
    unpacked = tmp_path / "unpacked" / name.removesuffix(".tar.gz")
    settings = replace(
        build.load_settings(unpacked),
        stage="recipes",
        output=tmp_path / "out",
        conan_home=tmp_path / "reader",
    )
    result = build.prepare(
        replace(settings, recipes=replace(settings.recipes, include_sdist=False))
    )
    fresh = checked_conan("2.34.0", result.output, environ=result.environment)
    assert result.recipe_references == (reference,)
    assert recipe_trees(fresh, reference) == recipe_trees(conan, reference)
    return settings


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-017")
@pytest.mark.req("SP-ASHIBA-012")
@pytest.mark.parametrize("conflict", ["patches/fix.patch", "conanmanifest.txt"])
def test_sdist_preserves_different_export_and_export_source_contents(
    project, recipe_project, tmp_path, monkeypatch, conflict
):
    """The two cache trees can share a path even when a wrapper cannot merge them."""
    conan = seed_conan(tmp_path)
    _, _, _, original_archive = recipe_project
    source = tmp_path / "recipes" / "sdk"
    with (source / "conanfile.py").open("a") as stream:
        stream.write(
            "    def export_sources(self):\n"
            "        from conan.tools.files import save\n"
            "        import os\n"
            "        save(self, os.path.join(self.export_sources_folder,\n"
            f'             "{conflict}"), "different patch\\n")\n'
        )
    reference = conan.export_recipe(source, "sdk/1.2.3#" + "0" * 32)
    (project / "conan.lock").write_text(json.dumps({"requires": [reference]}))
    original_archive.write_bytes(b"cache reuse must not read this archive")
    monkeypatch.setenv("CONAN_HOME", conan.environment["CONAN_HOME"])
    calls = observe_processes(monkeypatch)
    settings = restore_distinct_trees(tmp_path, conan, reference)
    with pytest.raises(AshibaError) as caught:
        build.prepare(settings)
    error = caught.value
    assert "sdk" in error.reason
    assert conflict in error.reason
    assert error.operation and error.next_action
    assert not any(c[1] in ("install", "source") for c in calls)


@pytest.mark.req("SP-ASHIBA-018")
def test_sdist_preserves_matching_recipe_symlinks_and_the_locked_revision(
    project, recipe_project, tmp_path, monkeypatch
):
    """Both cache trees retain the original link text after sdist extraction."""
    from dataclasses import replace

    conan = seed_conan(tmp_path)
    _, _, _, original_archive = recipe_project
    source = tmp_path / "recipes" / "sdk"
    with (source / "conanfile.py").open("a") as stream:
        stream.write(
            '    exports = "dangling-link", "directory-link", "target/*"\n'
            '    exports_sources = (*exports, "source-only-link")\n'
        )
    (source / "target").mkdir()
    (source / "target" / "data.txt").write_text("fixture\n")
    links = {
        "dangling-link": "./missing-target",
        "directory-link": "./target",
        "source-only-link": "./missing-source-target",
    }
    for name, target in links.items():
        (source / name).symlink_to(target, target_is_directory=name == "directory-link")
    reference = conan.export_recipe(source, "sdk/1.2.3#" + "0" * 32)
    (project / "conan.lock").write_text(json.dumps({"requires": [reference]}))
    original_archive.write_bytes(b"cache reuse must not read this archive")
    monkeypatch.setenv("CONAN_HOME", conan.environment["CONAN_HOME"])
    name = build.build_sdist(str(tmp_path / "sdist"))
    root = name.removesuffix(".tar.gz")
    with tarfile.open(tmp_path / "sdist" / name) as archive:
        archive.extractall(tmp_path / "unpacked", filter="data")
    unpacked = tmp_path / "unpacked" / root
    original_archive.unlink()
    result = build.prepare(
        replace(
            build.load_settings(unpacked),
            stage="recipes",
            output=tmp_path / "rebuilt-output",
            conan_home=tmp_path / "fresh-home",
            package_storage=tmp_path / "fresh-packages",
        )
    )
    fresh = checked_conan("2.34.0", result.output, environ=result.environment)
    assert fresh.recipe_cached(reference)
    assert result.recipe_references == (reference,)
    export = fresh.recipe_folder(reference)
    sources = fresh.recipe_source_folder(reference, export=export)
    for relative, target in links.items():
        assert os.readlink(sources / relative) == target
        if relative != "source-only-link":
            assert os.readlink(export / relative) == target


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-012")
@pytest.mark.req("SP-ASHIBA-017")
@pytest.mark.parametrize("conflict", ["different-link", "link-file", "link-directory"])
def test_sdist_preserves_different_links_in_separate_recipe_trees(
    project, recipe_project, tmp_path, monkeypatch, conflict
):
    """Different links remain distinct in the sdist and conflict in a merged folder."""
    conan = seed_conan(tmp_path)
    _, _, _, original_archive = recipe_project
    source = tmp_path / "recipes" / "sdk"
    if conflict == "link-directory":
        (source / "payload").mkdir()
        (source / "payload" / "data.txt").write_text("fixture\n")
        link_target = "./payload"
        extra_export = "payload/*"
        create_source = '        (folder / "shared").mkdir()\n'
    else:
        (source / "payload.txt").write_text("fixture\n")
        link_target = "./payload.txt"
        extra_export = "payload.txt"
        create_source = (
            '        (folder / "shared").symlink_to("payload.txt")\n'
            if conflict == "different-link"
            else '        (folder / "shared").write_text("fixture\\n")\n'
        )
    (source / "shared").symlink_to(
        link_target, target_is_directory=conflict == "link-directory"
    )
    with (source / "conanfile.py").open("a") as stream:
        stream.write(
            f'    exports = "shared", {extra_export!r}\n'
            f"    exports_sources = {extra_export!r}\n"
            "    def export_sources(self):\n"
            "        from pathlib import Path\n"
            "        folder = Path(self.export_sources_folder)\n" + create_source
        )
    reference = conan.export_recipe(source, "sdk/1.2.3#" + "0" * 32)
    (project / "conan.lock").write_text(json.dumps({"requires": [reference]}))
    original_archive.write_bytes(b"cache reuse must not read this archive")
    monkeypatch.setenv("CONAN_HOME", conan.environment["CONAN_HOME"])
    settings = restore_distinct_trees(tmp_path, conan, reference)
    with pytest.raises(AshibaError) as caught:
        build.prepare(settings)
    assert caught.value.operation == "bundle sdist recipes"
    assert "sdk" in caught.value.reason and "shared" in caught.value.reason
    assert caught.value.next_action


@pytest.mark.req("SP-ASHIBA-013")
@pytest.mark.req("SP-ASHIBA-015")
@pytest.mark.parametrize("source", ["cmake.args", "CMAKE_ARGS"])
@pytest.mark.parametrize("form", ["joined", "separate", "typed", "separate-typed"])
def test_cmake_argument_toolchain_is_used_without_another_install(
    native_project,
    tmp_path,
    monkeypatch,
    source,
    form,
):
    """CMake arguments reuse the caller's toolchain, including typed/split defines."""
    prepared = build.prepare(
        replace(
            build.load_settings(native_project),
            conf={"&:tools.cmake.cmaketoolchain:generator": "Ninja"},
        )
    )
    # Keep the caller's host tools: a supplied toolchain exempts this build
    # from preparing CMake/Ninja through Conan.
    monkeypatch.setenv("ASHIBA_FIXTURE_ENV", "from-conan")
    for tool in ("cmake", "ninja"):
        assert (
            not Path(shutil.which(tool))
            .resolve()
            .is_relative_to(prepared.package_storage)
        )
    toolchain = tmp_path / "caller toolchain.cmake"
    toolchain.write_text(
        f'include("{prepared.toolchain.as_posix()}")\n'
        'set(ASHIBA_CALLER_TOOLCHAIN "from-args" CACHE STRING "")\n'
    )
    define = "CMAKE_TOOLCHAIN_FILE" + (":FILEPATH" if "typed" in form else "")
    value = f"{define}={toolchain}"
    arguments = ["-D", value] if "separate" in form else ["-D" + value]
    directory = tmp_path / "native"
    config = {"build-dir": str(directory)}
    if source == "cmake.args":
        config[source] = arguments
    else:
        monkeypatch.setenv(source, shlex.join(arguments))
    calls = observe_processes(monkeypatch)
    name = build.build_wheel(str(tmp_path / "dist"), config)
    assert (tmp_path / "dist" / name).is_file()
    assert sum(isinstance(c, list) and c[1:2] == ["install"] for c in calls) == 0
    cache = (directory / "CMakeCache.txt").read_text()
    assert "ASHIBA_CALLER_TOOLCHAIN:STRING=from-args" in cache
    assert toolchain.is_file()


@pytest.mark.req("SP-ASHIBA-005")
@pytest.mark.req("SP-ASHIBA-012")
@pytest.mark.req("SP-ASHIBA-013")
@pytest.mark.parametrize("omitted", ["cmake", "ninja", "both"])
def test_preparation_rejects_host_native_tools_outside_conan_packages(
    native_project,
    tmp_path,
    monkeypatch,
    omitted,
):
    """A host tool cannot replace a missing tool requirement in a Conan build."""
    recipe = native_project / "conanfile.py"
    if omitted == "both":
        declaration = ""
    else:
        retained = "ninja" if omitted == "cmake" else "cmake"
        declaration = f'    tool_requires = "{retained}/1.0"\n'
    recipe.write_text(
        recipe.read_text().replace(
            '    tool_requires = "cmake/1.0", "ninja/1.0"\n',
            declaration,
        )
    )
    for name in ("cmake", "ninja"):
        executable = shutil.which(name)
        assert executable
        assert not Path(executable).resolve().is_relative_to(tmp_path / "home" / "p")
    # Keep the fixture's unrelated CMake environment guard satisfied even when
    # no tool package contributes an environment variable.
    monkeypatch.setenv("ASHIBA_FIXTURE_ENV", "from-conan")
    previous = dict(os.environ)
    directory = tmp_path / "native"
    with pytest.raises(AshibaError) as caught:
        build.build_wheel(str(tmp_path / "dist"), {"build-dir": str(directory)})
    assert "tool_requires" in caught.value.next_action
    assert "CMake" in caught.value.next_action
    assert "Ninja" in caught.value.next_action
    assert list((tmp_path / "output").rglob("conan_toolchain.cmake"))
    assert not (directory / "CMakeCache.txt").exists()
    assert_environment_restored(previous)


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-012")
@pytest.mark.parametrize("difference", ["version", "revision"])
def test_sdist_rejects_different_locked_references_before_creating_archive(
    project, recipe_project, tmp_path, monkeypatch, difference
):
    """A cache with two locked recipes cannot produce an incomplete successful sdist."""
    conan = seed_conan(tmp_path)
    _, first, _, _ = recipe_project
    source = tmp_path / "recipes" / "sdk"
    if difference == "revision":
        with (source / "conanfile.py").open("a") as stream:
            stream.write("# other revision\n")
    version = "2.0" if difference == "version" else "1.2.3"
    second = conan.export_recipe(source, f"sdk/{version}#" + "0" * 32)
    assert (first.split("#")[1] == second.split("#")[1]) is (difference == "version")
    (project / "conan.lock").write_text(
        json.dumps({"requires": [first], "build_requires": [second]})
    )
    monkeypatch.setenv("CONAN_HOME", conan.environment["CONAN_HOME"])
    calls = observe_processes(monkeypatch)
    output = tmp_path / "sdist"
    with pytest.raises(AshibaError) as caught:
        build.build_sdist(str(output))
    error = caught.value
    assert error.operation == "read recipe lock"
    assert "sdk" in error.reason
    assert first in error.reason and second in error.reason
    assert "lock" in error.next_action and "recipes.names" in error.next_action
    assert not any(command[1] in ("export", "install", "source") for command in calls)
    assert not any(Path(command[0]).stem == "gh" for command in calls)
    assert not output.exists()


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.parametrize(
    "python_project", [True, False], ids=["pyproject", "standalone"]
)
def test_hook_and_wheel_command_use_the_same_platform_profiles(
    native_project, tmp_path, monkeypatch, python_project, capsys
):
    """The wheel hook and command select profiles for the actual build platform."""
    current_platform = {
        "linux": "linux-x86_64",
        "win32": "windows-x86_64",
        "darwin": "macos-aarch64",
    }[sys.platform]
    other_platform = "windows-x86_64" if sys.platform == "linux" else "linux-x86_64"
    for name in os.environ:
        if name.startswith("ASHIBA_") and name != "ASHIBA_PACKAGE_STORAGE":
            monkeypatch.delenv(name)
    for role in ("host", "build"):
        (native_project / f"wheel-{role}").write_bytes(
            (native_project / "profile").read_bytes()
        )
    config = native_project / "pyproject.toml"
    contents, inputs = config.read_text().split("[tool.ashiba]\n")
    if python_project:
        prefix = "tool.ashiba."
    else:
        config.write_text(contents)
        config = native_project / "ashiba.toml"
        inputs = 'conan-version = "2.34.0"\n' + inputs
        prefix = ""
    config.write_text(
        (contents + "[tool.ashiba]\n" if python_project else "")
        + inputs
        + (
            f"[{prefix}platforms.{current_platform}]\n"
            f"[{prefix}platforms.{other_platform}]\n"
            'host-profile = "./missing-other-platform-profile"\n'
            f"[{prefix}purposes.wheel.platforms.{current_platform}]\n"
            'host-profile = "./wheel-host"\nbuild-profile = "./wheel-build"\n'
        )
    )
    calls = observe_processes(monkeypatch)
    wheel = build.build_wheel(str(tmp_path / "dist"))
    assert (tmp_path / "dist" / wheel).is_file()
    assert cli.main(["prepare", str(native_project), "--purpose", "wheel"]) == 0
    capsys.readouterr()
    installs = [
        call for call in calls if isinstance(call, list) and call[1:2] == ["install"]
    ]
    assert len(installs) == 2
    for install in installs:
        assert f"--profile:host={native_project / 'wheel-host'}" in install
        assert f"--profile:build={native_project / 'wheel-build'}" in install


@pytest.fixture
def wheel_platforms():
    """Use the host's platform and a second wheel target."""
    host = {
        "linux": "linux-x86_64",
        "win32": "windows-x86_64",
        "darwin": "macos-aarch64",
    }
    return host[sys.platform], host["linux" if sys.platform == "darwin" else "darwin"]


@pytest.mark.req("SP-ASHIBA-009")
@pytest.mark.req("SP-ASHIBA-012")
@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.req("SP-ASHIBA-017")
@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-054")
@pytest.mark.req("SP-ASHIBA-063")
@pytest.mark.parametrize("mode_source", ["file", "environment", "object", "callable"])
@pytest.mark.parametrize("available", ["missing", "cache", "sdist", "checkout"])
def test_offline_sdist_requires_the_cached_recipe(
    project,
    recipe_project,
    wheel_platforms,
    tmp_path,
    monkeypatch,
    mode_source,
    available,
):
    """Only the locked cache export can supply a recipe for an offline sdist."""
    export, reference, contents, recipe_archive = recipe_project
    monkeypatch.delenv("ASHIBA_MODE", raising=False)
    path = project / "pyproject.toml"
    backend = build.Backend()
    if mode_source == "file":
        host, other = wheel_platforms
        with path.open("a") as config:
            config.write(
                f"[tool.ashiba.purposes.wheel.platforms.{host}]\n"
                'mode = "offline"\n'
                f"[tool.ashiba.purposes.wheel.platforms.{other}]\n"
                'mode = "development"\n'
            )
    elif mode_source == "environment":
        path.write_text(
            path.read_text().replace(
                "[tool.ashiba]\n", '[tool.ashiba]\nmode = "release"\n'
            )
        )
        monkeypatch.setenv("ASHIBA_MODE", "offline")
    else:
        monkeypatch.setenv("ASHIBA_MODE", "development")
        settings = build.load_settings(project, overrides={"mode": "offline"})
        backend = build.Backend(
            settings=settings if mode_source == "object" else lambda config: settings
        )
    home = tmp_path / ("seed-home" if available == "cache" else "offline-home")
    monkeypatch.setenv("CONAN_HOME", str(home))
    if available in ("sdist", "checkout"):
        shutil.copytree(export, project / "ashiba-recipes" / "sdk")
    if available == "sdist":
        (project / "PKG-INFO").touch()
    restore_homes = []
    calls = observe_processes(monkeypatch, restore_homes=restore_homes)
    opened = []
    open_archive = tarfile.open

    def observe_archive(name=None, *args, **kwargs):
        if name is not None and Path(name) == recipe_archive:
            opened.append(recipe_archive)
        return open_archive(name, *args, **kwargs)

    monkeypatch.setattr(tarfile, "open", observe_archive)
    output = tmp_path / "sdist"
    if available != "cache":
        with pytest.raises(AshibaError) as caught:
            backend.build_sdist(output)
        assert reference in caught.value.reason
        action = caught.value.next_action
        assert "sdist" in action and "ASHIBA_MODE=development" in action
        if mode_source in ("object", "callable"):
            assert "wrapper" in action and "mode" in action
        assert not output.exists()
    else:
        name = backend.build_sdist(output)
        with tarfile.open(output / name) as archive:
            assert (
                saved_files(archive, "sdk")["e/conanfile.py"]
                == contents["conanfile.py"]
            )
    assert opened == []
    assert not any(
        Path(command[0]).stem == "gh" or command[1] in ("source", "remote", "install")
        for command in calls
    )
    assert not any(c[1] == "export" for c in calls)
    assert home not in restore_homes
    assert len(restore_homes) == (1 if available == "cache" else 0)
    assert all(not path.exists() for path in restore_homes)


@pytest.mark.req("SP-ASHIBA-009")
@pytest.mark.req("SP-ASHIBA-012")
@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-054")
@pytest.mark.parametrize("cache_state", ["empty", "different-revision"])
def test_offline_recipe_stage_requires_the_exact_cached_revision(
    project, recipe_project, tmp_path, monkeypatch, capsys, cache_state
):
    """The recipe stage cannot fill gaps in the offline cache from a local copy."""
    export, reference, _, archive = recipe_project
    local = project / "ashiba-recipes" / "sdk"
    shutil.copytree(export, local)
    monkeypatch.setenv("CONAN_HOME", str(tmp_path / "other-home"))
    if cache_state == "different-revision":
        other = tmp_path / "recipes" / "sdk"
        with (other / "conanfile.py").open("a") as stream:
            stream.write("# different revision\n")
        cache = checked_conan("2.34.0", tmp_path / "other-output")
        assert cache.export_recipe(other, reference) != reference
    archive.unlink()
    settings = build.load_settings(
        project, overrides={"mode": "offline", "stage": "recipes"}
    )
    calls = observe_processes(monkeypatch)
    with pytest.raises(AshibaError) as caught:
        build.prepare(settings)
    assert reference in caught.value.reason
    assert (
        cli.main(["prepare", "--purpose", "wheel", "--offline", "--stage", "recipes"])
        == 1
    )
    message = capsys.readouterr().err
    assert reference in message
    assert "ashiba prepare --mode development --stage recipes" in message
    assert "--purpose" in message and "cache" in message
    if cache_state == "different-revision":
        output = tmp_path / "sdist"
        with pytest.raises(AshibaError) as caught:
            build.Backend(settings=settings).build_sdist(output)
        assert reference in caught.value.reason
        assert not output.exists()
    assert not any(c[1] in ("export", "source") for c in calls)


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.req("SP-ASHIBA-017")
@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-057")
@pytest.mark.parametrize("binding", ["object", "callable"])
def test_wrapper_release_sdist_needs_only_the_selected_recipe_inputs(
    project,
    recipe_project,
    tmp_path,
    monkeypatch,
    selected_conan_with_path_decoy,
    binding,
):
    """A release sdist uses the wrapper's lock, recipes and CLI without binaries."""
    _, _, contents, archive = recipe_project
    selected, search_path, decoy_ran = selected_conan_with_path_decoy
    monkeypatch.setenv("PATH", search_path)
    lock = (project / "conan.lock").rename(tmp_path / "wrapper.lock")
    archive = archive.rename(tmp_path / "wrapper.tgz")
    settings = build.load_settings(
        project,
        overrides={
            "mode": "release",
            "conan-executable": selected,
            "lockfile": lock,
            "recipes": {
                "location": str(archive),
                "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
                "names": ["sdk"],
                "include-sdist": True,
            },
        },
    )
    backend = build.Backend(
        settings=settings if binding == "object" else lambda config: settings
    )
    output = tmp_path / "sdist"
    name = backend.build_sdist(output)
    with tarfile.open(output / name) as package:
        assert saved_files(package, "sdk")["e/conanfile.py"] == contents["conanfile.py"]
    assert not decoy_ran.exists()


@pytest.mark.req("SP-ASHIBA-009")
@pytest.mark.req("SP-ASHIBA-014")
def test_sdist_rejects_conflicting_mode_values_before_starting_conan(
    project, recipe_project, tmp_path, monkeypatch
):
    """The sdist path validates the selected mode as a single choice."""
    monkeypatch.delenv("ASHIBA_MODE", raising=False)
    monkeypatch.setenv("CONAN_HOME", str(tmp_path / "mode-home"))
    path = project / "pyproject.toml"
    path.write_text(
        path.read_text().replace(
            "[tool.ashiba]\n", '[tool.ashiba]\nmode = ["offline", "release"]\n'
        )
    )
    calls = observe_processes(monkeypatch)
    with pytest.raises(AshibaError) as caught:
        build.Backend().build_sdist(tmp_path / "sdist")
    assert "mode" in caught.value.reason
    for mode in ("offline", "release", "development"):
        assert mode in caught.value.next_action
    assert calls == []


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.parametrize("difference", ["revision", "version", "without-inclusion"])
def test_sdist_reports_conflicting_references_across_wheel_platforms(
    project, recipe_project, wheel_platforms, tmp_path, monkeypatch, difference
):
    """A platform cannot lock a bundled name to a different reference."""
    _, reference, _, _ = recipe_project
    host, other = wheel_platforms
    revision = reference.split("#")[1]
    other_reference = (
        f"sdk/2.0#{revision}" if difference == "version" else "sdk/1.2.3#" + "0" * 32
    )
    (project / "other.lock").write_text(
        json.dumps({"build_requires": [other_reference + "%100"]})
    )
    with (project / "pyproject.toml").open("a") as config:
        config.write(
            f"[tool.ashiba.platforms.{host}]\n"
            f"[tool.ashiba.platforms.{other}]\n"
            'lockfile = "other.lock"\n'
        )
        if difference == "without-inclusion":
            config.write("recipes = { include-sdist = false }\n")
    monkeypatch.setenv("CONAN_HOME", str(tmp_path / "seed-home"))
    commands = observe_processes(monkeypatch)
    output = tmp_path / "sdist"

    with pytest.raises(AshibaError) as caught:
        build.build_sdist(output)

    message = caught.value.reason
    for part in ("sdk", host, other, reference, other_reference):
        assert part in message
    assert "lock" in caught.value.next_action
    assert "recipes" in caught.value.next_action
    assert not any(
        command[1] in ("export", "install", "source") for command in commands
    )
    assert not output.exists()


@pytest.fixture(scope="session")
def wheel_recipe_template(tmp_path_factory, recipe_project_template):
    """Create a recipe with export sources in a second verified local archive."""
    root = tmp_path_factory.mktemp("wheel-recipe")
    recipe = root / "recipes" / "accelerator"
    recipe.mkdir(parents=True)
    (recipe / "conanfile.py").write_text(
        "from conan import ConanFile\nclass Accelerator(ConanFile):\n"
        '    name = "accelerator"\n    exports_sources = "*.cpp"\n'
    )
    contents = b"int accelerator() { return 2; }\n"
    (recipe / "accelerator.cpp").write_bytes(contents)
    reference = seed_conan(root).export_recipe(recipe, "accelerator/2.0#" + "0" * 32)
    archive = root / "wheel-recipes.tgz"
    with tarfile.open(archive, "w:gz") as package:
        package.add(recipe, arcname="recipes/accelerator")
        package.add(
            recipe_project_template[0] / "recipes" / "sdk", arcname="recipes/sdk"
        )
    return archive, reference, contents


@pytest.mark.req("SP-ASHIBA-009")
@pytest.mark.req("SP-ASHIBA-012")
@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.parametrize("host_row", [False, True], ids=["no-host", "host-cached"])
def test_offline_sdist_reports_how_to_retry_for_another_platform(
    project,
    recipe_project,
    wheel_platforms,
    wheel_recipe_template,
    tmp_path,
    monkeypatch,
    host_row,
):
    """Retrying the same sdist build prepares a recipe unique to another platform."""
    host, other = wheel_platforms
    archive, reference, _ = wheel_recipe_template
    (project / "other.lock").write_text(json.dumps({"requires": [reference]}))
    with (project / "pyproject.toml").open("a") as config:
        if host_row:
            config.write(f"[tool.ashiba.platforms.{host}]\n")
        config.write(
            f"[tool.ashiba.platforms.{other}]\n"
            'lockfile = "other.lock"\n'
            f"[tool.ashiba.platforms.{other}.recipes]\n"
            f"location = {json.dumps(str(archive))}\n"
            f'sha256 = "{hashlib.sha256(archive.read_bytes()).hexdigest()}"\n'
            'names = ["accelerator"]\ninclude-sdist = true\n'
        )
    monkeypatch.setenv("CONAN_HOME", str(tmp_path / "seed-home"))
    monkeypatch.setenv("ASHIBA_MODE", "offline")
    output = tmp_path / "dist"
    with pytest.raises(AshibaError) as caught:
        build.build_sdist(output)
    error = caught.value
    assert "recipe" in error.operation
    assert other in error.reason and reference in error.reason
    assert (
        "sdist" in error.next_action and "ASHIBA_MODE=development" in error.next_action
    )
    assert "ashiba prepare" not in error.next_action
    assert not output.exists()

    monkeypatch.setenv("ASHIBA_MODE", "development")
    name = build.build_sdist(output)
    with tarfile.open(output / name) as package:
        root = name.removesuffix(".tar.gz")
        assert f"{root}/ashiba-recipes/accelerator/recipe.tgz" in package.getnames()


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.parametrize("occupied", ["ashiba-recipes", "ashiba-recipes/sdk"])
def test_sdist_replaces_a_file_in_the_way_of_a_recipe_directory(
    project, recipe_project, tmp_path, monkeypatch, occupied
):
    """A file at the recipe directory or its parent cannot obstruct extraction."""
    _, _, contents, _ = recipe_project
    path = project / occupied
    path.parent.mkdir(exist_ok=True)
    path.write_text("old file")
    monkeypatch.setenv("CONAN_HOME", str(tmp_path / "seed-home"))
    output = tmp_path / "dist"
    name = build.build_sdist(output)
    with tarfile.open(output / name) as package:
        package.extractall(tmp_path / "extracted", filter="data")
    root = tmp_path / "extracted" / name.removesuffix(".tar.gz")
    recipe = root / "ashiba-recipes" / "sdk" / "recipe.tgz"
    assert recipe.is_file()
    with tarfile.open(output / name) as package:
        assert saved_files(package, "sdk")["e/conanfile.py"] == contents["conanfile.py"]


@pytest.mark.req("SP-ASHIBA-008")
@pytest.mark.req("SP-ASHIBA-018")
def test_sdist_reuses_a_single_archive_for_distinct_wheel_locks(
    project,
    recipe_project_template,
    wheel_recipe_template,
    wheel_platforms,
    tmp_path,
    monkeypatch,
):
    """Both platforms share one verified archive even when neither recipe is cached."""
    host, other = wheel_platforms
    third = ({"linux-x86_64", "windows-x86_64", "macos-aarch64"} - {host, other}).pop()
    archive, other_reference, _ = wheel_recipe_template
    _, reference, _, _ = recipe_project_template
    (project / "conanfile.py").write_text("# consumer\n")
    (project / "profile").write_text("[settings]\n")
    (project / "conan.lock").write_text(json.dumps({"requires": [reference]}))
    (project / "other.lock").write_text(json.dumps({"requires": [other_reference]}))
    archive_setting = (
        f"location = {json.dumps(str(archive))}, "
        f'sha256 = "{hashlib.sha256(archive.read_bytes()).hexdigest()}", '
        "include-sdist = true"
    )
    with (project / "pyproject.toml").open("a") as config:
        config.write(
            f"[tool.ashiba.platforms.{host}]\n"
            f'recipes = {{ {archive_setting}, names = ["sdk"] }}\n'
            f"[tool.ashiba.platforms.{other}]\n"
            'lockfile = "other.lock"\n'
            f'recipes = {{ {archive_setting}, names = ["accelerator"] }}\n'
            f"[tool.ashiba.platforms.{third}]\n"
        )
    monkeypatch.setenv("CONAN_HOME", str(tmp_path / "build-home"))
    opened = []
    open_archive = tarfile.open

    def observe_archive(name=None, *args, **kwargs):
        if name is not None and Path(name) == archive:
            opened.append(archive)
        return open_archive(name, *args, **kwargs)

    monkeypatch.setattr(tarfile, "open", observe_archive)
    output = tmp_path / "sdist"
    name = build.build_sdist(output)
    with tarfile.open(output / name) as package:
        root = name.removesuffix(".tar.gz")
        for recipe in ("sdk", "accelerator"):
            assert (
                package.getnames().count(f"{root}/ashiba-recipes/{recipe}/recipe.tgz")
                == 1
            )
    assert opened == [archive]


@pytest.mark.req("SP-ASHIBA-008")
@pytest.mark.req("SP-ASHIBA-009")
@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-034")
@pytest.mark.req("SP-ASHIBA-053")
@pytest.mark.req("SP-ASHIBA-054")
@pytest.mark.req("SP-ASHIBA-063")
@pytest.mark.req("SP-ASHIBA-017")
@pytest.mark.parametrize(
    ("mode", "binding"),
    [
        ("development", "default"),
        ("offline", "default"),
        ("development", "object"),
        ("development", "callable"),
    ],
)
def test_sdist_bundles_each_wheel_platform_and_rebuilds_without_original_archives(
    project,
    recipe_project,
    wheel_platforms,
    wheel_recipe_template,
    tmp_path,
    monkeypatch,
    mode,
    binding,
):
    """A shared recipe and a platform-specific one survive creation and rebuild."""
    _, shared_reference, _, shared_archive = recipe_project
    host, other = wheel_platforms
    archive_template, other_reference, source = wheel_recipe_template
    external = tmp_path / "inputs"
    external.mkdir()
    other_archive = external / archive_template.name
    shutil.copyfile(archive_template, other_archive)
    (external / "other.lock").write_text(
        json.dumps({"requires": [shared_reference + "%100", other_reference]})
    )
    (external / "other.json").write_text(
        json.dumps(
            {
                "location": other_archive.name,
                "sha256": hashlib.sha256(other_archive.read_bytes()).hexdigest(),
                "names": ["accelerator", "sdk"],
                "include-sdist": True,
            }
        )
    )
    bundled_inputs = project / "inputs"
    bundled_inputs.mkdir()
    for name in ("other.lock", "other.json"):
        shutil.copyfile(external / name, bundled_inputs / name)
    config = project / "pyproject.toml"
    config.write_text(
        config.read_text().replace(
            '"profile", "_build/backend.py"',
            '"profile", "_build/backend.py", "inputs/other.lock", "inputs/other.json"',
        )
        + f"[tool.ashiba.platforms.{host}]\n"
        + f"[tool.ashiba.platforms.{other}]\n"
        + 'lockfile = "../inputs/other.lock"\nrecipes = "../inputs/other.json"\n'
        + 'host-profile = "./absent-profile"\nbaseline = "./absent-baseline.json"\n'
        + 'binaries = "./absent-binaries.json"\n'
    )
    if binding != "default":
        # Wrappers load a complete Settings object for the row containing both recipes.
        config.write_text(
            config.read_text().split('host-profile = "./absent-profile"')[0]
        )

    def build_archive(output):
        if binding == "default":
            return build.build_sdist(output)
        settings = load_wheel_platform(Path.cwd(), other, monkeypatch)
        return build.Backend(
            settings=settings if binding == "object" else lambda _: settings
        ).build_sdist(output)

    home = tmp_path / "build-home"
    monkeypatch.setenv("CONAN_HOME", str(home))
    export_homes = []
    restore_homes = []
    commands = observe_processes(
        monkeypatch, export_homes=export_homes, restore_homes=restore_homes
    )
    output = tmp_path / "sdist"

    name = build_archive(output)

    root = name.removesuffix(".tar.gz")
    with tarfile.open(output / name) as archive:
        assert "e/conanfile.py" in saved_files(archive, "sdk")
        assert saved_files(archive, "accelerator")["es/accelerator.cpp"] == source
        exports = {
            m.name for m in archive if m.isfile() and "/ashiba-recipes/" in m.name
        }
        archive.extractall(tmp_path / "unpacked", filter="data")
    assert export_homes == [home, home]
    built_cache = checked_conan("2.34.0", tmp_path / "inspect")
    original_trees = {
        ref: recipe_trees(built_cache, ref)
        for ref in (shared_reference, other_reference)
    }
    assert len(set(restore_homes)) == len(restore_homes) == 2
    assert home not in restore_homes
    assert all(not path.exists() for path in restore_homes)
    assert (
        sum(c[1:3] == ["cache", "save"] and "--no-source" in c for c in commands) == 2
    )
    shared_archive.unlink()
    other_archive.unlink()
    unpacked = tmp_path / "unpacked" / root

    monkeypatch.chdir(unpacked)
    recipes = unpacked / "ashiba-recipes"
    if mode == "offline":
        # The cache contains both locked revisions. Neither these stale exports
        # nor an extra file matching exports_sources belongs in the new sdist.
        (recipes / "sdk" / "conanfile.py").write_text("# stale recipe\n")
        (recipes / "accelerator" / "extra.cpp").write_text("// stale source\n")
    else:
        home = tmp_path / "rebuild-home"
        monkeypatch.setenv("CONAN_HOME", str(home))
    (recipes / "inputs").mkdir()
    (unpacked / "conan.lock").rename(recipes / "inputs" / "conan.lock")
    (recipes / "sdk-extra").mkdir()
    (recipes / "sdk-extra" / "keep.txt").write_text("keep")
    config = unpacked / "pyproject.toml"
    config.write_text(
        config.read_text().replace(
            'lockfile = "conan.lock"', 'lockfile = "ashiba-recipes/inputs/conan.lock"'
        )
        # The delegate adds this path a second time, with different data.
        + "\n[tool.scikit-build.sdist.force-include]\n"
        + '"tiny.cpp" = "ashiba-recipes/accelerator/accelerator.cpp"\n'
    )
    output = tmp_path / "rebuilt"
    export_homes.clear()
    restore_homes.clear()
    with monkeypatch.context() as rebuild:
        rebuild.setenv("ASHIBA_MODE", mode)
        name = build_archive(output)
    assert export_homes == []
    assert restore_homes.count(home) == (0 if mode == "offline" else 2)
    checks = [path for path in restore_homes if path != home]
    assert len(checks) == len(set(checks)) == (2 if mode == "offline" else 4)
    assert all(not path.exists() for path in checks)
    with tarfile.open(output / name) as archive:
        names = archive.getnames()
        assert all(names.count(path) == 1 for path in exports)
        assert f"{root}/ashiba-recipes/accelerator/extra.cpp" not in names
        assert saved_files(archive, "accelerator")["es/accelerator.cpp"] == source
        archive.extractall(tmp_path / "fresh", filter="data")
    unpacked = tmp_path / "fresh" / root
    monkeypatch.chdir(unpacked)
    assert (unpacked / "ashiba-recipes/sdk-extra/keep.txt").read_text() == "keep"

    # Supply the missing wheel inputs only after testing both sdist hooks.
    (unpacked / "absent-profile").touch()
    (unpacked / "absent-baseline.json").touch()
    (unpacked / "absent-binaries.json").write_text(
        json.dumps(
            {
                "repository": "example/deps",
                "catalog-tag": "v1",
                "tool-commit": "abc",
                "catalog-sha256": "b" * 64,
            }
        )
    )
    for target, expected in (
        (host, {shared_reference}),
        (other, {shared_reference, other_reference}),
    ):
        result = build.prepare(
            replace(
                load_wheel_platform(unpacked, target, monkeypatch),
                stage="recipes",
                output=tmp_path / f"{target}-output",
                conan_home=tmp_path / f"{target}-home",
                package_storage=tmp_path / f"{target}-packages",
            )
        )
        assert set(result.recipe_references) == expected
        fresh = checked_conan("2.34.0", result.output, environ=result.environment)
        for ref in expected:
            assert recipe_trees(fresh, ref) == original_trees[ref]
        if target == other:
            assert (
                result.recipe_folders["accelerator"] / "accelerator.cpp"
            ).read_bytes() == source
    assert not any(
        command[1] in ("install", "source") or Path(command[0]).stem == "gh"
        for command in commands
    )

    assert export_homes == []
    (unpacked / "inputs" / "other.json").unlink()
    with pytest.raises(AshibaError) as caught:
        build.build_sdist(tmp_path / "missing-declaration-sdist")
    assert other in caught.value.reason
    assert str(unpacked / "inputs" / "other.json") in caught.value.reason
    assert "include" in caught.value.next_action and "sdist" in caught.value.next_action


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.parametrize("target", ["extra.txt", "conanfile.py"])
def test_sdist_preserves_lock_linked_to_a_replaced_recipe(
    project, recipe_project, tmp_path, monkeypatch, target
):
    """A lock sharing an inode with an old recipe keeps the original lock bytes."""
    _, _, contents, _ = recipe_project
    monkeypatch.setenv("CONAN_HOME", str(tmp_path / "seed-home"))
    monkeypatch.setenv("ASHIBA_MODE", "offline")
    lock = project / "conan.lock"
    old = project / "ashiba-recipes" / "sdk"
    old.mkdir(parents=True)
    (old / target).hardlink_to(lock)
    (project / "unchanged.cpp").hardlink_to(project / "tiny.cpp")
    config = {"sdist.resolve-symlinks": "none"}
    raw = tmp_path / "raw"
    name = delegate.build_sdist(str(raw), config)
    root = name.removesuffix(".tar.gz")
    with tarfile.open(raw / name) as archive:
        link = archive.getmember(f"{root}/conan.lock")
        assert link.islnk() and link.linkname == f"{root}/ashiba-recipes/sdk/{target}"
    output = tmp_path / "dist"
    name = build.build_sdist(output, config)
    with tarfile.open(output / name) as archive:
        archive.extractall(tmp_path / "unpacked", filter="data")
        assert archive.getmember(f"{root}/conan.lock").isfile()
        link = archive.getmember(f"{root}/unchanged.cpp")
        assert link.islnk() and link.linkname == f"{root}/tiny.cpp"
    unpacked = tmp_path / "unpacked" / root
    assert (unpacked / "conan.lock").read_bytes() == lock.read_bytes()
    recipe = unpacked / "ashiba-recipes" / "sdk"
    with tarfile.open(output / name) as archive:
        assert saved_files(archive, "sdk")["e/conanfile.py"] == contents["conanfile.py"]
    assert not (recipe / "extra.txt").exists()


@pytest.mark.req("SP-ASHIBA-009")
@pytest.mark.req("SP-ASHIBA-063")
def test_sdist_verifies_offline_in_an_empty_home_despite_conanrc(
    project, recipe_project, tmp_path, monkeypatch
):
    """The restore for verification uses its own cache despite both .conanrc files."""
    _, reference, _, _ = recipe_project
    conan = seed_conan(tmp_path)
    selected = Path(conan.environment["CONAN_HOME"])
    monkeypatch.setenv("CONAN_HOME", str(selected))
    monkeypatch.setenv("ASHIBA_MODE", "offline")
    monkeypatch.setenv("CONAN_LOGIN_USERNAME_SAMPLE", "fixture")
    monkeypatch.setenv("CONAN_PASSWORD_SAMPLE", "fixture")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    (project / ".conanrc").write_text("conan_home=../seed-home\n")
    (tmp_path / ".conanrc").write_text("conan_home=./ancestor-home\n")
    run = subprocess.run
    verified = []

    def observe(command, **kwargs):
        assert command[1] not in ("remote", "source", "install", "auth")
        assert command[1] != "export"
        if command[1:3] != ["cache", "restore"]:
            return run(command, **kwargs)
        env = kwargs["env"]
        assert "CONAN_LOGIN_USERNAME_SAMPLE" not in env
        assert "CONAN_PASSWORD_SAMPLE" not in env
        home = Path(env["CONAN_HOME"])
        assert home != selected and not list(home.iterdir())
        result = run(command, **kwargs)
        # Query the real CLI with the restore's environment and working directory.
        path = run([command[0], "cache", "path", reference], **kwargs)
        assert path.returncode == 0
        assert Path(path.stdout.strip()).resolve().is_relative_to(home.resolve())
        verified.append(home)
        return result

    monkeypatch.setattr(subprocess, "run", observe)
    build.build_sdist(tmp_path / "dist")
    assert len(verified) == 1 and not verified[0].exists()
    assert not (tmp_path / "ancestor-home").exists()
    assert (conan.recipe_folder(reference) / "conanmanifest.txt").is_file()


def recipe_trees(conan, reference):
    """Compare both cache trees, ignoring only Conan's generated export manifest."""

    def files(folder):
        return {
            p.relative_to(folder).as_posix(): p.read_bytes()
            for p in folder.rglob("*")
            if p.is_file()
        }

    export = conan.recipe_folder(reference)
    exported = files(export)
    del exported["conanmanifest.txt"]
    sources = conan.recipe_source_folder(reference, export=export)
    return exported, files(sources) if sources else {}


def load_wheel_platform(project, target, monkeypatch):
    system, machine = {
        "linux-x86_64": ("linux", "x86_64"),
        "windows-x86_64": ("win32", "AMD64"),
        "macos-aarch64": ("darwin", "arm64"),
    }[target]
    with monkeypatch.context() as context:
        context.setattr(sys, "platform", system)
        context.setattr(platform, "machine", lambda: machine)
        return build.load_settings(project)


@pytest.fixture(scope="session", params=["move", "copy2"])
def source_transfer_template(tmp_path_factory, request):
    """Keep the inputs for the archive and local index intact across exports."""
    root = tmp_path_factory.mktemp("source-transfer")
    recipe = root / "recipes" / "example"
    recipe.mkdir(parents=True)
    (recipe / "conanfile.py").write_text(
        "import shutil\nfrom pathlib import Path\nfrom conan import ConanFile\n"
        'class Example(ConanFile):\n    name = "example"\n'
        "    def export_sources(self):\n"
        '        for path in Path(self.recipe_folder).glob("*.cpp"):\n'
        f"            shutil.{request.param}(path, self.export_sources_folder)\n"
    )
    (recipe / "sample.cpp").write_bytes(b"int answer = 42;\n")
    archive = root / "example.tgz"
    with tarfile.open(archive, "w:gz") as package:
        package.add(recipe, arcname="recipes/example")
    conan = seed_conan(root)
    seed = shutil.copytree(recipe, root / "seed")
    locked = conan.export_recipe(seed, "example/1.0#" + "0" * 32)
    return archive, locked, recipe_trees(conan, locked)


def configure_example_sdist(project, recipe, tmp_path, monkeypatch, target, mode):
    """Give one wheel platform a private archive and, when offline, a seeded cache."""
    template, locked, _ = recipe
    archive = tmp_path / template.name
    shutil.copyfile(template, archive)
    home = tmp_path / "build-home"
    if mode == "offline":
        shutil.copytree(template.parent / "seed-home", home)
    monkeypatch.setenv("CONAN_HOME", str(home))
    monkeypatch.setenv("ASHIBA_MODE", mode)
    (project / "profile").touch()
    (project / "conanfile.py").touch()
    (project / "conan.lock").write_text(json.dumps({"requires": [locked]}))
    with (project / "pyproject.toml").open("a") as config:
        config.write(
            f"[tool.ashiba.platforms.{target}.recipes]\n"
            f"location = {json.dumps(str(archive))}\n"
            f'sha256 = "{hashlib.sha256(archive.read_bytes()).hexdigest()}"\n'
            'names = ["example"]\ninclude-sdist = true\n'
        )
    return archive


def unpack_transfer_sdist(
    project, recipe, tmp_path, monkeypatch, target, mode="development"
):
    """Build a complete sdist and remove the recipe archive before using it."""
    archive = configure_example_sdist(
        project, recipe, tmp_path, monkeypatch, target, mode
    )
    name = build.build_sdist(tmp_path / "dist")
    archive.unlink()
    with tarfile.open(tmp_path / "dist" / name) as package:
        package.extractall(tmp_path / "extracted", filter="data")
    unpacked = tmp_path / "extracted" / name.removesuffix(".tar.gz")
    assert list(bundled_example(unpacked)) == ["recipe.tgz"]
    monkeypatch.chdir(unpacked)
    return unpacked


def bundled_example(unpacked):
    folder = unpacked / "ashiba-recipes" / "example"
    return {
        p.relative_to(folder).as_posix(): p.read_bytes()
        for p in folder.rglob("*")
        if p.is_file()
    }


def assert_transfer_in_fresh_cache(
    unpacked, target, template, tmp_path, monkeypatch, filename="sample.cpp"
):
    _, locked, trees = template
    before = bundled_example(unpacked)
    result = build.prepare(
        replace(
            load_wheel_platform(unpacked, target, monkeypatch),
            mode="development",
            stage="recipes",
            output=tmp_path / "output",
            conan_home=tmp_path / "read-home",
            package_storage=tmp_path / "read-packages",
        )
    )
    assert result.recipe_references == (locked,)
    if filename is not None:
        restored = result.recipe_folders["example"] / filename
        assert restored.read_bytes() == trees[1][filename]
    fresh = checked_conan("2.34.0", result.output, environ=result.environment)
    assert recipe_trees(fresh, locked) == trees
    assert bundled_example(unpacked) == before


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-034")
@pytest.mark.req("SP-ASHIBA-063")
@pytest.mark.parametrize(
    ("target", "mode"),
    [
        ("linux-x86_64", "development"),
        ("linux-x86_64", "offline"),
        ("macos-aarch64", "development"),
    ],
)
def test_sdist_preserves_sources_moved_during_verification(
    project, source_transfer_template, tmp_path, monkeypatch, target, mode
):
    """Verification and direct recipe preparation both preserve the bundled files."""
    unpacked = unpack_transfer_sdist(
        project, source_transfer_template, tmp_path, monkeypatch, target, mode
    )
    assert_transfer_in_fresh_cache(
        unpacked, target, source_transfer_template, tmp_path, monkeypatch
    )


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-034")
@pytest.mark.parametrize("target", ["linux-x86_64", "macos-aarch64"])
def test_rebuilding_sdist_with_complete_cache_preserves_bundled_sources(
    project, source_transfer_template, tmp_path, monkeypatch, target
):
    """Rebuilding with the original complete cache leaves the input recipe intact."""
    unpacked = unpack_transfer_sdist(
        project, source_transfer_template, tmp_path, monkeypatch, target
    )
    before = bundled_example(unpacked)
    output = tmp_path / "rebuilt"
    name = build.build_sdist(output)
    assert bundled_example(unpacked) == before
    with tarfile.open(output / name) as package:
        assert (
            saved_files(package, "example")["es/sample.cpp"]
            == source_transfer_template[2][1]["sample.cpp"]
        )


@pytest.mark.req("SP-ASHIBA-008")
@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-054")
@pytest.mark.req("SP-ASHIBA-063")
@pytest.mark.parametrize(
    "declaration",
    [
        'exports = "payload/*"',
        'exports_sources = "payload/*"',
        'exports_sources = "*.txt"',
        'exports = exports_sources = "payload/*"',
    ],
    ids=["exports", "sources", "text-glob", "shared-paths"],
)
def test_sdist_round_trip_preserves_both_trees_for_another_platform(
    project, tmp_path, monkeypatch, wheel_platforms, declaration
):
    """New and rebuilt sdists restore the original export and export sources."""
    _, target = wheel_platforms
    recipe = tmp_path / "recipes" / "sample"
    (recipe / "payload").mkdir(parents=True)
    (recipe / "conanfile.py").write_text(
        "from conan import ConanFile\nclass Sample(ConanFile):\n"
        f'    name = "sample"\n    {declaration}\n'
    )
    (recipe / "data.txt").write_text("sample\n")
    (recipe / "payload" / "conanmanifest.txt").write_text("recipe data\n")
    (recipe / "ignored.dat").write_text("not exported\n")
    original = seed_conan(tmp_path)
    ref = original.export_recipe(recipe, "sample/1.0@team/stable#" + "0" * 32)
    expected = recipe_trees(original, ref)
    source = tmp_path / "sample.tgz"
    with tarfile.open(source, "w:gz") as archive:
        archive.add(recipe, arcname="recipes/sample")
    (project / "profile").write_text("[settings]\n")
    (project / "conanfile.py").touch()
    lock = json.dumps({"requires": [ref]}).encode()
    (project / "conan.lock").write_bytes(lock)
    with (project / "pyproject.toml").open("a") as config:
        config.write(
            f"[tool.ashiba.platforms.{target}.recipes]\n"
            f"location = {json.dumps(str(source))}\n"
            f'sha256 = "{hashlib.sha256(source.read_bytes()).hexdigest()}"\n'
            'names = ["sample"]\ninclude-sdist = true\n'
        )
    commands = observe_processes(monkeypatch)
    for step in ("new", "rebuilt"):
        dest = tmp_path / step
        monkeypatch.setenv("CONAN_HOME", str(dest / "build-home"))
        name = build.build_sdist(dest / "dist")
        if step == "new":
            source.unlink()
        root = name.removesuffix(".tar.gz")
        with tarfile.open(dest / "dist" / name) as archive:
            actual = saved_files(archive, "sample")
            assert actual.pop("e/conanmanifest.txt")
            assert actual == {
                f"{key}/{path}": data
                for key, tree in zip(("e", "es"), expected, strict=True)
                for path, data in tree.items()
            }
            archive.extractall(dest / "extracted", filter="data")
        unpacked = dest / "extracted" / root
        monkeypatch.chdir(unpacked)
        assert (unpacked / "conan.lock").read_bytes() == lock
        result = build.prepare(
            replace(
                load_wheel_platform(unpacked, target, monkeypatch),
                stage="recipes",
                output=dest / "output",
                conan_home=dest / "read-home",
                package_storage=dest / "packages",
            )
        )
        assert result.recipe_references == (ref,)
        fresh = checked_conan("2.34.0", result.output, environ=result.environment)
        assert recipe_trees(fresh, ref) == expected
    assert sum(c[1] == "export" for c in commands) == 1
    assert not any(c[1] in ("source", "remote", "auth", "install") for c in commands)


def cache_without_sources(root, run_conan, template, filename):
    """Create a real lock from a local index before Conan downloads the sources."""
    archive, ref, _ = template
    requirement = ref.split("#")[0]
    name, version = requirement.split("/")
    index = root / "index"
    recipe = index / "recipes" / name / "all"
    shutil.copytree(archive.parent / "recipes" / name, recipe)
    (recipe.parent / "config.yml").write_text(
        f'versions:\n  "{version}":\n    folder: all\n'
    )
    profile = root / "profile"
    profile.write_text("[settings]\n")
    lock = root / "conan.lock"
    conan = seed_conan(root)
    for args in (
        ["remote", "add", "sample", str(index), "--type=local-recipes-index"],
        [
            "lock",
            "create",
            f"--requires={requirement}",
            "-r=sample",
            "-pr:h",
            str(profile),
            "-pr:b",
            str(profile),
            "--lockfile-out",
            str(lock),
        ],
    ):
        run_conan(
            [conan.executable, *args],
            env=conan.environment,
            capture_output=True,
            text=True,
            check=True,
        )
    assert json.loads(lock.read_text())["requires"][0].split("%")[0] == ref
    export = conan.recipe_folder(ref)
    assert conan.recipe_source_folder(ref, export=export) is None
    assert not (export.parent / "es").exists()
    manifest = (export / "conanmanifest.txt").read_text()
    if filename is None:
        assert "export_source/" not in manifest
    else:
        assert f"export_source/{filename}" in manifest
    return root / "seed-home", lock


@pytest.fixture(scope="session")
def partial_recipe_template(tmp_path_factory, run_conan, wheel_recipe_template):
    root = tmp_path_factory.mktemp("partial-recipe")
    return cache_without_sources(
        root, run_conan, wheel_recipe_template, "accelerator.cpp"
    )


@pytest.fixture(scope="session")
def partial_transfer_template(tmp_path_factory, run_conan, source_transfer_template):
    root = tmp_path_factory.mktemp("partial-transfer")
    return cache_without_sources(
        root, run_conan, source_transfer_template, "sample.cpp"
    )


def assert_sdist_mismatch(error, platform_name, locked, actual):
    assert "recipe" in error.operation
    for value in (platform_name, locked, actual):
        assert value in error.reason
    for instruction in (
        "ASHIBA_MODE=development",
        "ASHIBA_CONAN_HOME",
        "ASHIBA_PACKAGE_STORAGE",
        "empty",
        "wrapper",
        "sdist",
        "recipe",
    ):
        assert instruction in error.next_action


def copy_recipe(root, *, delay, overwrite=False):
    """Lock the header left by two Conan copies to the same destination."""
    folder = root / "recipes" / "example"
    for index, subdir in enumerate(("base", "variant")):
        header = folder / subdir / "config.h"
        header.parent.mkdir(parents=True)
        header.write_bytes(f"#define CAP {index}\n".encode())
        os.utime(header, (1700000000 + delay * index,) * 2)
    recipe = folder / "conanfile.py"
    recipe.write_text(
        "import os\nfrom conan import ConanFile\nfrom conan.tools.files import copy\n"
        'class Example(ConanFile):\n    name = "example"\n'
        '    exports = "base/*.h", "variant/*.h"\n'
        "    def export_sources(self):\n"
        '        for subdir in ("base", "variant"):\n'
        '            copy(self, "*.h", src=os.path.join(self.recipe_folder, subdir),\n'
        "                 dst=self.export_sources_folder, keep_path=False"
        + (", overwrite_equal=True" if overwrite else "")
        + ")\n"
    )
    os.utime(recipe, (1700000000,) * 2)
    archive = root / "example.tgz"
    with tarfile.open(archive, "w:gz") as package:
        package.add(folder, arcname="recipes/example")
    conan = seed_conan(root)
    locked = conan.export_recipe(folder, "example/1.0#" + "0" * 32)
    trees = recipe_trees(conan, locked)
    expected = "variant" if delay or overwrite else "base"
    assert trees[1]["config.h"] == trees[0][f"{expected}/config.h"]
    return archive, locked, trees


@pytest.fixture(scope="session")
def equal_time_recipe(tmp_path_factory):
    return copy_recipe(tmp_path_factory.mktemp("equal-times"), delay=0)


@pytest.fixture(scope="session")
def distinct_time_recipe(tmp_path_factory):
    return copy_recipe(tmp_path_factory.mktemp("distinct-times"), delay=60)


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-063")
@pytest.mark.parametrize(
    ("target", "mode"), [("linux-x86_64", "development"), ("macos-aarch64", "offline")]
)
def test_sdist_keeps_the_header_selected_by_original_timestamps(
    project,
    distinct_time_recipe,
    tmp_path,
    monkeypatch,
    target,
    mode,
):
    """The locked variant header survives archiving regardless of extraction times."""
    unpacked = unpack_transfer_sdist(
        project, distinct_time_recipe, tmp_path, monkeypatch, target, mode
    )
    assert_transfer_in_fresh_cache(
        unpacked, target, distinct_time_recipe, tmp_path, monkeypatch, "config.h"
    )


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-063")
def test_sdist_restores_the_header_when_conan_overwrites_equal_files(
    project, tmp_path, monkeypatch
):
    """An explicit overwrite restores the variant header without the archive."""
    template = copy_recipe(tmp_path / "original", delay=60, overwrite=True)
    target = "linux-x86_64"
    unpacked = unpack_transfer_sdist(project, template, tmp_path, monkeypatch, target)
    assert_transfer_in_fresh_cache(
        unpacked, target, template, tmp_path, monkeypatch, "config.h"
    )


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-034")
def test_checkout_times_still_select_the_variant_header(
    project, distinct_time_recipe, tmp_path, monkeypatch
):
    """Preparing from a checkout keeps the time difference used to lock the recipe."""
    target = "linux-x86_64"
    archive = configure_example_sdist(
        project, distinct_time_recipe, tmp_path, monkeypatch, target, "development"
    )
    shutil.copytree(
        distinct_time_recipe[0].parent / "recipes", project / "ashiba-recipes"
    )
    archive.unlink()
    assert_transfer_in_fresh_cache(
        project, target, distinct_time_recipe, tmp_path, monkeypatch, "config.h"
    )


def recipe_snapshot(folder):
    """Record the contents, permissions and timestamps of the extracted inputs."""
    return {
        p: (p.read_bytes(), p.stat().st_mode, p.stat().st_mtime_ns)
        for p in folder.rglob("*")
        if p.is_file()
    }


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-034")
@pytest.mark.parametrize("operation", ["prepare", "rebuild"])
def test_extraction_times_do_not_change_the_locked_header(
    project, equal_time_recipe, tmp_path, monkeypatch, operation
):
    """Different extraction times preserve the lock, both trees and input times."""
    target = "linux-x86_64"
    unpacked = unpack_transfer_sdist(
        project, equal_time_recipe, tmp_path, monkeypatch, target
    )
    folder = unpacked / "ashiba-recipes" / "example"
    os.utime(folder / "recipe.tgz", (1700000060,) * 2)
    before = recipe_snapshot(folder)
    if operation == "rebuild":
        monkeypatch.setenv("CONAN_HOME", str(tmp_path / "rebuild-home"))
        monkeypatch.setenv("ASHIBA_PACKAGE_STORAGE", str(tmp_path / "rebuild-packages"))
        name = build.build_sdist(tmp_path / "rebuilt")
        with tarfile.open(tmp_path / "rebuilt" / name) as archive:
            archive.extractall(tmp_path / "second", filter="data")
        unpacked = tmp_path / "second" / name.removesuffix(".tar.gz")
        monkeypatch.chdir(unpacked)
    assert_transfer_in_fresh_cache(
        unpacked, target, equal_time_recipe, tmp_path, monkeypatch, "config.h"
    )
    assert recipe_snapshot(folder) == before


@pytest.fixture(scope="session")
def permission_recipe(tmp_path_factory):
    """Lock both exports of a recipe that copies its input only at mode 0600."""
    root = tmp_path_factory.mktemp("permissions")
    recipe = root / "recipes" / "example"
    recipe.mkdir(parents=True)
    (recipe / "conanfile.py").write_text(
        "import shutil\nfrom pathlib import Path\nfrom conan import ConanFile\n"
        'class Example(ConanFile):\n    name = "example"\n'
        '    exports = "input.txt"\n'
        "    def export_sources(self):\n"
        '        item = Path(self.recipe_folder) / "input.txt"\n'
        "        if item.stat().st_mode & 0o777 == 0o600:\n"
        "            shutil.copy2(item, self.export_sources_folder)\n"
    )
    item = recipe / "input.txt"
    item.write_text("example\n")
    item.chmod(0o600)
    conan = seed_conan(root)
    ref_0600 = conan.export_recipe(recipe, "example/1.0#" + "0" * 32)
    item.chmod(0o644)
    ref_0644 = conan.export_recipe(recipe, ref_0600)
    assert ref_0600 != ref_0644
    archive = root / "example.tgz"
    with tarfile.open(archive, "w:gz") as package:
        package.add(recipe, arcname="recipes/example")
    return (archive, ref_0644, recipe_trees(conan, ref_0644)), (
        archive,
        ref_0600,
        recipe_trees(conan, ref_0600),
    )


@pytest.mark.req("SP-ASHIBA-063")
@pytest.mark.skipif(os.name == "nt", reason="Windows chmod cannot set mode 0600")
def test_sdist_restores_an_export_source_selected_by_file_permissions(
    project, permission_recipe, tmp_path, monkeypatch
):
    """The export source selected at mode 0600 is already in the saved archive."""
    _, template = permission_recipe
    target = "linux-x86_64"
    unpacked = unpack_transfer_sdist(
        project, template, tmp_path, monkeypatch, target, "offline"
    )
    assert_transfer_in_fresh_cache(
        unpacked, target, template, tmp_path, monkeypatch, "input.txt"
    )


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-034")
@pytest.mark.skipif(os.name == "nt", reason="Windows chmod cannot set mode 0600")
@pytest.mark.parametrize("target", ["linux-x86_64", "macos-aarch64"])
@pytest.mark.parametrize("operation", ["prepare", "rebuild"])
def test_extraction_permissions_preserve_the_locked_recipe(
    project, permission_recipe, tmp_path, monkeypatch, target, operation
):
    """Restrictive extraction preserves the locked export and the input file modes."""
    template, _ = permission_recipe
    _, locked, trees = template
    unpacked = unpack_transfer_sdist(project, template, tmp_path, monkeypatch, target)
    folder = unpacked / "ashiba-recipes" / "example"
    item = folder / "recipe.tgz"
    item.chmod(0o600)

    before = recipe_snapshot(folder)
    monkeypatch.setenv("CONAN_HOME", str(tmp_path / "fresh-home"))
    monkeypatch.setenv("ASHIBA_PACKAGE_STORAGE", str(tmp_path / "fresh-packages"))
    if operation == "prepare":
        settings = load_wheel_platform(unpacked, target, monkeypatch)
        result = build.prepare(replace(settings, stage="recipes"))
        assert result.recipe_references == (locked,)
    else:
        name = build.build_sdist(tmp_path / "rebuilt")
        with tarfile.open(tmp_path / "rebuilt" / name) as archive:
            assert (
                saved_files(archive, "example")["e/input.txt"] == trees[0]["input.txt"]
            )
    fresh = checked_conan("2.34.0", tmp_path / "check")
    assert recipe_trees(fresh, locked) == trees
    assert recipe_snapshot(folder) == before


@pytest.mark.req("SP-ASHIBA-063")
@pytest.mark.parametrize(
    "defect", ["absolute", "parent", "symlink", "hardlink", "pipe", "missing"]
)
def test_sdist_stops_before_restore_for_an_invalid_recipe_member(
    recipe_project, tmp_path, monkeypatch, defect
):
    """The finished archive must contain the requested recipe and unpack safely."""
    monkeypatch.setenv("CONAN_HOME", str(tmp_path / "seed-home"))
    monkeypatch.setenv("ASHIBA_MODE", "offline")
    output = tmp_path / "dist"
    add = tarfile.TarFile.addfile
    prefix = "tiny_consumer-1.0/ashiba-recipes/sdk/"

    def write_member(archive, member, fileobj=None):
        if member.name.startswith(prefix) and defect == "missing":
            return
        add(archive, member, fileobj)
        if member.name != prefix + "recipe.tgz":
            return
        extra = tarfile.TarInfo(prefix + "extra")
        if defect == "absolute":
            extra.name = "/" + extra.name
        elif defect == "parent":
            extra.name = prefix + "../../../../outside"
        elif defect == "pipe":
            extra.type = tarfile.FIFOTYPE
        else:
            extra.type = tarfile.SYMTYPE if defect == "symlink" else tarfile.LNKTYPE
            extra.linkname = "../../../../outside"
        add(archive, extra)

    monkeypatch.setattr(tarfile.TarFile, "addfile", write_member)
    commands = observe_processes(monkeypatch)
    with pytest.raises(AshibaError) as caught:
        build.build_sdist(output)
    assert "recipe" in caught.value.operation and caught.value.next_action
    assert not any(c[1:3] == ["cache", "restore"] or c[1] == "export" for c in commands)
    assert recipe_project[1] in caught.value.reason and "wheel" in caught.value.reason
    assert not list(output.glob("*"))


def layout_recipe_template(root, body):
    """Seed a lock from the original archive layout, including a shared notice."""
    recipe = root / "recipes" / "example"
    recipe.mkdir(parents=True, exist_ok=True)
    (recipe / "conanfile.py").write_text(
        "import shutil\nfrom pathlib import Path\nfrom conan import ConanFile\n"
        "class Example(ConanFile):\n" + body
    )
    (recipe / "example.cpp").write_bytes(b"int answer = 42;\n")
    (root / "NOTICE").write_bytes(b"Example notice\n")
    archive = root / "example.tgz"
    with tarfile.open(archive, "w:gz") as package:
        package.add(recipe, arcname="recipes/example")
        package.add(root / "NOTICE", arcname="NOTICE")
    conan = seed_conan(root)
    locked = conan.export_recipe(recipe, "example/1.0#" + "0" * 32)
    return archive, locked, recipe_trees(conan, locked)


@pytest.fixture(scope="session")
def export_source_directory(tmp_path_factory):
    """An ordinary export can use Conan's manifest prefix for export sources."""
    root = tmp_path_factory.mktemp("export-source")
    folder = root / "recipes" / "example" / "export_source"
    folder.mkdir(parents=True)
    (folder / "notice.txt").write_bytes(b"ordinary export\n")
    return layout_recipe_template(
        root, '    name = "example"\n    exports = "export_source/*"\n'
    )


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-063")
@pytest.mark.parametrize("retry", [False, True], ids=["cached", "retry"])
def test_sdist_preserves_an_ordinary_export_source_directory(
    project, export_source_directory, tmp_path, monkeypatch, wheel_platforms, retry
):
    """A cached export and a fresh retry both preserve export_source/ in the sdist."""
    target, _ = wheel_platforms
    original = configure_example_sdist(
        project, export_source_directory, tmp_path, monkeypatch, target, "offline"
    )
    _, locked, (export, sources) = export_source_directory
    assert export["export_source/notice.txt"] == b"ordinary export\n" and not sources
    output = tmp_path / "dist"
    if retry:
        # Without es, Conan rejects the file that is still present in e.
        conan = checked_conan("2.34.0", tmp_path / "inspect")
        (conan.recipe_folder(locked).parent / "es").rmdir()
        with pytest.raises(AshibaError) as caught:
            build.build_sdist(output)
        assert_sdist_mismatch(caught.value, target, locked, "check recipe integrity")
        assert not list(output.glob("*.tar.gz"))
        monkeypatch.setenv("ASHIBA_CONAN_HOME", str(tmp_path / "new-home"))
        monkeypatch.setenv("ASHIBA_PACKAGE_STORAGE", str(tmp_path / "new-storage"))
        monkeypatch.setenv("ASHIBA_MODE", "development")
    name = build.build_sdist(output)
    original.unlink()
    with tarfile.open(output / name) as package:
        package.extractall(tmp_path / "unpacked", filter="data")
    unpacked = tmp_path / "unpacked" / name.removesuffix(".tar.gz")
    assert_transfer_in_fresh_cache(
        unpacked, target, export_source_directory, tmp_path, monkeypatch, None
    )


def save_recipe_with_cli(project, locked, run_conan):
    """Supply an unmodified cache archive independently of the sdist writer."""
    folder = project / "ashiba-recipes" / locked.split("/")[0]
    folder.mkdir(parents=True)
    bundle = folder / "recipe.tgz"
    run_conan(
        ["conan", "cache", "save", locked, "--no-source", "--file", str(bundle)],
        env={**os.environ, "TMPDIR": str(project.parent)},
        capture_output=True,
        check=True,
    )
    (project / "PKG-INFO").touch()


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-033")
def test_prepare_reads_an_ordinary_export_source_directory_saved_by_conan(
    project, export_source_directory, tmp_path, monkeypatch, wheel_platforms, run_conan
):
    """A CLI archive restores the locked export even when export sources are empty."""
    target, _ = wheel_platforms
    original = configure_example_sdist(
        project, export_source_directory, tmp_path, monkeypatch, target, "offline"
    )
    original.unlink()
    _, locked, _ = export_source_directory
    save_recipe_with_cli(project, locked, run_conan)
    settings = build.load_settings(project, overrides={"stage": "recipes"})
    result = build.prepare(
        replace(settings, mode="development", conan_home=tmp_path / "reader")
    )
    assert result.recipe_references == (locked,)
    reader = checked_conan("2.34.0", result.output, environ=result.environment)
    assert result.recipe_folders["example"] == reader.recipe_folder(locked)
    assert recipe_trees(reader, locked) == export_source_directory[2]


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-063")
@pytest.mark.req("SP-ASHIBA-012")
@pytest.mark.parametrize("operation", ["create", "read"])
def test_missing_export_source_prefix_file_stops_bundling_and_cache_repair(
    project, recipe_project, tmp_path, monkeypatch, run_conan, operation
):
    """A missing export_source.txt is never repairable as unfetched sources."""
    conan = seed_conan(tmp_path)
    _, reference, _, _ = recipe_project
    recipe = tmp_path / "recipes" / "sdk"
    (recipe / "conanfile.py").write_text(
        "from conan import ConanFile\nclass SDK(ConanFile):\n"
        '    name = "sdk"\n    exports = "export_source.txt"\n'
        + ('    exports_sources = "patches/*"\n' if operation == "read" else "")
    )
    (recipe / "export_source.txt").write_bytes(b"ordinary export\n")
    locked = conan.export_recipe(recipe, reference)
    (project / "conan.lock").write_text(json.dumps({"requires": [locked]}))
    export = conan.recipe_folder(locked)
    monkeypatch.setenv("CONAN_HOME", conan.environment["CONAN_HOME"])
    if operation == "read":
        # Even a matching complete bundle must not replace missing ordinary files.
        save_recipe_with_cli(project, locked, run_conan)
    (export.parent / "es").rename(tmp_path / "withheld")
    (export / "export_source.txt").unlink()
    restores = []
    calls = observe_processes(monkeypatch, restore_homes=restores)
    output = tmp_path / "dist"
    with pytest.raises(AshibaError) as caught:
        if operation == "create":
            build.build_sdist(output)
        else:
            build.prepare(build.load_settings(project, overrides={"stage": "recipes"}))
    assert_sdist_mismatch(caught.value, "wheel", locked, "missing recipe export")
    assert Path(os.environ["CONAN_HOME"]) not in restores
    assert not any(c[1:3] == ["cache", "save"] and "--file" in c for c in calls)
    assert not list(output.glob("*.tar.gz"))


@pytest.mark.req("SP-ASHIBA-012")
@pytest.mark.req("SP-ASHIBA-063")
def test_sdist_requires_readable_export_sources_even_for_an_exports_only_recipe(
    recipe_project, tmp_path, monkeypatch
):
    """An unreadable sources directory cannot establish a complete recipe."""
    export, locked, _, _ = recipe_project
    monkeypatch.setenv("CONAN_HOME", str(tmp_path / "seed-home"))
    sources = export.parent / "es"
    iterdir = Path.iterdir

    def deny_sources(path):
        if path == sources:
            raise PermissionError
        return iterdir(path)

    monkeypatch.setattr(Path, "iterdir", deny_sources)
    output = tmp_path / "dist"
    with pytest.raises(AshibaError) as caught:
        build.build_sdist(output)
    assert_sdist_mismatch(caught.value, "wheel", locked, "cannot read")
    assert not list(output.glob("*.tar.gz"))


@pytest.fixture(scope="session")
def folder_source_template(tmp_path_factory):
    """The same file enters export sources only in a folder named example."""
    root = tmp_path_factory.mktemp("folder-source")
    return layout_recipe_template(
        root,
        '    name = "example"\n    exports = "*.cpp"\n'
        "    def export_sources(self):\n"
        "        folder = Path(self.recipe_folder)\n"
        '        for path in folder.glob(folder.name + ".cpp"):\n'
        "            shutil.copy2(path, self.export_sources_folder)\n",
    )


@pytest.fixture(scope="session")
def index_recipe_template(tmp_path_factory, folder_source_template):
    """Lock the recipe in an index's all/ folder with no matching all.cpp."""
    archive, named, _ = folder_source_template
    root = tmp_path_factory.mktemp("index-recipe")
    recipe = shutil.copytree(
        archive.parent / "recipes" / "example", root / "recipes" / "example" / "all"
    )
    conan = seed_conan(root)
    locked = conan.export_recipe(recipe, named)
    trees = recipe_trees(conan, locked)
    assert locked != named and "example.cpp" in trees[0] and not trees[1]
    return shutil.copyfile(archive, root / archive.name), locked, trees


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-063")
@pytest.mark.parametrize("target", ["linux-x86_64", "macos-aarch64"])
def test_sdist_preserves_the_export_from_the_index_folder(
    project,
    index_recipe_template,
    tmp_path,
    monkeypatch,
    target,
):
    """The all/ lock retains only the exported file, without a new export source."""
    unpacked = unpack_transfer_sdist(
        project, index_recipe_template, tmp_path, monkeypatch, target, "offline"
    )
    assert_transfer_in_fresh_cache(
        unpacked, target, index_recipe_template, tmp_path, monkeypatch, None
    )


@pytest.fixture(scope="session", params=["set_name", "export_sources"])
def named_recipe_template(tmp_path_factory, folder_source_template, request):
    if request.param == "export_sources":
        return folder_source_template
    return layout_recipe_template(
        tmp_path_factory.mktemp("folder-name"),
        '    exports_sources = "*.cpp"\n'
        "    def set_name(self):\n"
        "        self.name = Path(self.recipe_folder).name\n",
    )


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-034")
@pytest.mark.req("SP-ASHIBA-063")
@pytest.mark.parametrize(
    ("target", "mode"), [("linux-x86_64", "development"), ("macos-aarch64", "offline")]
)
def test_sdist_restores_a_recipe_that_uses_its_folder_name(
    project, named_recipe_template, tmp_path, monkeypatch, target, mode
):
    """A recipe named for its folder reproduces the lock without the archive."""
    unpacked = unpack_transfer_sdist(
        project, named_recipe_template, tmp_path, monkeypatch, target, mode
    )
    assert_transfer_in_fresh_cache(
        unpacked, target, named_recipe_template, tmp_path, monkeypatch, "example.cpp"
    )


@pytest.fixture(scope="session")
def external_notice_template(tmp_path_factory):
    return layout_recipe_template(
        tmp_path_factory.mktemp("external-notice"),
        '    name = "example"\n'
        "    def export(self):\n"
        '        notice = Path(self.recipe_folder).parents[1] / "NOTICE"\n'
        "        shutil.copy2(notice, self.export_folder)\n",
    )


@pytest.mark.req("SP-ASHIBA-063")
def test_sdist_keeps_the_project_notice_separate_from_the_export(
    project, external_notice_template, tmp_path, monkeypatch
):
    """The project NOTICE belongs in the sdist but cannot supply a recipe input."""
    target = "linux-x86_64"
    configure_example_sdist(
        project, external_notice_template, tmp_path, monkeypatch, target, "offline"
    )
    _, _, (export, _) = external_notice_template
    (project / "NOTICE").write_bytes(b"project notice")
    original = delegate.build_sdist
    delegated = []

    def observe(directory, config):
        name = original(directory, config)
        with tarfile.open(Path(directory) / name) as archive:
            path = name.removesuffix(".tar.gz") + "/NOTICE"
            delegated.append(archive.extractfile(path).read())
        return name

    monkeypatch.setattr(delegate, "build_sdist", observe)
    output = tmp_path / "dist"
    name = build.build_sdist(output)
    assert delegated == [b"project notice"]
    with tarfile.open(output / name) as archive:
        assert saved_files(archive, "example")["e/NOTICE"] == export["NOTICE"]


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-063")
@pytest.mark.parametrize(
    ("target", "mode"), [("linux-x86_64", "development"), ("macos-aarch64", "offline")]
)
def test_sdist_restores_the_exported_notice_without_the_original_layout(
    project, external_notice_template, tmp_path, monkeypatch, target, mode
):
    """The reader needs only the saved recipe, including its shared notice."""
    unpacked = unpack_transfer_sdist(
        project, external_notice_template, tmp_path, monkeypatch, target, mode
    )
    assert_transfer_in_fresh_cache(
        unpacked, target, external_notice_template, tmp_path, monkeypatch, None
    )


@pytest.mark.req("SP-ASHIBA-012")
@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-034")
@pytest.mark.req("SP-ASHIBA-063")
@pytest.mark.parametrize("target", ["linux-x86_64", "macos-aarch64"])
def test_rebuilding_sdist_after_unfetched_sources_uses_the_same_extraction(
    project,
    source_transfer_template,
    partial_transfer_template,
    tmp_path,
    monkeypatch,
    target,
):
    """Rebuilding fills missing export sources and keeps the input archive intact."""
    unpacked = unpack_transfer_sdist(
        project, source_transfer_template, tmp_path, monkeypatch, target
    )
    before = bundled_example(unpacked)
    _, locked, _ = source_transfer_template
    template, _ = partial_transfer_template
    home = shutil.copytree(template, tmp_path / "partial")
    monkeypatch.setenv("ASHIBA_CONAN_HOME", str(home))
    output = tmp_path / "rebuilt"
    restores = []
    commands = observe_processes(monkeypatch, restore_homes=restores)
    name = build.build_sdist(output)
    assert restores.count(home) == 1
    assert not any(c[1] in ("export", "source") for c in commands)
    cache = checked_conan(
        "2.34.0", tmp_path / "inspect", environ={**os.environ, "CONAN_HOME": str(home)}
    )
    assert recipe_trees(cache, locked) == source_transfer_template[2]
    assert bundled_example(unpacked) == before
    with tarfile.open(output / name) as package:
        package.extractall(tmp_path / "retry", filter="data")
    rebuilt = tmp_path / "retry" / name.removesuffix(".tar.gz")
    monkeypatch.chdir(rebuilt)
    assert_transfer_in_fresh_cache(
        rebuilt, target, source_transfer_template, tmp_path, monkeypatch
    )


def run_cache_conan(home, *args, **environment):
    return subprocess.run(
        ["conan", *args],
        env={**os.environ, "CONAN_HOME": str(home), **environment},
        check=True,
        capture_output=True,
        text=True,
    )


def assert_sdist_recipe_builds(sdist, reference, tmp_path):
    name = reference.split("/")[0]
    home = tmp_path / "fresh-home"
    bundle = tmp_path / "saved.tgz"
    with tarfile.open(sdist) as archive:
        bundle.write_bytes(
            archive.extractfile(
                f"{sdist.name.removesuffix('.tar.gz')}/ashiba-recipes/{name}/recipe.tgz"
            ).read()
        )
    run_cache_conan(home, "cache", "restore", str(bundle))
    export = Path(run_cache_conan(home, "cache", "path", reference).stdout.strip())
    assert (export.parent / "es").is_dir()
    run_cache_conan(home, "cache", "check-integrity", reference)
    build_cached_recipe(home, reference, tmp_path)
    return export.parent / "es"


def build_cached_recipe(home, reference, tmp_path):
    profile = tmp_path / "empty-profile"
    system = {"darwin": "Macos", "win32": "Windows"}.get(sys.platform, "Linux")
    profile.write_text(f"[settings]\nos={system}\n")
    run_cache_conan(
        home,
        "install",
        "--requires",
        reference,
        "--build=missing",
        "-nr",
        "-pr:h",
        str(profile),
        "-pr:b",
        str(profile),
        "-of",
        str(tmp_path / "local-build"),
    )


@pytest.mark.req("SP-ASHIBA-009")
@pytest.mark.req("SP-ASHIBA-037")
@pytest.mark.req("SP-ASHIBA-063")
@pytest.mark.parametrize(
    ("mode", "scenario"),
    [
        ("offline", "offline"),
        ("release", "available"),
        ("development", "unregistered"),
        ("development", "disabled"),
        ("development", "different-revision"),
        ("development", "second-remote"),
    ],
)
def test_sdist_refetches_locked_file_exports_or_preserves_the_previous_sdist(
    project,
    wheel_recipe_template,
    partial_recipe_template,
    wheel_platforms,
    tmp_path,
    monkeypatch,
    mode,
    scenario,
):
    """A missing es uses only declared remotes and never changes the selected recipe."""
    host, other = wheel_platforms
    template, lock = partial_recipe_template
    _, reference, contents = wheel_recipe_template
    home = Path(shutil.copytree(template, tmp_path / "partial"))
    shutil.copyfile(lock, project / "conan.lock")
    if scenario in ("different-revision", "second-remote"):
        changed = Path(
            shutil.copytree(template.parent / "index", tmp_path / "different-index")
        )
        (changed / "recipes/accelerator/all/accelerator.cpp").write_text("different")
        run_cache_conan(
            home, "remote", "add", "wrong", str(changed), "--type=local-recipes-index"
        )
    if scenario == "disabled":
        run_cache_conan(home, "remote", "disable", "sample")
    remotes = {
        "unregistered": ["absent"],
        "different-revision": ["wrong"],
        "second-remote": ["wrong", "sample"],
    }.get(scenario, ["sample"])
    with (project / "pyproject.toml").open("a") as config:
        config.write(
            f"[tool.ashiba.platforms.{other}]\nremotes = {json.dumps(remotes)}\n"
            f"[tool.ashiba.platforms.{other}.recipes]\n"
            f'location = "absent.tgz"\nsha256 = "{"0" * 64}"\n'
            'names = ["accelerator"]\ninclude-sdist = true\n'
            f"[tool.ashiba.platforms.{host}]\nremotes = false\n"
        )
    monkeypatch.setenv("CONAN_HOME", str(home))
    monkeypatch.setenv("ASHIBA_MODE", mode)
    export = Path(run_cache_conan(home, "cache", "path", reference).stdout.strip())
    before = recipe_snapshot(export.parent)
    remote_config = (home / "remotes.json").read_bytes()
    calls = observe_processes(monkeypatch)
    output = tmp_path / "sdist"
    output.mkdir()
    existing = output / "tiny_consumer-1.0.tar.gz"
    existing.write_bytes(b"previous release")
    if scenario in ("available", "second-remote"):
        assert build.build_sdist(output) == existing.name
        sources = assert_sdist_recipe_builds(existing, reference, tmp_path)
        assert (sources / "accelerator.cpp").read_bytes() == contents
    else:
        with pytest.raises(AshibaError) as caught:
            build.build_sdist(output)
        expected = {
            "offline": "export sources",
            "unregistered": "absent",
            "disabled": "disabled",
            "different-revision": "download",
        }
        assert_sdist_mismatch(caught.value, other, reference, expected[scenario])
        assert existing.read_bytes() == b"previous release"
        assert list(output.iterdir()) == [existing]
    downloads = [c for c in calls if c[1] == "download"]
    assert len(downloads) == {
        "available": 1,
        "second-remote": 2,
        "different-revision": 1,
    }.get(scenario, 0)
    for command in downloads:
        assert reference in command and "--only-recipe" in command
    if len(downloads) == 2:
        assert downloads[0][-1] != downloads[1][-1]
    assert recipe_snapshot(export.parent) == before
    assert not (export.parent / "es").exists()
    assert (home / "remotes.json").read_bytes() == remote_config


@pytest.fixture(scope="session")
def empty_exports_template(tmp_path_factory, run_conan):
    root = tmp_path_factory.mktemp("empty-exports")
    recipe = layout_recipe_template(
        root, '    name = "example"\n    exports_sources = "missing/*"\n'
    )
    partial_root = root / "partial"
    partial_root.mkdir()
    home, _ = cache_without_sources(partial_root, run_conan, recipe, None)
    return recipe, home


def remove_empty_sources(bundle):
    payload = io.BytesIO()
    with (
        tarfile.open(fileobj=bundle) as original,
        tarfile.open(fileobj=payload, mode="w:gz") as altered,
    ):
        for member in original:
            if member.name.endswith("/es"):
                assert member.isdir()
                continue
            altered.addfile(
                member, original.extractfile(member) if member.isfile() else None
            )
    return payload.getvalue()


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-063")
@pytest.mark.parametrize(
    "scenario",
    [
        "complete-development",
        "complete-offline",
        "refetch",
        "rebuild",
        "altered-output",
    ],
)
def test_sdist_preserves_or_refetches_an_empty_export_sources_directory(
    project,
    empty_exports_template,
    tmp_path,
    monkeypatch,
    wheel_platforms,
    scenario,
):
    """Conan needs the empty directory even though the manifest lists no sources."""
    target = wheel_platforms[0]
    template, partial = empty_exports_template
    _, reference, _ = template
    original = configure_example_sdist(
        project, template, tmp_path, monkeypatch, target, "offline"
    )
    home = Path(os.environ["CONAN_HOME"])
    config = project / "pyproject.toml"
    if scenario != "refetch":
        remotes = '["sample"]' if scenario == "rebuild" else "false"
        config.write_text(
            config.read_text().replace(
                f"[tool.ashiba.platforms.{target}.recipes]",
                f"[tool.ashiba.platforms.{target}]\nremotes = {remotes}\n"
                f"[tool.ashiba.platforms.{target}.recipes]",
            )
        )
    if scenario == "rebuild":
        name = build.build_sdist(tmp_path / "initial")
        with tarfile.open(tmp_path / "initial" / name) as archive:
            archive.extractall(tmp_path / "extracted", filter="data")
        unpacked = tmp_path / "extracted" / name.removesuffix(".tar.gz")
        bundle = unpacked / "ashiba-recipes/example/recipe.tgz"
        bundle.write_bytes(remove_empty_sources(io.BytesIO(bundle.read_bytes())))
        monkeypatch.chdir(unpacked)
    if scenario in ("refetch", "rebuild"):
        # Use a distinct home with an actual recipe-only Conan cache.
        home = Path(shutil.copytree(partial, tmp_path / "lazy-home"))
        monkeypatch.setenv("CONAN_HOME", str(home))
        if scenario == "refetch":
            run_cache_conan(home, "remote", "remove", "conancenter")
            run_cache_conan(home, "remote", "rename", "sample", "conancenter")
    if scenario != "complete-offline":
        monkeypatch.setenv("ASHIBA_MODE", "development")
    original.unlink()
    export = Path(run_cache_conan(home, "cache", "path", reference).stdout.strip())
    calls = observe_processes(monkeypatch)
    output = tmp_path / "dist"
    if scenario == "altered-output":
        output.mkdir()
        previous = output / "tiny_consumer-1.0.tar.gz"
        previous.write_bytes(b"previous release")
        addfile = tarfile.TarFile.addfile

        def substitute(package, info, fileobj=None):
            if info.name.endswith("/ashiba-recipes/example/recipe.tgz"):
                replacement = remove_empty_sources(fileobj)
                info.size = len(replacement)
                fileobj = io.BytesIO(replacement)
            addfile(package, info, fileobj)

        monkeypatch.setattr(tarfile.TarFile, "addfile", substitute)
        with pytest.raises(AshibaError) as caught:
            build.build_sdist(output)
        assert_sdist_mismatch(caught.value, target, reference, "export sources")
        assert previous.read_bytes() == b"previous release"
        return
    name = build.build_sdist(output)
    refetch = scenario in ("refetch", "rebuild")
    downloads = [c for c in calls if c[1] == "download"]
    assert len(downloads) == int(refetch)
    assert (export.parent / "es").is_dir() is not refetch
    if not refetch:
        assert not any(c[1] in ("remote", "export") for c in calls)
    assert not list(
        assert_sdist_recipe_builds(output / name, reference, tmp_path).iterdir()
    )


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-009")
@pytest.mark.parametrize("scenario", ["complete", "lazy", "legacy", "offline"])
def test_prepare_only_repairs_missing_sources_from_a_complete_sdist(
    project,
    empty_exports_template,
    tmp_path,
    monkeypatch,
    wheel_platforms,
    scenario,
):
    """Online preparation repairs a lazy cache and still reads legacy bundles."""
    target = wheel_platforms[0]
    template, partial = empty_exports_template
    _, reference, _ = template
    unpacked = unpack_transfer_sdist(
        project, template, tmp_path, monkeypatch, target, "offline"
    )
    settings = load_wheel_platform(unpacked, target, monkeypatch)
    home = tmp_path / "reading-home"
    if scenario == "complete":
        shutil.copytree(template[0].parent / "seed-home", home)
    elif scenario == "legacy":
        bundle = unpacked / "ashiba-recipes/example/recipe.tgz"
        bundle.write_bytes(remove_empty_sources(io.BytesIO(bundle.read_bytes())))
    else:
        shutil.copytree(partial, home)

    before = recipe_snapshot(home / "p")
    restores = []
    observe_processes(monkeypatch, restore_homes=restores)
    mode = "offline" if scenario == "offline" else "development"
    result = build.prepare(
        replace(settings, mode=mode, stage="recipes", conan_home=home)
    )
    assert result.recipe_references == (reference,)
    assert restores.count(home) == int(scenario in ("lazy", "legacy"))
    export = Path(run_cache_conan(home, "cache", "path", reference).stdout.strip())
    assert (export.parent / "es").is_dir() == (scenario in ("complete", "lazy"))
    if scenario == "offline":
        assert recipe_snapshot(home / "p") == before
    if scenario in ("complete", "lazy"):
        build_cached_recipe(home, reference, tmp_path)


@pytest.mark.req("SP-ASHIBA-063")
@pytest.mark.req("SP-ASHIBA-010")
@pytest.mark.req("SP-ASHIBA-040")
@pytest.mark.parametrize("scenario", ["file", "failure", "directory-link"])
def test_sdist_refetches_from_the_selected_authenticated_conan_home(
    project,
    tmp_path,
    monkeypatch,
    wheel_platforms,
    capsys,
    scenario,
):
    """Use the saved login to download exact exports and hide private diagnostics."""
    root = tmp_path / "publisher"
    body = '    name = "example"\n'
    if scenario == "directory-link":
        # Probe the same operation that the publishing recipe needs on this host.
        target = tmp_path / "link-target"
        target.mkdir()
        try:
            (tmp_path / "link").symlink_to(target.name, target_is_directory=True)
        except (OSError, NotImplementedError):
            pytest.skip(
                "Creating directory symlinks requires OS support and permission"
            )
        body += (
            "    def export_sources(self):\n"
            "        root = Path(self.export_sources_folder)\n"
            '        (root / "data").mkdir()\n'
            '        (root / "data/value.txt").write_bytes(b"published")\n'
            '        (root / "link").symlink_to("data", target_is_directory=True)\n'
            "    def build(self):\n"
            '        data = Path(self.source_folder) / "link/value.txt"\n'
            '        assert data.read_bytes() == b"published"\n'
        )
    else:
        body += '    exports_sources = "example.cpp"\n'
    template = layout_recipe_template(root, body)
    _, reference, _ = template
    target = wheel_platforms[0]
    original = configure_example_sdist(
        project, template, tmp_path, monkeypatch, target, "development"
    )
    original.unlink()
    home = tmp_path / "build-home"
    export = Path(
        run_cache_conan(root / "seed-home", "cache", "path", reference).stdout.strip()
    )
    sources = io.BytesIO()
    with tarfile.open(fileobj=sources, mode="w:gz") as archive:
        for member in sorted((export.parent / "es").iterdir()):
            archive.add(member, arcname=member.name)
    files = {
        name: (export / name).read_bytes()
        for name in ("conanfile.py", "conanmanifest.txt")
    }
    files["conan_sources.tgz"] = sources.getvalue()
    revision = reference.split("#")[1]
    route = "/v2/conans/example/1.0/_/_"
    files_route = f"{route}/revisions/{revision}/files"
    source_route = f"{files_route}/conan_sources.tgz"
    token = "synthetic-conan-bearer"
    diagnostic = "synthetic authenticated diagnostic"
    paths = []

    class RecipeRemote(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            path = self.path
            paths.append(path)
            auth = self.headers.get("Authorization", "")
            rev = {"revision": revision, "time": "2026-01-01T00:00:00.000+00:00"}
            code = 200
            mime = "text/plain"
            if path == "/v1/ping":
                data = b"pong"
            elif path == "/v2/users/authenticate" and auth.startswith("Basic "):
                data = token.encode()
            elif auth != f"Bearer {token}":
                code, data = 401, b"fixture login required"
            elif path == "/v2/users/check_credentials":
                data = b"ok"
            elif path == f"{route}/revisions":
                data = json.dumps({"revisions": [rev]}).encode()
                mime = "application/json"
            elif path == files_route:
                data = json.dumps({"files": dict.fromkeys(files, {})}).encode()
                mime = "application/json"
            elif path == source_route and scenario == "failure":
                code, data = 403, f"{diagnostic}: {token}".encode()
            elif (
                path.startswith(f"{files_route}/") and path.rsplit("/", 1)[-1] in files
            ):
                data = files[path.rsplit("/", 1)[-1]]
                mime = "application/octet-stream"
            else:
                code, data = 404, b"unknown fixture path"
            self.send_response(code)
            self.send_header("X-Conan-Server-Capabilities", "revisions")
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(("127.0.0.1", 0), RecipeRemote) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            run_cache_conan(
                home,
                "remote",
                "add",
                "fixture",
                f"http://127.0.0.1:{server.server_port}",
            )
            config = project / "pyproject.toml"
            config.write_text(
                config.read_text().replace(
                    f"[tool.ashiba.platforms.{target}.recipes]",
                    f'[tool.ashiba.platforms.{target}]\nremotes = ["fixture"]\n'
                    f"[tool.ashiba.platforms.{target}.recipes]",
                )
            )
            run_cache_conan(
                home,
                "graph",
                "info",
                "--requires",
                reference,
                "-r",
                "fixture",
                "-pr:h",
                str(project / "profile"),
                "-pr:b",
                str(project / "profile"),
                CONAN_LOGIN_USERNAME_FIXTURE="fixture-user",
                CONAN_PASSWORD_FIXTURE="fixture-password",
            )
            selected = Path(
                run_cache_conan(home, "cache", "path", reference).stdout.strip()
            )
            assert source_route not in paths and not (selected.parent / "es").exists()
            output = tmp_path / "dist"
            if scenario == "failure":
                with pytest.raises(AshibaError) as caught:
                    build.build_sdist(output)
                assert_sdist_mismatch(caught.value, target, reference, "download")
                captured = capsys.readouterr()
                for private in (token, diagnostic, ".log"):
                    assert private not in (
                        str(caught.value) + captured.out + captured.err
                    )
                assert not list(output.glob("*.tar.gz"))
                assert not list(tmp_path.glob("t/ashiba-sdist-*/logs/*"))
            else:
                name = build.build_sdist(output)
                restored = assert_sdist_recipe_builds(
                    output / name, reference, tmp_path
                )
                if scenario == "directory-link":
                    assert (restored / "link").is_symlink()
                    assert (restored / "link").readlink() == Path("data")
                    assert (restored / "link/value.txt").read_bytes() == b"published"
                else:
                    assert (
                        restored / "example.cpp"
                    ).read_bytes() == b"int answer = 42;\n"
            assert source_route in paths and not (selected.parent / "es").exists()
        finally:
            server.shutdown()
            thread.join()


@pytest.fixture(scope="session")
def shifted_recipe_template(tmp_path_factory, recipe_project_template):
    """Export both revisions of a recipe that adds src/ to every source path."""
    template, reference, _, _ = recipe_project_template
    root = tmp_path_factory.mktemp("shifted-recipe")
    recipe = root / "sdk"
    shutil.copytree(template / "recipes" / "sdk", recipe)
    with (recipe / "conanfile.py").open("a") as file:
        file.write(
            "    def export_sources(self):\n"
            "        import os\n"
            "        from conan.tools.files import copy\n"
            '        copy(self, "*.cpp", src=self.recipe_folder,\n'
            '             dst=os.path.join(self.export_sources_folder, "src"))\n'
        )
    (recipe / "main.cpp").write_bytes(b"int main() {}\n")
    locked = seed_conan(root).export_recipe(recipe, reference)
    (recipe / "src").mkdir()
    (recipe / "main.cpp").rename(recipe / "src" / "main.cpp")
    comparison = seed_conan(root / "comparison")
    moved = comparison.export_recipe(recipe, reference)
    assert moved != locked
    assert (comparison.recipe_source_folder(moved) / "src/src/main.cpp").is_file()
    return root / "seed-home", locked, moved


@pytest.fixture
def shifted_recipe(shifted_recipe_template, recipe_project, tmp_path, monkeypatch):
    template, locked, moved = shifted_recipe_template
    home = tmp_path / "shifted-home"
    shutil.copytree(template, home)
    monkeypatch.setenv("CONAN_HOME", str(home))
    _, _, _, archive = recipe_project
    archive.unlink()
    return locked, moved


@pytest.mark.req("SP-ASHIBA-063")
@pytest.mark.parametrize("mode", ["offline", "development"])
def test_sdist_restores_the_locked_source_subdirectory(
    project, shifted_recipe, tmp_path, monkeypatch, mode
):
    """The exported src/main.cpp keeps its original path after restoration."""
    locked, _ = shifted_recipe
    (project / "conan.lock").write_text(json.dumps({"requires": [locked]}))
    monkeypatch.setenv("ASHIBA_MODE", mode)
    output = tmp_path / "dist"
    name = build.build_sdist(output)
    with tarfile.open(output / name) as archive:
        archive.extractall(tmp_path / "unpacked", filter="data")
    unpacked = tmp_path / "unpacked" / name.removesuffix(".tar.gz")
    result = build.prepare(
        replace(
            build.load_settings(unpacked),
            mode="development",
            stage="recipes",
            conan_home=tmp_path / "read-home",
            output=tmp_path / "out",
        )
    )
    assert result.recipe_references == (locked,)
    assert (
        result.recipe_folders["sdk"] / "src/main.cpp"
    ).read_bytes() == b"int main() {}\n"


@pytest.mark.req("SP-ASHIBA-063")
@pytest.mark.parametrize("binding", ["object", "callable"])
def test_sdist_reports_the_platform_selected_by_the_wrapper(
    project, shifted_recipe, tmp_path, monkeypatch, binding
):
    """A wrapper's single wheel setting identifies the platform with the mismatch."""
    locked, moved = shifted_recipe
    (project / "linux.lock").write_text(json.dumps({"requires": [locked]}))
    (project / "mac.lock").write_text(json.dumps({"requires": [moved]}))
    with (project / "pyproject.toml").open("a") as config:
        config.write(
            '[tool.ashiba.platforms.linux-x86_64]\nlockfile = "linux.lock"\n'
            '[tool.ashiba.platforms.macos-aarch64]\nlockfile = "mac.lock"\n'
        )
    monkeypatch.setenv("ASHIBA_MODE", "offline")
    settings = load_wheel_platform(project, "linux-x86_64", monkeypatch)
    assert settings.lockfile == project / "linux.lock"
    backend = build.Backend(
        settings=settings if binding == "object" else lambda config: settings
    )
    output = tmp_path / "dist"
    source = checked_conan("2.34.0", tmp_path / "inspect").recipe_source_folder(locked)
    (source / "src/main.cpp").rename(tmp_path / "withheld")
    with pytest.raises(AshibaError) as caught:
        backend.build_sdist(output)
    assert_sdist_mismatch(caught.value, "linux-x86_64", locked, "integrity")
    assert not list(output.glob("*.tar.gz"))


@pytest.mark.req("SP-ASHIBA-012")
@pytest.mark.req("SP-ASHIBA-063")
def test_sdist_keeps_a_file_exported_from_outside_the_recipe(
    project, recipe_project, tmp_path, monkeypatch
):
    """The cached export carries the notice when the recipe needs its parent."""
    conan = seed_conan(tmp_path)
    _, reference, _, _ = recipe_project
    recipe = tmp_path / "recipes" / "sdk"
    (recipe.parent / "NOTICE").write_text("outside the recipe\n")
    with (recipe / "conanfile.py").open("a") as file:
        file.write(
            "    def export(self):\n"
            "        from pathlib import Path\n"
            "        import shutil\n"
            '        shutil.copyfile(Path(self.recipe_folder).parent / "NOTICE",\n'
            '                        Path(self.export_folder) / "NOTICE")\n'
        )
    locked = conan.export_recipe(recipe, reference)
    (project / "conan.lock").write_text(json.dumps({"requires": [locked]}))
    monkeypatch.setenv("CONAN_HOME", conan.environment["CONAN_HOME"])
    output = tmp_path / "dist"
    (recipe.parent / "NOTICE").unlink()
    name = build.build_sdist(output)
    with tarfile.open(output / name) as archive:
        assert saved_files(archive, "sdk")["e/NOTICE"].decode().splitlines() == [
            "outside the recipe"
        ]


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-063")
def test_sdist_checks_cache_save_support_only_for_bundles(
    recipe_project, project, tmp_path, monkeypatch, python_command
):
    """Only a request to bundle a recipe needs Conan's --no-source option."""
    installed = shutil.which("conan")
    executable = python_command(
        tmp_path / "old-cli",
        "conan",
        "import subprocess, sys\n"
        "if sys.argv[1:3] == ['cache', 'save']:\n"
        "    if '--help' in sys.argv:\n"
        "        print('usage: conan cache save [--file FILE]')\n"
        "        sys.exit(0)\n"
        "    sys.exit(2)\n"
        f"sys.exit(subprocess.call([{installed!r}, *sys.argv[1:]]))\n",
    )
    monkeypatch.setenv("CONAN_HOME", str(tmp_path / "seed-home"))
    settings = build.load_settings(project, overrides={"conan-executable": executable})
    calls = observe_processes(monkeypatch)
    empty = replace(settings, recipes=replace(settings.recipes, names=()))
    build.Backend(settings=empty).build_sdist(tmp_path / "empty")
    assert calls == []
    with pytest.raises(AshibaError) as caught:
        build.Backend(settings=settings).build_sdist(tmp_path / "dist")
    assert "2.34.0" in caught.value.reason
    assert "--no-source" in str(caught.value)
    assert "Conan" in caught.value.next_action
    assert not (tmp_path / "dist").exists()
    assert not any(c[1] in ("export", "source") for c in calls)


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-063")
@pytest.mark.skipif(os.name == "nt", reason="Windows chmod cannot set directory modes")
@pytest.mark.parametrize("mode", [0o700, 0o755])
def test_sdist_keeps_the_locked_directory_permissions_record(
    project, tmp_path, monkeypatch, mode
):
    """An export hook records the original permissions even across different umasks."""
    root = tmp_path / "original"
    folder = root / "recipes" / "example" / "assets"
    folder.mkdir(parents=True)
    folder.chmod(mode)
    (folder / "sample.txt").write_text("asset")
    template = layout_recipe_template(
        root,
        '    name = "example"\n    exports = "assets/*"\n'
        "    def export_sources(self):\n"
        '        assets = Path(self.recipe_folder) / "assets"\n'
        '        path = Path(self.export_sources_folder) / "permissions.txt"\n'
        "        path.write_text(oct(assets.stat().st_mode & 0o777))\n",
    )
    assert template[2][1]["permissions.txt"] == oct(mode).encode()
    target = "linux-x86_64"
    mask = os.umask(0o077 if mode == 0o755 else 0o022)
    try:
        unpacked = unpack_transfer_sdist(
            project, template, tmp_path, monkeypatch, target, "offline"
        )
    finally:
        os.umask(mask)
    assert_transfer_in_fresh_cache(
        unpacked, target, template, tmp_path, monkeypatch, "permissions.txt"
    )


@pytest.fixture(
    scope="session",
    params=[0o2000, 0o1000, 0o3000],
    ids=["setgid", "sticky", "setgid-sticky"],
)
def directory_mode_recipe(tmp_path_factory, request):
    """Conan inherits setgid from storage and the recipe can add sticky."""
    special = request.param
    if special & 0o2000 and sys.platform != "linux":
        pytest.skip("This case requires Linux setgid directory inheritance")
    root = tmp_path_factory.mktemp("directory-mode")
    storage = root / "seed-home" / "p"
    storage.mkdir(parents=True)
    parent_mode = 0o700 | (special & 0o2000)
    storage.chmod(parent_mode)
    assert storage.stat().st_mode & 0o7777 == parent_mode
    template = layout_recipe_template(
        root,
        '    name = "example"\n'
        "    def export_sources(self):\n"
        '        assets = Path(self.export_sources_folder) / "assets"\n'
        "        assets.mkdir()\n"
        f"        assets.chmod(assets.stat().st_mode | {special & 0o1000:#o})\n"
        '        (assets / "data.txt").write_bytes(b"example")\n',
    )
    return template, special


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-063")
@pytest.mark.skipif(os.name == "nt", reason="Windows chmod cannot set directory modes")
@pytest.mark.parametrize("source", ["sdist", "cli"])
def test_locked_recipe_with_setgid_or_sticky_directories(
    project,
    directory_mode_recipe,
    tmp_path,
    monkeypatch,
    wheel_platforms,
    run_conan,
    source,
):
    """An sdist or a direct Conan save restores both locked trees in an empty cache."""
    template, special = directory_mode_recipe
    target, _ = wheel_platforms
    if source == "sdist":
        unpacked = unpack_transfer_sdist(
            project, template, tmp_path, monkeypatch, target, "offline"
        )
    else:
        original = configure_example_sdist(
            project, template, tmp_path, monkeypatch, target, "offline"
        )
        original.unlink()
        save_recipe_with_cli(project, template[1], run_conan)
        unpacked = project

    with tarfile.open(unpacked / "ashiba-recipes/example/recipe.tgz") as package:
        modes = {m.name.split("/", 1)[1]: m.mode & 0o7000 for m in package if m.isdir()}
    assert modes["e"] == modes["es"] == special & 0o2000
    assert modes["es/assets"] == special
    assert_transfer_in_fresh_cache(
        unpacked, target, template, tmp_path, monkeypatch, "assets/data.txt"
    )


@pytest.fixture(scope="session")
def saved_recipe(tmp_path_factory, wheel_recipe_template, run_conan):
    """Use the pinned CLI to create a real cache archive with export sources."""
    source, reference, payload = wheel_recipe_template
    root = tmp_path_factory.mktemp("saved-recipe")
    home = shutil.copytree(source.parent / "seed-home", root / "home")
    bundle = root / "recipe.tgz"
    env = {**os.environ, "CONAN_HOME": str(home), "TMPDIR": str(root)}
    metadata = run_conan(
        ["conan", "cache", "path", reference, "--folder=metadata"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    (Path(metadata.stdout.strip()) / "info.txt").write_bytes(b"recipe metadata")
    run_conan(
        ["conan", "cache", "save", reference, "--no-source", "--file", str(bundle)],
        env=env,
        capture_output=True,
        check=True,
    )
    return bundle, reference, payload


@pytest.fixture
def recipe_bundle(saved_recipe, tmp_path, project, monkeypatch, wheel_platforms):
    bundle, locked, payload = saved_recipe
    home = shutil.copytree(bundle.parent / "home", tmp_path / "home")
    monkeypatch.setenv("CONAN_HOME", str(home))
    (project / "conanfile.py").touch()
    (project / "profile").touch()
    (project / "conan.lock").write_text(json.dumps({"requires": [locked]}))
    (project / "PKG-INFO").touch()
    with (project / "pyproject.toml").open("a") as config:
        config.write(
            f"[tool.ashiba.platforms.{wheel_platforms[0]}.recipes]\n"
            f'location = "absent.tgz"\nsha256 = "{"0" * 64}"\n'
            'names = ["accelerator"]\ninclude-sdist = true\n'
        )
    folder = project / "ashiba-recipes" / "accelerator"
    folder.mkdir(parents=True)
    archive = shutil.copyfile(bundle, folder / "recipe.tgz")
    settings = build.load_settings(project, overrides={"stage": "recipes"})
    return archive, settings, locked, payload


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-040")
@pytest.mark.req("SP-ASHIBA-063")
def test_sdist_round_trip_preserves_a_plus_in_the_recipe_name(
    recipe_project, project, tmp_path, monkeypatch
):
    """A recipe named lib+c survives bundling and preparation in a fresh cache."""
    conan = seed_conan(tmp_path)
    _, _, _, original = recipe_project
    recipe = tmp_path / "recipes" / "sdk"
    source = recipe / "conanfile.py"
    source.write_text(source.read_text().replace('"sdk"', '"lib+c"'))
    locked = conan.export_recipe(recipe, "lib+c/1.0#" + "0" * 32)
    (project / "conan.lock").write_text(json.dumps({"requires": [locked]}))
    config = project / "pyproject.toml"
    config.write_text(config.read_text().replace('["sdk"]', '["lib+c"]'))
    monkeypatch.setenv("CONAN_HOME", conan.environment["CONAN_HOME"])
    original.unlink()

    output = tmp_path / "dist"
    name = build.build_sdist(output)
    with tarfile.open(output / name) as package:
        package.extractall(tmp_path / "unpacked", filter="data")
    unpacked = tmp_path / "unpacked" / name.removesuffix(".tar.gz")
    settings = build.load_settings(unpacked, overrides={"stage": "recipes"})
    result = build.prepare(replace(settings, conan_home=tmp_path / "reader"))
    assert result.recipe_references == (locked,)
    assert (result.recipe_folders["lib+c"] / "conanfile.py").read_bytes() == (
        source.read_bytes()
    )
    assert not (settings.output / "logs").exists()


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-063")
def test_sdist_and_preparation_ignore_unrelated_binary_contents(
    recipe_bundle, project, tmp_path, run_conan, write_profile, monkeypatch
):
    """A file added to a binary cannot prevent saving or reusing its recipe."""
    _, settings, locked, payload = recipe_bundle
    profile = write_profile(project / "profile")
    result = run_conan(
        [
            "conan",
            "install",
            f"--requires={locked}",
            "--build=missing",
            "--no-remote",
            "-pr:h",
            str(profile),
            "-pr:b",
            str(profile),
            "-of",
            str(tmp_path / "install"),
            "--format=json",
        ],
        capture_output=True,
        check=True,
    )
    nodes = json.loads(result.stdout)["graph"]["nodes"]
    binary = next(node for node in nodes.values() if node.get("ref") == locked)
    extra = Path(binary["package_folder"]) / "unrelated.txt"
    extra.write_bytes(b"binary only")

    monkeypatch.setenv("ASHIBA_MODE", "offline")
    output = tmp_path / "dist"
    name = build.build_sdist(output)
    with tarfile.open(output / name) as package:
        assert saved_files(package, "accelerator")["es/accelerator.cpp"] == payload
    prepared = build.prepare(replace(settings, mode="development"))
    assert prepared.recipe_references == (locked,)
    assert extra.read_bytes() == b"binary only"


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-040")
@pytest.mark.req("SP-ASHIBA-063")
def test_extra_recipe_export_stops_bundling_and_logs_the_preparation_failure(
    recipe_bundle, tmp_path, monkeypatch
):
    """Both operations reject a modified recipe and preserve the local change."""
    # Conan only names the modified file when diagnostics are enabled.
    monkeypatch.delenv("CONAN_LOG_LEVEL", raising=False)
    _, settings, locked, _ = recipe_bundle
    conan = checked_conan("2.34.0", settings.output)
    extra = conan.recipe_folder(locked) / "modified.txt"
    extra.write_bytes(b"recipe change")
    monkeypatch.setenv("ASHIBA_MODE", "offline")
    output = tmp_path / "dist"
    with pytest.raises(AshibaError, match=locked):
        build.build_sdist(output)
    assert not list(output.glob("*.tar.gz"))
    with pytest.raises(AshibaError) as caught:
        build.prepare(replace(settings, mode="development"))
    log = settings.output / "logs" / "check-recipe-integrity.log"
    assert str(log) in caught.value.reason and locked in caught.value.reason
    assert extra.name in log.read_text(encoding="utf-8")
    assert "ASHIBA_PACKAGE_STORAGE" in caught.value.next_action
    assert extra.read_bytes() == b"recipe change"


@pytest.mark.req("SP-ASHIBA-012")
@pytest.mark.req("SP-ASHIBA-040")
@pytest.mark.parametrize(
    "command, isolated, log_name",
    [
        ("save", False, "cache-save.log"),
        ("save-help", False, "cache-save.log"),
        ("restore", False, "cache-restore.log"),
        ("restore", True, "cache-restore.log"),
        ("check-integrity", False, "check-recipe-integrity.log"),
        ("check-integrity", True, "check-recipe-integrity.log"),
        ("path", False, "cache-path.log"),
        ("path", True, "cache-path.log"),
        ("list", False, "cache-path.log"),
    ],
)
@pytest.mark.parametrize("credentials", [False, True], ids=["anonymous", "auth"])
def test_recipe_cache_logs_follow_the_home_used_by_the_failed_command(
    recipe_bundle,
    project,
    tmp_path,
    monkeypatch,
    command,
    isolated,
    log_name,
    credentials,
):
    """Only anonymous failures report a log with both streams in the output."""
    _, settings, locked, _ = recipe_bundle
    home = Path(os.environ["CONAN_HOME"])
    if command == "restore" and not isolated:
        home = tmp_path / "empty"
    if isolated:
        # A probe from the caller's cwd would consult the wrong home.
        (project / ".conanrc").write_text(f"conan_home={home.as_posix()}\n")
        (home / "credentials.json").write_text("{}")
    run = subprocess.run
    failures = []

    def fail_cache_command(args, **kwargs):
        if args[1] in ("cache", "list"):
            actual = args[2] if args[1] == "cache" else "list"
            if "--help" in args:
                actual += "-help"
            target = Path(kwargs["env"]["CONAN_HOME"])
            if actual == command and (target != home) == isolated:
                if credentials:
                    (target / "credentials.json").write_text("{}")
                failures.append(actual)
                return subprocess.CompletedProcess(args, 1, "sample out", "sample err")
        return run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fail_cache_command)
    with pytest.raises(AshibaError) as caught:
        if command.startswith("save"):
            # Inspect the hook's output before its temporary directory is removed.
            settings.output.mkdir()
            build.Backend()._sdist_recipes({}, settings.output)
        else:
            build.prepare(replace(settings, conan_home=home))
    assert failures == [command]
    error = caught.value
    assert "sample" not in str(error)
    if command == "save-help":
        assert "2.34.0" in str(error) and "--no-source" in error.next_action
    else:
        assert locked in error.reason and "ASHIBA_CONAN_HOME" in error.next_action
    log = settings.output / "logs" / log_name
    if credentials:
        assert not log.parent.exists()
        assert ".log" not in str(error)
    else:
        assert str(log) in str(error)
        assert log.read_text(encoding="utf-8") == "sample out\nsample err"


def retained_sdist_log(error, temporary, name, *, cleanup_failed=False):
    assert "Conan output is in " in error.reason
    log = Path(error.reason.split("Conan output is in ", 1)[1])
    assert log.is_file()
    assert log.name == name and log.is_relative_to(temporary)
    if not cleanup_failed:
        assert all(path == log or path in log.parents for path in temporary.rglob("*"))
    return log.read_text(encoding="utf-8")


@pytest.mark.req("SP-ASHIBA-040")
@pytest.mark.req("SP-ASHIBA-063")
def test_sdist_retains_failed_remote_listing_log(
    project, empty_exports_template, tmp_path, monkeypatch, sdist_temp, wheel_platforms
):
    """Invalid remote configuration leaves the anonymous Conan diagnostics readable."""
    target, _ = wheel_platforms
    template, partial = empty_exports_template
    original = configure_example_sdist(
        project, template, tmp_path, monkeypatch, target, "development"
    )
    original.unlink()
    home = tmp_path / "build-home"
    shutil.copytree(partial / "p", home / "p")
    (home / "remotes.json").write_text("{invalid JSON", encoding="utf-8")
    for key in os.environ.copy():
        if re.fullmatch(r"(CONAN_LOGIN_USERNAME|CONAN_PASSWORD)(_.+)?", key.upper()):
            monkeypatch.delenv(key)

    run = subprocess.run
    listings = []

    def observe(args, **kwargs):
        result = run(args, **kwargs)
        if args[1:4] == ["remote", "list", "--format=json"]:
            listings.append(result)
        return result

    monkeypatch.setattr(subprocess, "run", observe)
    output = tmp_path / "sdist"
    with pytest.raises(AshibaError) as caught:
        build.build_sdist(output)

    (listing,) = listings
    assert listing.returncode and listing.stderr
    assert_sdist_mismatch(caught.value, target, template[1], "configure Conan remotes")
    log = retained_sdist_log(caught.value, sdist_temp, "list-remotes.log")
    assert log == listing.stdout + "\n" + listing.stderr
    assert not list(output.glob("*.tar.gz"))


@pytest.fixture
def sdist_export_requires_notice(project, recipe_project, tmp_path, monkeypatch):
    """Seed a locked recipe whose source archive lacks a file required by export."""
    conan = seed_conan(tmp_path)
    _, reference, _, archive = recipe_project
    recipe = tmp_path / "recipes" / "sdk"
    (recipe.parent / "NOTICE").write_text("outside the archive\n")
    with (recipe / "conanfile.py").open("a") as file:
        file.write(
            "    def export(self):\n"
            "        from pathlib import Path\n"
            "        import os, shutil\n"
            '        notice = Path(self.recipe_folder).parent / "NOTICE"\n'
            "        if not notice.exists():\n"
            '            os.write(1, b"fixture stdout\\n")\n'
            '            os.write(2, b"fixture stderr\\n")\n'
            '        shutil.copyfile(notice, Path(self.export_folder) / "NOTICE")\n'
        )
    locked = conan.export_recipe(recipe, reference)
    (project / "conan.lock").write_text(json.dumps({"requires": [locked]}))
    previous_digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    with tarfile.open(archive, "w:gz") as package:
        package.add(recipe, arcname="recipes/sdk")
    config = project / "pyproject.toml"
    config.write_text(
        config.read_text().replace(
            previous_digest, hashlib.sha256(archive.read_bytes()).hexdigest()
        )
    )
    # With no explicit Conan home, the hook must also clean its private cache.
    monkeypatch.delenv("CONAN_HOME", raising=False)
    monkeypatch.setenv("ASHIBA_MODE", "development")
    return conan.environment["CONAN_HOME"]


@pytest.mark.req("SP-ASHIBA-012")
@pytest.mark.req("SP-ASHIBA-040")
@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-034")
def test_sdist_retains_log_of_failed_recipe_export(
    project, sdist_export_requires_notice, tmp_path, sdist_temp
):
    """A failed real export leaves both streams readable after the hook exits."""
    before = set(project.rglob("*")), recipe_snapshot(project)
    output = tmp_path / "sdist"
    with pytest.raises(AshibaError) as caught:
        build.Backend().build_sdist(output)
    assert "export recipe" in str(caught.value)
    assert "read the Conan log" in caught.value.next_action
    contents = retained_sdist_log(caught.value, sdist_temp, "export-recipe.log")
    assert "fixture stdout" in contents and "fixture stderr" in contents
    assert "NOTICE" in contents
    assert not list(output.glob("*.tar.gz"))
    assert before == (set(project.rglob("*")), recipe_snapshot(project))


@pytest.mark.req("SP-ASHIBA-012")
@pytest.mark.req("SP-ASHIBA-040")
@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-034")
@pytest.mark.parametrize("command", ["export", "export-local", "restore"])
def test_sdist_logged_failure_survives_cleanup_error(
    project, sdist_export_requires_notice, tmp_path, monkeypatch, sdist_temp, command
):
    """A locked working file cannot hide the Conan failure or its completed log."""
    if command == "restore":
        monkeypatch.setenv("CONAN_HOME", sdist_export_requires_notice)
        monkeypatch.setenv("ASHIBA_MODE", "offline")
    elif command == "export-local":
        shutil.copytree(tmp_path / "recipes/sdk", project / "ashiba-recipes/sdk")
    exporting = command.startswith("export")
    log_name = "export-recipe.log" if exporting else "cache-restore.log"
    # The first failure is inside the unpacked archive or isolated restore home.
    blocked_file = "not-exported.txt" if exporting else "recipe.tgz"
    run = subprocess.run
    unlink = os.unlink
    attempts = []

    def fail_restore(args, **kwargs):
        if args[1:3] == ["cache", "restore"]:
            result = run(args, **kwargs)
            assert result.returncode == 0
            return subprocess.CompletedProcess(args, 1, "sample out", "sample err")
        return run(args, **kwargs)

    def deny_unlink(path, *args, **kwargs):
        if Path(os.fsdecode(path)).name == blocked_file and any(
            sdist_temp.glob(f"ashiba-sdist-*/logs/{log_name}")
        ):
            attempts.append(path)
            raise PermissionError(errno.EACCES, "fixture locked working file", path)
        return unlink(path, *args, **kwargs)

    before = set(project.rglob("*")), recipe_snapshot(project)
    output = tmp_path / "sdist"
    with monkeypatch.context() as context:
        if command == "restore":
            context.setattr(subprocess, "run", fail_restore)
        context.setattr(os, "unlink", deny_unlink)
        with pytest.raises(AshibaError) as caught:
            build.Backend().build_sdist(output)
    assert attempts
    error = caught.value
    operation = "export recipe" if exporting else "restore sdist recipe"
    assert operation in str(error)
    assert error.next_action
    contents = retained_sdist_log(error, sdist_temp, log_name, cleanup_failed=True)
    if exporting:
        assert "fixture stdout" in contents and "fixture stderr" in contents
    else:
        assert contents == "sample out\nsample err"
    assert not list(output.glob("*.tar.gz"))
    assert before == (set(project.rglob("*")), recipe_snapshot(project))


@pytest.mark.req("SP-ASHIBA-040")
@pytest.mark.req("SP-ASHIBA-012")
@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-034")
def test_sdist_removes_log_when_writing_it_fails(
    project, sdist_export_requires_notice, tmp_path, sdist_temp, monkeypatch
):
    """An incomplete log is removed and the original command failure is reported."""
    write_text = Path.write_text
    attempted = []

    def fail_write(path, *args, **kwargs):
        if path.name == "export-recipe.log":
            write_text(path, "incomplete log", encoding="utf-8")
            attempted.append(path)
            raise OSError(errno.ENOSPC, "fixture log write failure")
        return write_text(path, *args, **kwargs)

    before = set(project.rglob("*")), recipe_snapshot(project)
    output = tmp_path / "sdist"
    monkeypatch.setattr(Path, "write_text", fail_write)
    with pytest.raises(AshibaError) as caught:
        build.Backend().build_sdist(output)
    assert len(attempted) == 1
    error = caught.value
    assert "export recipe" in str(error) and "cannot write log" in error.reason
    assert str(attempted[0]) in error.reason
    assert "make the log directory writable" in error.next_action
    assert not attempted[0].exists()
    assert not list(sdist_temp.iterdir())
    assert not list(output.glob("*.tar.gz"))
    assert before == (set(project.rglob("*")), recipe_snapshot(project))


@pytest.mark.req("SP-ASHIBA-040")
@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-034")
@pytest.mark.parametrize("command", ["save", "restore"])
@pytest.mark.parametrize("credentials", [False, True], ids=["anonymous", "auth"])
def test_sdist_retains_only_eligible_cache_failure_log(
    recipe_bundle, project, tmp_path, monkeypatch, sdist_temp, command, credentials
):
    """Cache failures preserve only recorded logs, with no unpublished sdist."""
    monkeypatch.setenv("ASHIBA_MODE", "offline")
    run = subprocess.run
    failures = []

    def fail_cache_command(args, **kwargs):
        if args[1:3] == ["cache", command] and "--help" not in args:
            home = Path(kwargs["env"]["CONAN_HOME"])
            if credentials:
                (home / "credentials.json").write_text("{}")
            failures.append(command)
            return subprocess.CompletedProcess(args, 1, "sample out", "sample err")
        return run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fail_cache_command)
    before = set(project.rglob("*")), recipe_snapshot(project)
    output = tmp_path / "sdist"
    with pytest.raises(AshibaError) as caught:
        build.Backend().build_sdist(output)
    assert failures == [command]
    error = caught.value
    assert f"{command} sdist recipe" in error.reason
    assert "sample" not in str(error)
    if credentials:
        assert ".log" not in str(error)
        assert not list(sdist_temp.iterdir())
    else:
        contents = retained_sdist_log(error, sdist_temp, f"cache-{command}.log")
        assert contents == "sample out\nsample err"
    assert not list(output.glob("*.tar.gz"))
    assert before == (set(project.rglob("*")), recipe_snapshot(project))


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-034")
@pytest.mark.req("SP-ASHIBA-040")
@pytest.mark.parametrize("invalid_lock", [False, True], ids=["success", "pre-conan"])
def test_sdist_cleans_workspace_without_a_failure_log(
    recipe_bundle, project, tmp_path, monkeypatch, sdist_temp, invalid_lock
):
    """A successful hook or an invalid lock leaves no temporary directory."""
    monkeypatch.setenv("ASHIBA_MODE", "offline")
    if invalid_lock:
        (project / "conan.lock").write_text("{}")
    before = set(project.rglob("*")), recipe_snapshot(project)
    calls = observe_processes(monkeypatch)
    output = tmp_path / "sdist"
    if invalid_lock:
        with pytest.raises(AshibaError, match="locked revision"):
            build.Backend().build_sdist(output)
        assert not calls
        assert not list(output.glob("*.tar.gz"))
    else:
        name = build.Backend().build_sdist(output)
        assert (output / name).is_file()
    assert not list(sdist_temp.iterdir())
    assert before == (set(project.rglob("*")), recipe_snapshot(project))


@pytest.mark.req("SP-ASHIBA-040")
@pytest.mark.req("SP-ASHIBA-051")
@pytest.mark.parametrize("occupied", [False, True], ids=["empty", "occupied"])
def test_recipe_restore_reuses_the_selected_homes_effective_storage(
    recipe_bundle, tmp_path, monkeypatch, occupied
):
    """Restore checks for conflicts in the configured storage without querying again."""
    archive, settings, locked, payload = recipe_bundle
    home = tmp_path / "reader"
    home.mkdir()
    storage = tmp_path / "custom storage"
    (home / "global.conf").write_text(f"core.cache:storage_path={storage}\n")
    if occupied:
        with tarfile.open(archive) as package:
            listing = json.load(package.extractfile("pkglist.json"))
        recipe, revision = locked.split("#")
        folder = listing[recipe]["revisions"][revision]["recipe_folder"]
        (storage / folder).mkdir(parents=True)

    restores = []
    calls = observe_processes(monkeypatch, restore_homes=restores)
    settings = replace(settings, conan_home=home)
    if occupied:
        with pytest.raises(AshibaError) as caught:
            build.prepare(settings)
        assert locked in caught.value.reason and home not in restores
        assert "ASHIBA_PACKAGE_STORAGE" in caught.value.next_action
    else:
        result = build.prepare(settings)
        assert result.recipe_references == (locked,)
        assert result.package_storage == storage.resolve()
        assert restores.count(home) == 1
        assert (
            result.recipe_folders["accelerator"] / "accelerator.cpp"
        ).read_bytes() == payload
    assert len([c for c in calls if c[1:3] == ["config", "show"]]) == 1


def invalid_bundle(bundle, defect, *, folder=None):
    """Vary a single input to verification while keeping the other members intact."""
    result = io.BytesIO()
    with (
        tarfile.open(bundle) as original,
        tarfile.open(fileobj=result, mode="w:gz") as altered,
    ):
        for member in original:
            content = original.extractfile(member) if member.isfile() else None
            if member.name == "pkglist.json":
                data = json.load(content)
                revisions = data["accelerator/2.0"]["revisions"]
                entry = next(iter(revisions.values()))
                if defect == "reference":
                    data["accelerator/3.0"] = data.pop("accelerator/2.0")
                elif defect == "binary":
                    entry["packages"] = {"id": {"revisions": {"rev": {}}}}
                elif defect == "folder":
                    entry["recipe_folder"] = folder
                elif defect == "index-setuid":
                    member.mode |= 0o4000
                content = io.BytesIO(json.dumps(data).encode())
                member.size = len(content.getvalue())
            elif defect == "folder":
                member.name = folder + "/" + member.name.split("/", 1)[1]
            elif member.name.endswith("/es/accelerator.cpp"):
                if defect == "integrity":
                    content = io.BytesIO(b"x" * member.size)
                elif defect == "missing-sources":
                    continue
                elif defect == "file-setgid":
                    member.mode |= 0o2000
            elif member.name.endswith("/es") and defect == "missing-sources":
                continue
            elif member.name.endswith("/e") and defect == "directory-setuid":
                member.mode |= 0o4000
            altered.addfile(member, content)
            if member.name.endswith("/e"):
                if defect == "duplicate":
                    altered.addfile(member)
                elif defect == "outside":
                    altered.addfile(tarfile.TarInfo("unrelated/file"))
                elif defect == "link":
                    link = tarfile.TarInfo(member.name + "/alias")
                    link.type = tarfile.SYMTYPE
                    link.linkname = "../../other"
                    altered.addfile(link)
                elif defect == "special":
                    pipe = tarfile.TarInfo(member.name + "/pipe")
                    pipe.type = tarfile.FIFOTYPE
                    altered.addfile(pipe)
            elif member.name.endswith("/e/conanfile.py") and defect in (
                "symlink-sticky",
                "hardlink-setgid",
            ):
                link = tarfile.TarInfo(member.name + ".alias")
                if defect == "symlink-sticky":
                    link.type = tarfile.SYMTYPE
                    link.linkname = "conanfile.py"
                    link.mode |= 0o1000
                else:
                    link.type = tarfile.LNKTYPE
                    link.linkname = member.name
                    link.mode |= 0o2000
                altered.addfile(link)
    return result.getvalue()


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-063")
@pytest.mark.parametrize("folder", ["sub/folder", r"sub\folder", "..", "pkglist.json"])
def test_unsafe_recipe_folder_stops_before_any_restore(
    recipe_bundle, monkeypatch, folder
):
    """Even matching member names cannot authorize an unsafe cache folder."""
    archive, settings, locked, _ = recipe_bundle
    archive.write_bytes(invalid_bundle(archive, "folder", folder=folder))
    calls = observe_processes(monkeypatch)
    with pytest.raises(AshibaError) as caught:
        build.prepare(settings)
    assert locked in caught.value.reason
    assert "sdist" in caught.value.next_action
    assert not any(c[1:3] == ["cache", "restore"] for c in calls)


@pytest.mark.req("SP-ASHIBA-008")
@pytest.mark.req("SP-ASHIBA-012")
@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-063")
@pytest.mark.parametrize(
    "defect",
    [
        "reference",
        "binary",
        "outside",
        "duplicate",
        "link",
        "index-setuid",
        "file-setgid",
        "directory-setuid",
        "symlink-sticky",
        "hardlink-setgid",
        "special",
        "missing-sources",
        "integrity",
    ],
)
@pytest.mark.parametrize("operation", ["create", "read"])
def test_invalid_cache_archive_stops_before_publication_or_cache_update(
    recipe_bundle, tmp_path, monkeypatch, wheel_platforms, defect, operation
):
    """A rejected recipe cannot change an existing sdist or the selected cache."""
    archive, settings, locked, _ = recipe_bundle
    original = archive.read_bytes()
    invalid = invalid_bundle(archive, defect)
    output = tmp_path / "sdist"
    output.mkdir()
    existing = output / "tiny_consumer-1.0.tar.gz"
    existing.write_bytes(b"previous release")
    selected = Path(os.environ["CONAN_HOME"])
    if operation == "create":
        monkeypatch.setenv("ASHIBA_MODE", "offline")
    else:
        selected = tmp_path / "reader-home"
        settings = replace(
            settings, conan_home=selected, package_storage=tmp_path / "p"
        )
    with monkeypatch.context() as context:
        if operation == "create":
            # Change the bytes in the outer tar, after Conan finished saving.
            add = tarfile.TarFile.addfile

            def substitute(package, info, fileobj=None):
                if info.name.endswith("/ashiba-recipes/accelerator/recipe.tgz"):
                    info.size = len(invalid)
                    fileobj = io.BytesIO(invalid)
                add(package, info, fileobj)

            context.setattr(tarfile.TarFile, "addfile", substitute)
        else:
            archive.write_bytes(invalid)
        restores = []
        calls = observe_processes(context, restore_homes=restores)
        with pytest.raises(AshibaError) as caught:
            if operation == "create":
                build.build_sdist(output)
            else:
                build.prepare(settings)
        error = caught.value
        assert locked in error.reason and wheel_platforms[0] in error.reason
        if defect == "reference":
            assert locked.replace("/2.0", "/3.0") in error.reason
        assert error.next_action and "sdist" in error.next_action
        assert selected not in restores
        assert len(restores) == int(defect in ("missing-sources", "integrity"))
        assert not any(c[1] in ("source", "export", "install") for c in calls)
        assert list(output.iterdir()) == [existing]
        assert existing.read_bytes() == b"previous release"
    if operation == "create":
        assert build.build_sdist(output) == existing.name
        with tarfile.open(existing) as package:
            files = saved_files(package, "accelerator")
            assert files["d/metadata/info.txt"] == b"recipe metadata"
    else:
        archive.write_bytes(original)
        assert build.prepare(settings).recipe_references == (locked,)


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.parametrize("defect", ["mixed", "directory", "symlink", "broken-link"])
def test_recipe_bundle_requires_a_single_regular_file(
    recipe_bundle, tmp_path, monkeypatch, wheel_platforms, defect
):
    """Invalid or ambiguous bundles must stop even if the recipe is cached."""
    archive, settings, locked, _ = recipe_bundle
    if defect == "mixed":
        (archive.parent / "conanfile.py").write_text("# ambiguous\n")
    else:
        moved = archive.rename(tmp_path / "original.tgz")
        if defect == "directory":
            archive.mkdir()
        else:
            archive.symlink_to(moved if defect == "symlink" else tmp_path / "absent")
    calls = observe_processes(monkeypatch)
    with pytest.raises(AshibaError) as caught:
        build.prepare(settings)
    assert locked in caught.value.reason and wheel_platforms[0] in caught.value.reason
    assert "recipe.tgz" in str(caught.value)
    assert not any(
        c[1] in ("export", "source") or c[1:3] == ["cache", "restore"] for c in calls
    )


@pytest.mark.req("SP-ASHIBA-009")
@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-054")
@pytest.mark.parametrize(
    ("mode", "state"),
    [
        (mode, state)
        for mode in ("development", "release", "offline")
        for state in ("empty", "complete", "unfetched", "extra")
        if mode != "offline" or state in ("empty", "complete")
    ],
)
def test_prepare_uses_only_compatible_cache_entries(
    recipe_bundle, partial_recipe_template, tmp_path, monkeypatch, mode, state
):
    """Online preparation can supply a missing recipe or just its export sources."""
    archive, settings, locked, payload = recipe_bundle
    if mode == "release":
        baseline = tmp_path / "baseline"
        baseline.touch()
        with settings.config_file.open("a") as config:
            config.write(
                "[tool.ashiba.purposes.wheel]\n"
                f"baseline = {json.dumps(str(baseline))}\n"
                "[tool.ashiba.purposes.wheel.binaries]\n"
                'repository = "example/deps"\ncatalog-tag = "v1"\n'
                f'tool-commit = "abc"\ncatalog-sha256 = "{"b" * 64}"\n'
            )
        settings = build.load_settings(
            settings.config_file, overrides={"stage": "recipes"}
        )
    home = Path(os.environ["CONAN_HOME"])
    if state == "empty":
        home = tmp_path / "empty-home"
    elif state == "unfetched":
        home = shutil.copytree(partial_recipe_template[0], tmp_path / "partial")
    conan = checked_conan(
        "2.34.0", settings.output, environ={**os.environ, "CONAN_HOME": str(home)}
    )
    if state == "extra":
        additional = conan.recipe_source_folder(locked) / "additional.cpp"
        additional.write_bytes(b"local data")
    settings = replace(settings, mode=mode, conan_home=home)
    restores = []
    calls = observe_processes(monkeypatch, restore_homes=restores)
    if mode == "offline":
        if state == "empty":
            with pytest.raises(AshibaError, match=locked):
                build.prepare(settings)
        else:
            assert build.prepare(settings).recipe_references == (locked,)
        assert not restores
    elif state == "extra":
        with pytest.raises(AshibaError) as caught:
            build.prepare(settings)
        assert locked in caught.value.reason
        assert "ASHIBA_CONAN_HOME" in caught.value.next_action
        assert "ASHIBA_PACKAGE_STORAGE" in caught.value.next_action
        assert additional.read_bytes() == b"local data"
        assert home not in restores
        result = build.prepare(
            replace(
                settings,
                conan_home=tmp_path / "clean",
                package_storage=tmp_path / "packages",
            )
        )
        assert result.recipe_references == (locked,)
    else:
        result = build.prepare(settings)
        assert result.recipe_references == (locked,)
        source = conan.recipe_source_folder(locked)
        assert (
            source is not None and (source / "accelerator.cpp").read_bytes() == payload
        )
        assert restores and restores[0] != home and not restores[0].exists()
        assert restores[1:] == ([] if state == "complete" else [home])
        restore_paths = [Path(c[3]) for c in calls if c[1:3] == ["cache", "restore"]]
        assert len(set(restore_paths)) == 1 and archive not in restore_paths
    assert not any(
        c[1] in ("export", "source", "install") or Path(c[0]).stem == "gh"
        for c in calls
    )


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-034")
def test_legacy_sdist_rebuild_exports_a_private_copy(
    project, source_transfer_template, tmp_path, monkeypatch
):
    """Rebuilding a source bundle still exports a disposable copy of its recipe."""
    target = "linux-x86_64"
    archive = configure_example_sdist(
        project, source_transfer_template, tmp_path, monkeypatch, target, "development"
    )
    archive.unlink()
    (project / "PKG-INFO").touch()
    shutil.copytree(
        source_transfer_template[0].parent / "recipes", project / "ashiba-recipes"
    )
    original = recipe_snapshot(project / "ashiba-recipes")
    commands = observe_processes(monkeypatch)
    name = build.build_sdist(tmp_path / "dist")
    assert sum(c[1] == "export" for c in commands) == 1
    assert recipe_snapshot(project / "ashiba-recipes") == original
    with tarfile.open(tmp_path / "dist" / name) as archive:
        assert (
            saved_files(archive, "example")["es/sample.cpp"]
            == source_transfer_template[2][1]["sample.cpp"]
        )


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-063")
def test_cache_save_has_private_temporary_storage(
    recipe_project, tmp_path, monkeypatch
):
    """Conan's pkglist.json belongs to one save even with a shared parent temp."""
    monkeypatch.setenv("CONAN_HOME", str(tmp_path / "seed-home"))
    shared = tmp_path / "shared"
    shared.mkdir()
    monkeypatch.setenv("TMPDIR", str(shared))
    monkeypatch.setattr(tempfile, "tempdir", str(shared))
    run = subprocess.run
    saves = []

    def record(command, **kwargs):
        if command[1:3] == ["cache", "save"] and "--no-source" in command:
            assert command[3] == recipe_project[1]
            private = Path(kwargs["env"]["TMPDIR"])
            assert private.is_dir() and private != shared
            saves.append(private)
        return run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", record)
    build.build_sdist(tmp_path / "first")
    build.build_sdist(tmp_path / "second")
    assert len(set(saves)) == len(saves) == 2
    assert all(not path.exists() for path in saves)
