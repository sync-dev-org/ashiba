"""Consumer wrappers prepare native dependencies once before the wheel backend."""

import email
import hashlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import zipfile
from dataclasses import replace
from pathlib import Path

import pytest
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


def observe_processes(monkeypatch):
    """Retain command arguments, excluding environment mappings and secret values."""
    real_run = subprocess.run
    calls = []

    def run(command, **kwargs):
        calls.append(command)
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
    project, monkeypatch, name, value
):
    """A real backend failure restores both caller flags, including absent values."""
    for variable in ("SKBUILD_WHEEL_CMAKE", "SKBUILD_SDIST_CMAKE"):
        if value is None:
            monkeypatch.delenv(variable, raising=False)
        else:
            monkeypatch.setenv(variable, value)
    previous = dict(os.environ)
    with pytest.raises(KeyError, match="fixture_missing_build_requirement"):
        getattr(build, "get_requires_for_build_" + name)(
            {"build.requires": ["{fixture_missing_build_requirement}"]}
        )
    assert_environment_restored(previous)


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
    """ashiba's wheel brings only the scikit-build-core minor ashiba is tested with."""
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
    assert requirements.get("scikit-build-core") == ["<1.2", ">=1.1"]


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
    contents = {
        p.relative_to(folder).as_posix(): p.read_bytes()
        for p in folder.rglob("*")
        if p.is_file()
    }
    with tarfile.open(root / "recipes.tgz", "w:gz") as destination:
        destination.add(license_file, arcname="LICENSE")
        destination.add(source, arcname="recipes/sdk")
    return root, reference, contents


@pytest.fixture
def recipe_project(recipe_project_template, project, tmp_path):
    """An archive contains the exact Conan export plus a file Conan does not export.

    The test gets its own copy of the recipe source, the archive and the Conan home
    with the export; the Conan cache database stores folders relative to the cache.
    """
    template, reference, contents = recipe_project_template
    shutil.copytree(template, tmp_path, symlinks=True, dirs_exist_ok=True)
    conan = seed_conan(tmp_path)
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
    return conan, reference, contents, archive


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
        root = name.removesuffix(".tar.gz")
        member = sdist.extractfile(f"{root}/ashiba-recipes/sdk/conanfile.py")
        assert member.read() == contents["conanfile.py"]


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-034")
@pytest.mark.parametrize("cached", [False, True], ids=["from-archive", "from-cache"])
@pytest.mark.parametrize("binding", ["default", "object", "callable"])
def test_sdist_bundles_locked_cache_exports_without_changing_source(
    project, recipe_project, tmp_path, monkeypatch, cached, binding
):
    """A real sdist carries complete locked recipes and exports them in a fresh home."""
    conan, reference, contents, original_archive = recipe_project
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
    prefix = root + "/ashiba-recipes/sdk/"
    included = {
        n.removeprefix(prefix): data[-1]
        for n, data in members.items()
        if n.startswith(prefix) and data[-1] is not None
    }
    target_conan = checked_conan(
        "2.34.0",
        tmp_path / "check-output",
        environ={**os.environ, "CONAN_HOME": str(target_home)},
    )
    folder = target_conan.recipe_folder(reference)
    assert included == {
        p.relative_to(folder).as_posix(): p.read_bytes()
        for p in folder.rglob("*")
        if p.is_file()
    }
    assert {n: data for n, data in included.items() if n != "conanmanifest.txt"} == {
        n: data for n, data in contents.items() if n != "conanmanifest.txt"
    }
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
    assert not any(c[1] == "source" or Path(c[0]).stem == "gh" for c in calls)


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
        member = f"{root}/ashiba-recipes/sdk/{notice}"
        assert member in archive.getnames()
        assert archive.extractfile(member).read() == license_bytes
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
    conan, _, _, original_archive = recipe_project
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
    assert any(command[1] == "export" for command in calls)
    assert not any(
        command[1] in ("source", "install") or Path(command[0]).stem == "gh"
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
def test_sdist_bundles_export_sources_and_reexports_the_locked_revision(
    project, recipe_project, tmp_path, monkeypatch, cached
):
    """Exports and export sources retain their paths and revision in a fresh cache."""
    from dataclasses import replace

    conan, _, _, original_archive = recipe_project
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
    for relative in (
        "conanfile.py",
        "conandata.yml",
        "patches/fix.patch",
        "sources/redist.json",
        "sources/prepare.sh",
    ):
        assert members[prefix + relative][-1] == (source / relative).read_bytes()
    assert prefix + "not-exported.txt" not in members
    timestamp = members[root + "/PKG-INFO"][2]
    for member, metadata in members.items():
        if member.startswith(prefix):
            executable = os.name != "nt" and member.endswith("/sources/prepare.sh")
            expected_mode = (
                0o755 if executable or metadata[0] == tarfile.DIRTYPE else 0o644
            )
            assert metadata[1:7] == (expected_mode, timestamp, 0, 0, "", "")
    with tarfile.open(path) as archive:
        assert archive.getnames().count(prefix + "patches/fix.patch") == 1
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
    assert any(c[1] == "export" for c in calls)
    assert not any(
        c[1] in ("install", "source") or Path(c[0]).stem == "gh" for c in calls
    )


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-012")
def test_sdist_rejects_different_export_and_export_source_contents(
    project, recipe_project, tmp_path, monkeypatch
):
    """A recipe with conflicting files cannot leave a successful sdist behind."""
    conan, _, _, original_archive = recipe_project
    source = tmp_path / "recipes" / "sdk"
    with (source / "conanfile.py").open("a") as stream:
        stream.write(
            "    def export_sources(self):\n"
            "        from conan.tools.files import save\n"
            "        import os\n"
            "        save(self, os.path.join(self.export_sources_folder,\n"
            '             "patches", "fix.patch"), "different patch\\n")\n'
        )
    reference = conan.export_recipe(source, "sdk/1.2.3#" + "0" * 32)
    (project / "conan.lock").write_text(json.dumps({"requires": [reference]}))
    original_archive.write_bytes(b"cache reuse must not read this archive")
    monkeypatch.setenv("CONAN_HOME", conan.environment["CONAN_HOME"])
    calls = observe_processes(monkeypatch)
    output = tmp_path / "sdist"
    with pytest.raises(AshibaError) as caught:
        build.build_sdist(str(output))
    error = caught.value
    assert "sdk" in error.reason
    assert "patches/fix.patch" in error.reason
    assert error.operation and error.next_action
    assert not list(output.glob("*.tar.gz"))
    assert not any(c[1] in ("install", "source") for c in calls)


@pytest.mark.req("SP-ASHIBA-018")
def test_sdist_preserves_matching_recipe_symlinks_and_the_locked_revision(
    project, recipe_project, tmp_path, monkeypatch
):
    """Matching dangling and directory symlinks occur once and retain their targets."""
    from dataclasses import replace

    conan, _, _, original_archive = recipe_project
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
        for relative, target in links.items():
            member_name = f"{root}/ashiba-recipes/sdk/{relative}"
            assert archive.getnames().count(member_name) == 1
            member = archive.getmember(member_name)
            assert member.issym()
            assert member.linkname == target
        # Conan hashes the literal link text. The tar filter keeps './' in the
        # links of this locally generated fixture; the data filter normalizes it.
        archive.extractall(tmp_path / "unpacked", filter="tar")
    unpacked = tmp_path / "unpacked" / root
    for relative, target in links.items():
        assert os.readlink(unpacked / "ashiba-recipes" / "sdk" / relative) == target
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


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-012")
@pytest.mark.parametrize("conflict", ["different-link", "link-file", "link-directory"])
def test_sdist_rejects_conflicting_recipe_symlinks_before_creating_archive(
    project, recipe_project, tmp_path, monkeypatch, conflict
):
    """Different link strings and link/type mismatches identify the recipe and path."""
    conan, _, _, original_archive = recipe_project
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
    output = tmp_path / "sdist"
    with pytest.raises(AshibaError) as caught:
        build.build_sdist(str(output))
    assert caught.value.operation == "bundle sdist recipes"
    assert "sdk" in caught.value.reason and "shared" in caught.value.reason
    assert caught.value.next_action
    assert not list(output.glob("*.tar.gz"))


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
    conan, first, _, _ = recipe_project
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
