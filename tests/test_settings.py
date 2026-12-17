"""Read consumer inputs through the settings module's public interface."""

import errno
import json
import os
import platform
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from ashiba.errors import SettingsError
from ashiba.settings import (
    RecipeArchive,
    load_sdist_recipe_settings,
    load_sdist_settings,
    load_settings,
)


def write_project(root, *, python=True, extra="", requires='"conan==2.15.1"'):
    root.mkdir(parents=True, exist_ok=True)
    for name in ("conanfile.py", "conan.lock", "profiles/host", "profiles/build"):
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("# consumer input\n")
    common = """consumer = "conanfile.py"
lockfile = "conan.lock"
host-profile = "profiles/host"
build-profile = "profiles/build"
output = "out"
"""
    if python:
        config = root / "pyproject.toml"
        config.write_text(
            f"[build-system]\nrequires = [{requires}]\n[tool.ashiba]\n" + common + extra
        )
    else:
        config = root / "ashiba.toml"
        config.write_text('conan-version = "2.15.1"\n' + common + extra)
    return config


@pytest.mark.req("SP-ASHIBA-062")
@pytest.mark.parametrize("source", ["conan-home", "ASHIBA_CONAN_HOME"])
def test_conan_home_setting_keeps_a_symlink_in_a_relative_path(tmp_path, source):
    """Relative file and environment settings keep the alias under the project."""
    cache_root = tmp_path / "cache root"
    home = cache_root / "home"
    home.mkdir(parents=True)
    alias = tmp_path / "cache alias"
    alias.symlink_to(cache_root, target_is_directory=True)
    relative = "cache alias/home"
    extra = f"conan-home = {json.dumps(relative)}\n" if source == "conan-home" else ""
    config = write_project(tmp_path, extra=extra)
    environ = {source: relative} if source == "ASHIBA_CONAN_HOME" else {}

    settings = load_settings(config, environ=environ)

    assert settings.conan_home == alias / "home"
    assert settings.conan_home.samefile(home)


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.req("SP-ASHIBA-017")
@pytest.mark.parametrize("external", [False, True], ids=["table", "file"])
def test_wrapper_replaces_the_selected_lock_and_recipe_declaration(
    tmp_path, monkeypatch, external
):
    """Wrapper inputs win over purpose and platform, with their own path bases."""
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    config = write_project(
        tmp_path,
        extra="[tool.ashiba.purposes.cpp.platforms.linux-x86_64]\n"
        'lockfile = "missing-default.lock"\nrecipes = "missing-default.json"\n',
    )
    lock = tmp_path / "wrapper.lock"
    lock.touch()
    declaration_root = tmp_path / "inputs" if external else tmp_path
    declaration_root.mkdir(exist_ok=True)
    archive = declaration_root / "sdk.tgz"
    archive.touch()
    declaration = {"location": "sdk.tgz", "sha256": "a" * 64, "names": ["sdk"]}
    recipes = declaration
    if external:
        manifest = declaration_root / "recipes.json"
        manifest.write_text(json.dumps(declaration))
        recipes = manifest.relative_to(tmp_path)

    with pytest.raises(SettingsError, match=r"lockfile.*missing-default\.lock"):
        load_settings(config, purpose="cpp", environ={})
    settings = load_settings(
        config,
        purpose="cpp",
        overrides={"lockfile": lock.relative_to(tmp_path), "recipes": recipes},
        environ={},
    )
    assert settings.lockfile == lock
    assert isinstance(settings.recipes, RecipeArchive)
    assert settings.recipes.location == archive
    assert settings.recipes.names == ("sdk",)


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.req("SP-ASHIBA-054")
def test_invalid_wrapper_inputs_do_not_fall_back_to_configuration(tmp_path):
    """Missing wrapper files and incomplete tables identify the selected value."""
    config = write_project(
        tmp_path,
        extra="[tool.ashiba.recipes]\n"
        'location = "https://example.invalid/default.tgz"\n'
        f'sha256 = "{"a" * 64}"\nnames = ["sdk"]\n',
    )
    with pytest.raises(SettingsError, match=r"lockfile.*missing-wrapper\.lock"):
        load_settings(
            config, overrides={"lockfile": "missing-wrapper.lock"}, environ={}
        )
    missing = load_settings(
        config, overrides={"recipes": "missing-wrapper.json"}, environ={}
    )
    with pytest.raises(SettingsError, match=r"recipes.*missing-wrapper\.json"):
        assert missing.recipes.names
    incomplete = load_settings(
        config,
        overrides={"recipes": {"location": "wrapper.tgz", "names": ["sdk"]}},
        environ={},
    )
    with pytest.raises(SettingsError, match="sha256"):
        assert incomplete.recipes.names


@pytest.mark.req("SP-ASHIBA-014")
def test_environment_cannot_override_lock_or_recipe_declaration(tmp_path):
    """ASHIBA_LOCKFILE and ASHIBA_RECIPES leave the configured values in effect."""
    config = write_project(
        tmp_path,
        extra="[tool.ashiba.recipes]\n"
        'location = "https://example.invalid/default.tgz"\n'
        f'sha256 = "{"a" * 64}"\nnames = ["sdk"]\n',
    )
    settings = load_settings(
        config,
        environ={"ASHIBA_LOCKFILE": "missing.lock", "ASHIBA_RECIPES": "missing.json"},
    )
    assert settings.lockfile == tmp_path / "conan.lock"
    assert settings.recipes.location == "https://example.invalid/default.tgz"


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.req("SP-ASHIBA-057")
@pytest.mark.parametrize("python", [True, False], ids=["pyproject", "standalone"])
@pytest.mark.parametrize("as_path", [False, True], ids=["string", "path"])
def test_only_wrapper_overrides_select_the_conan_executable(tmp_path, python, as_path):
    """Only Python overrides accept this key, as a string or Path."""
    config = write_project(tmp_path, python=python)
    selected = tmp_path / "selected conan"
    overrides = {"conan-executable": selected if as_path else str(selected)}
    environment = {"ASHIBA_CONAN_EXECUTABLE": str(tmp_path / "environment conan")}

    settings = load_settings(config, overrides=overrides, environ=environment)
    assert settings.conan_executable == selected
    assert load_settings(config, environ=environment).conan_executable is None

    with config.open("a", encoding="utf-8") as file:
        file.write(f"conan-executable = {json.dumps(str(tmp_path / 'file conan'))}\n")
    with pytest.raises(SettingsError, match="unknown setting conan-executable"):
        load_settings(config, overrides=overrides, environ=environment)


@pytest.mark.req("SP-ASHIBA-057")
def test_relative_conan_executable_override_explains_how_to_fix_it(tmp_path):
    """A relative executable is rejected before it can be used for preparation."""
    config = write_project(tmp_path)
    selected = Path("tools") / "conan"
    with pytest.raises(SettingsError) as caught:
        load_settings(config, overrides={"conan-executable": selected}, environ={})
    assert str(selected) in caught.value.reason
    assert "conan-executable" in caught.value.next_action
    assert "absolute" in caught.value.next_action


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.req("SP-ASHIBA-060")
def test_wrappers_can_set_ordered_profile_overlays(tmp_path, monkeypatch):
    """Profile names and paths keep their input order and resolve from the config."""
    project = tmp_path / "consumer"
    config = write_project(project)
    (project / "shared").touch()
    monkeypatch.chdir(tmp_path)

    settings = load_settings(
        config,
        overrides={
            "host-profile-overlays": ["common", Path("shared"), "./profiles/host"],
            "build-profile-overlays": (project / "profiles/build", "tooling"),
        },
        environ={},
    )

    assert settings.host_profile_overlays == (
        "common",
        str(project / "shared"),
        str(project / "profiles/host"),
    )
    assert settings.build_profile_overlays == (
        str(project / "profiles/build"),
        "tooling",
    )


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.req("SP-ASHIBA-060")
@pytest.mark.parametrize("key", ["host-profile-overlays", "build-profile-overlays"])
@pytest.mark.parametrize(
    ("value", "correction"),
    [
        ("common", "sequence"),
        ({"common": "profile"}, "sequence"),
        ([""], "nonempty"),
        ([1], "nonempty"),
        (["./missing-profile"], "provide the file"),
    ],
)
def test_invalid_profile_overrides_explain_the_correction_before_conan(
    tmp_path, monkeypatch, key, value, correction
):
    """Invalid inputs stop before Conan and report the key and a correction."""
    config = write_project(tmp_path)

    def run(*args, **kwargs):
        pytest.fail("invalid settings must stop before starting a process")

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(SettingsError) as caught:
        load_settings(config, overrides={key: value}, environ={})
    assert key in caught.value.reason
    assert correction in caught.value.next_action


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.req("SP-ASHIBA-060")
@pytest.mark.parametrize("key", ["host-profile-overlays", "build-profile-overlays"])
@pytest.mark.parametrize("python", [True, False], ids=["pyproject", "standalone"])
def test_configuration_files_do_not_accept_profile_overlays(tmp_path, python, key):
    """The Python-only keys are rejected as unknown settings in both file formats."""
    config = write_project(tmp_path, python=python, extra=f'{key} = ["common"]\n')
    with pytest.raises(SettingsError, match=f"unknown setting {key}"):
        load_settings(config, environ={})


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.req("SP-ASHIBA-060")
def test_environment_does_not_supply_profile_overlays(tmp_path):
    """Environment variables do not populate either profile overlay sequence."""
    config = write_project(tmp_path)
    settings = load_settings(
        config,
        environ={
            "ASHIBA_HOST_PROFILE_OVERLAYS": "./missing-host",
            "ASHIBA_BUILD_PROFILE_OVERLAYS": "./missing-build",
        },
    )
    assert settings.host_profile_overlays == settings.build_profile_overlays == ()


@pytest.mark.req("SP-ASHIBA-017")
@pytest.mark.req("SP-ASHIBA-054")
def test_wrapper_can_replace_or_clear_the_unread_recipe_declaration(tmp_path):
    """Copying settings can change the stage and replace the original declaration."""
    config = write_project(tmp_path, extra='recipes = "missing.json"\n')
    settings = load_settings(config, overrides={"stage": "install"}, environ={})
    with pytest.raises(SettingsError, match=r"recipes.*missing\.json"):
        changed_stage = replace(settings, stage="recipes")
        assert changed_stage.recipes.names

    recipe = RecipeArchive("https://example.invalid/wrapper.tgz", "b" * 64, ("sdk",))
    assert replace(settings, recipes=recipe).recipes == recipe
    assert replace(settings, recipes=None).recipes is None


@pytest.mark.req("SP-ASHIBA-017")
@pytest.mark.req("SP-ASHIBA-054")
@pytest.mark.parametrize("operation", ["repr", "equality"])
@pytest.mark.parametrize(
    "declaration", ["missing", "malformed", "invalid-digest", "directory", "valid"]
)
def test_settings_inspection_never_accesses_unused_recipe_inputs(
    tmp_path, monkeypatch, operation, declaration
):
    """Independent settings can be logged or compared before an offline install."""
    manifest = tmp_path / "declaration.json"
    location = tmp_path / "archive.tgz"
    values = {"location": location.name, "sha256": "a" * 64, "names": ["sdk"]}
    recipe_setting = f'recipes = "{manifest.name}"\n'
    if declaration == "malformed":
        manifest.write_text("{bad JSON")
    elif declaration == "invalid-digest":
        recipe_setting = (
            f'recipes = {{location = "{location.name}", '
            'sha256 = "bad", names = ["sdk"]}\n'
        )
    elif declaration in ("directory", "valid"):
        manifest.write_text(json.dumps(values))
        if declaration == "directory":
            location.mkdir()
        else:
            location.touch()
    config = write_project(
        tmp_path, extra='mode = "offline"\nstage = "install"\n' + recipe_setting
    )
    tracked = {str(manifest), str(location)}
    accesses = []
    real_resolve, real_stat, real_open = Path.resolve, os.stat, Path.open

    def resolve(path, *args, **kwargs):
        if str(path) in tracked:
            accesses.append(("resolve", path))
        return real_resolve(path, *args, **kwargs)

    def stat(path, *args, **kwargs):
        if str(path) in tracked:
            accesses.append(("stat", path))
        return real_stat(path, *args, **kwargs)

    def open_path(path, *args, **kwargs):
        if str(path) in tracked:
            accesses.append(("open", path))
        return real_open(path, *args, **kwargs)

    with monkeypatch.context() as guard:
        guard.setattr(Path, "resolve", resolve)
        guard.setattr(os, "stat", stat)
        guard.setattr(Path, "open", open_path)
        settings = load_settings(config, environ={})
        separate = load_settings(config, environ={})
        if operation == "repr":
            assert "Settings(" in repr(settings)
            assert "Settings(" in repr(separate)
        else:
            assert settings == separate
            if declaration == "valid":
                explicit = load_settings(
                    config, overrides={"recipes": manifest.name}, environ={}
                )
                assert settings != explicit
        assert accesses == []

    if declaration == "valid":
        assert settings.recipes.names == ("sdk",)
        assert settings == separate
    elif declaration == "missing":
        recipe_stage = replace(settings, stage="recipes")
        with pytest.raises(SettingsError) as caught:
            assert recipe_stage.recipes.names
        assert "recipes" in caught.value.reason
        assert manifest.name in caught.value.reason
        assert caught.value.next_action


@pytest.mark.req("SP-ASHIBA-017")
@pytest.mark.req("SP-ASHIBA-054")
def test_wrapper_replaces_archive_location_without_inspecting_the_previous_file(
    tmp_path,
):
    """Copying a recipe with a new location uses only the other declared fields."""
    (tmp_path / "directory").mkdir()
    config = write_project(
        tmp_path,
        extra='[tool.ashiba.recipes]\nlocation = "directory"\n'
        f'sha256 = "{"A" * 64}"\nnames = ["sdk"]\ninclude-sdist = true\n',
    )
    previous = load_settings(config, environ={}).recipes
    replacement = tmp_path / "replacement.tgz"
    assert replace(previous, location=replacement) == RecipeArchive(
        replacement, "a" * 64, ("sdk",), True
    )


PATH_SETTINGS = [
    "consumer",
    "lockfile",
    "host-profile",
    "build-profile",
    "output",
    "recipes",
    "binaries",
    "recipes.location",
]


def declare_path(config, key, value):
    """Declare value for the path setting key; return the overrides it needs."""
    if key in ("host-profile", "build-profile"):
        value = "./" + value
    if key == "recipes.location":
        extra = (
            f"recipes = {{location = {json.dumps(value)}, "
            f'sha256 = "{"a" * 64}", names = ["sdk"]}}\n'
        )
        config.write_text(config.read_text() + extra)
    elif key in ("recipes", "binaries"):
        config.write_text(config.read_text() + f"{key} = {json.dumps(value)}\n")
    else:
        config.write_text(
            "\n".join(
                f"{key} = {json.dumps(value)}" if line.startswith(f"{key} =") else line
                for line in config.read_text().splitlines()
            )
            + "\n"
        )
    return {"output": value} if key == "output" else None


def bad_path_error(config, key, overrides):
    """Inspect a declared recipe path when that input is used."""
    if key in ("recipes", "recipes.location"):
        settings = load_settings(config, overrides=overrides, environ={})
        attribute = "location" if key == "recipes.location" else "names"
        with pytest.raises(SettingsError) as caught:
            getattr(settings.recipes, attribute)
    else:
        with pytest.raises(SettingsError) as caught:
            load_settings(config, overrides=overrides, environ={})
    return caught.value


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.req("SP-ASHIBA-037")
@pytest.mark.parametrize("python", [True, False], ids=["pyproject", "standalone"])
@pytest.mark.parametrize("purpose", [None, "wheel", "cpp", "test"])
def test_remote_names_use_the_base_or_selected_purpose(tmp_path, python, purpose):
    """Remote names keep their order and purpose declarations replace the base."""
    extra = 'remotes = ["conancenter", "team"]\n'
    if purpose:
        prefix = "tool.ashiba." if python else ""
        extra += f'[{prefix}purposes.{purpose}]\nremotes = ["selected", "fallback"]\n'
    write_project(tmp_path, python=python, extra=extra)
    settings = load_settings(tmp_path, purpose=purpose or "wheel", environ={})
    assert settings.remotes == (
        ("selected", "fallback") if purpose else ("conancenter", "team")
    )
    if purpose and purpose != "wheel":
        assert load_settings(tmp_path, environ={}).remotes == ("conancenter", "team")


@pytest.mark.req("SP-ASHIBA-037")
@pytest.mark.parametrize("python", [True, False], ids=["pyproject", "standalone"])
def test_recipe_remotes_default_to_conancenter(tmp_path, python):
    """Omitting remotes selects only ConanCenter in either configuration file."""
    write_project(tmp_path, python=python)
    assert load_settings(tmp_path, environ={}).remotes == ("conancenter",)


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.req("SP-ASHIBA-037")
@pytest.mark.parametrize("python", [True, False], ids=["pyproject", "standalone"])
@pytest.mark.parametrize(
    "value",
    [[], [""], ["  "], ["one", "one"], ["one", 1], [True], [[]], {}, True, 1, "one"],
)
def test_invalid_remote_names_stop_before_any_process(
    tmp_path, python, value, monkeypatch
):
    """Remotes require distinct nonempty strings before Conan can be launched."""
    write_project(tmp_path, python=python, extra=f"remotes = {json.dumps(value)}\n")

    def run(*args, **kwargs):
        pytest.fail("invalid remotes must not launch a process")

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(SettingsError) as caught:
        load_settings(tmp_path, environ={})
    assert "remotes" in caught.value.reason
    assert "unknown setting" not in caught.value.reason
    assert caught.value.operation == "read settings"
    assert caught.value.next_action


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.req("SP-ASHIBA-037")
@pytest.mark.parametrize("python", [True, False], ids=["pyproject", "standalone"])
@pytest.mark.parametrize("purpose", [False, True], ids=["base", "purpose"])
@pytest.mark.parametrize("name", ["team*", "team?", "team[1]", "team[1", "team]1"])
def test_remote_pattern_characters_are_preserved_for_online_validation(
    tmp_path, python, purpose, name, monkeypatch
):
    """Settings preserve names for matching against the selected Conan home."""
    prefix = "tool.ashiba." if python else ""
    table = f"[{prefix}purposes.test]\n" if purpose else ""
    write_project(
        tmp_path,
        python=python,
        extra=table + f"remotes = {json.dumps(['team', name])}\n",
    )

    def run(*args, **kwargs):
        pytest.fail("reading remote names must not launch a process")

    monkeypatch.setattr(subprocess, "run", run)
    assert load_settings(tmp_path, purpose="test", environ={}).remotes == ("team", name)


def write_binary_project(root, source, checksum):
    declaration = {
        "repository": "example/dependencies",
        "catalog-tag": "binary-v1",
        "tool-commit": "a" * 40,
    }
    if checksum is not None:
        declaration["catalog-sha256"] = checksum
    table = "\n".join(
        f"{key} = {json.dumps(value)}" for key, value in declaration.items()
    )
    if source.startswith("external-"):
        suffix = source.removeprefix("external-")
        file = root / f"binaries.{suffix}"
        file.write_text(json.dumps(declaration) if suffix == "json" else table)
        return write_project(root, extra=f'binaries = "{file.name}"\n')
    header = "tool.ashiba.binaries" if source == "pyproject" else "binaries"
    return write_project(
        root, python=source == "pyproject", extra=f"[{header}]\n{table}\n"
    )


@pytest.mark.req("SP-ASHIBA-036")
@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.parametrize(
    "source", ["pyproject", "standalone", "external-json", "external-toml"]
)
@pytest.mark.parametrize("checksum", ["ab" * 32, "AB" * 32])
def test_binary_catalog_checksum_is_read_and_normalized_in_each_declaration(
    tmp_path, source, checksum
):
    """Each declaration location supplies the catalog digest in lowercase."""
    write_binary_project(tmp_path, source, checksum)
    settings = load_settings(tmp_path, environ={})
    assert settings.binaries.catalog_sha256 == "ab" * 32


@pytest.mark.req("SP-ASHIBA-036")
@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.parametrize(
    "source", ["pyproject", "standalone", "external-json", "external-toml"]
)
@pytest.mark.parametrize(
    "checksum",
    [None, "", "a" * 63, "a" * 65, "g" * 64, " " + "a" * 64, 42, True, ["a"]],
    ids=[
        "missing",
        "empty",
        "short",
        "long",
        "nonhex",
        "whitespace",
        "number",
        "boolean",
        "list",
    ],
)
def test_invalid_binary_catalog_checksums_stop_before_any_process(
    tmp_path, source, checksum, monkeypatch
):
    """Missing or malformed catalog digests stop before Conan or gh starts."""
    write_binary_project(tmp_path, source, checksum)
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        pytest.fail("invalid settings must stop before starting a process")

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(SettingsError) as caught:
        load_settings(tmp_path, environ={})
    assert "catalog-sha256" in caught.value.reason
    assert "unknown setting" not in caught.value.reason
    assert caught.value.operation == "read settings"
    assert caught.value.next_action
    assert not calls


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.parametrize("python", [True, False], ids=["pyproject", "standalone"])
def test_reads_the_same_inputs_for_python_and_cpp_projects(tmp_path, python):
    """Both configuration locations supply Conan inputs without a Conan dependency."""
    config = write_project(
        tmp_path,
        python=python,
        extra='options = {"shared" = true}\nconf = {"tools.build:jobs" = 3}\n',
    )
    settings = load_settings(tmp_path, environ={})
    assert settings.config_file == config
    assert settings.conan_version == "2.15.1"
    assert settings.consumer == tmp_path / "conanfile.py"
    assert settings.lockfile == tmp_path / "conan.lock"
    assert settings.host_profile == str(tmp_path / "profiles/host")
    assert settings.build_profile == str(tmp_path / "profiles/build")
    assert dict(settings.options) == {"shared": "True"}
    assert dict(settings.conf) == {"tools.build:jobs": "3"}
    assert settings.output == tmp_path / "out"
    assert settings.mode == "development"
    assert settings.stage == "all"
    assert not settings.output.exists()


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.req("SP-ASHIBA-042")
@pytest.mark.parametrize("python", [True, False], ids=["pyproject", "standalone"])
@pytest.mark.parametrize("source", ["file", "env", "arg"])
def test_omitted_build_profile_uses_the_final_host_profile(tmp_path, python, source):
    """An omitted build profile follows the host selected by file, env, or argument."""
    config = write_project(tmp_path, python=python)
    config.write_text(
        config.read_text().replace('build-profile = "profiles/build"\n', "")
    )
    settings = load_settings(
        tmp_path,
        environ={"ASHIBA_HOST_PROFILE": "env-host"} if source != "file" else {},
        overrides={"host-profile": "arg-host"} if source == "arg" else None,
    )
    expected = str(tmp_path / "profiles/host") if source == "file" else f"{source}-host"
    assert settings.host_profile == expected
    assert settings.build_profile == expected


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.req("SP-ASHIBA-042")
@pytest.mark.parametrize("python", [True, False], ids=["pyproject", "standalone"])
def test_host_environment_override_keeps_an_explicit_build_profile(tmp_path, python):
    """Changing only the host leaves a build profile declared in the file intact."""
    write_project(tmp_path, python=python)
    settings = load_settings(tmp_path, environ={"ASHIBA_HOST_PROFILE": "env-host"})
    assert settings.host_profile == "env-host"
    assert settings.build_profile == str(tmp_path / "profiles/build")


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.parametrize("purpose", ["wheel", "cpp", "test"])
def test_purpose_overrides_only_the_selected_inputs(tmp_path, purpose):
    """Wheel builds, C++ builds, and C++ tests can select different Conan inputs."""
    extra = "".join(
        f"\n[tool.ashiba.purposes.{name}]\n"
        f'host-profile = "{name}"\noutput = "out/{name}"\n'
        f'options = {{"purpose" = "{name}"}}\n'
        for name in ("wheel", "cpp", "test")
    )
    write_project(tmp_path, extra=extra)
    settings = load_settings(tmp_path, purpose=purpose, environ={})
    assert settings.purpose == purpose
    assert settings.host_profile == purpose
    assert settings.output == tmp_path / "out" / purpose
    assert dict(settings.options) == {"purpose": purpose}
    assert settings.lockfile == tmp_path / "conan.lock"


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.parametrize(
    ("override", "expected_mode", "expected_stage", "expected_host", "expected_out"),
    [
        ({}, "offline", "fetch", "env-host", "env-out"),
        (
            {
                "mode": "release",
                "stage": "install",
                "host-profile": "arg-host",
                "build-profile": "arg-build",
                "output": "arg-out",
            },
            "release",
            "install",
            "arg-host",
            "arg-out",
        ),
        ({"mode": "release"}, "release", "fetch", "env-host", "env-out"),
    ],
)
def test_arguments_override_environment_then_file(
    tmp_path, override, expected_mode, expected_stage, expected_host, expected_out
):
    """Each build choice uses argument, environment, then file precedence."""
    write_project(tmp_path, extra='mode = "development"\nstage = "recipes"\n')
    settings = load_settings(
        tmp_path,
        overrides=override,
        environ={
            "ASHIBA_MODE": "offline",
            "ASHIBA_STAGE": "fetch",
            "ASHIBA_HOST_PROFILE": "env-host",
            "ASHIBA_BUILD_PROFILE": "env-build",
            "ASHIBA_OUTPUT": "env-out",
            "UNRELATED_SECRET": "not-a-setting",
        },
    )
    assert settings.mode == expected_mode
    assert settings.stage == expected_stage
    assert settings.host_profile == expected_host
    assert settings.build_profile == override.get("build-profile", "env-build")
    assert settings.output == tmp_path / expected_out


@pytest.mark.req("SP-ASHIBA-014")
def test_reads_build_choices_from_the_process_environment(tmp_path, monkeypatch):
    """The default environment input reads only the documented ASHIBA choices."""
    write_project(tmp_path)
    monkeypatch.setenv("ASHIBA_MODE", "offline")
    monkeypatch.setenv("ASHIBA_STAGE", "all")
    monkeypatch.setenv("ASHIBA_HOST_PROFILE", "host")
    monkeypatch.setenv("ASHIBA_BUILD_PROFILE", "build")
    monkeypatch.setenv("ASHIBA_OUTPUT", "out")
    assert load_settings(tmp_path).mode == "offline"


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.parametrize("suffix", [".json", ".toml"])
def test_external_recipe_and_binary_declarations_use_their_own_directory(
    tmp_path, suffix
):
    """A JSON or TOML declaration supplies archive inputs without copying values."""
    declarations = tmp_path / "inputs"
    declarations.mkdir()
    archive = declarations / "recipes.tar.gz"
    archive.write_bytes(b"archive contents are validated by preparation")
    recipe = {
        "location": "recipes.tar.gz",
        "sha256": "a" * 64,
        "names": ["sdk", "tools"],
    }
    binary = {
        "repository": "example/dependencies",
        "catalog-tag": "binary-v1",
        "tool-commit": "abc123",
        "catalog-sha256": "a" * 64,
    }
    for name, data in (("recipes", recipe), ("binaries", binary)):
        file = declarations / (name + suffix)
        if suffix == ".json":
            file.write_text(json.dumps(data))
        else:
            file.write_text(
                "\n".join(f"{k} = {json.dumps(v)}" for k, v in data.items())
            )
    write_project(
        tmp_path,
        extra=(
            f'recipes = "inputs/recipes{suffix}"\n'
            f'binaries = "inputs/binaries{suffix}"\n'
        ),
    )
    settings = load_settings(tmp_path, environ={})
    assert settings.recipes.location == archive
    assert settings.recipes.sha256 == "a" * 64
    assert settings.recipes.names == ("sdk", "tools")
    assert settings.binaries.repository == "example/dependencies"
    assert settings.binaries.catalog_tag == "binary-v1"
    assert settings.binaries.tool_commit == "abc123"


@pytest.mark.req("SP-ASHIBA-014")
def test_inline_archive_tables_and_referenced_tables_have_the_same_shape(tmp_path):
    """Inline declarations retain a remote archive location and its checksum."""
    write_project(
        tmp_path,
        python=False,
        extra="""[recipes]
location = "https://example.invalid/releases/recipes.tar.gz"
sha256 = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
names = ["sdk"]
[binaries]
repository = "example/dependencies"
catalog-tag = "v1"
tool-commit = "abc123"
catalog-sha256 = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
""",
    )
    settings = load_settings(tmp_path, environ={})
    assert (
        settings.recipes.location == "https://example.invalid/releases/recipes.tar.gz"
    )
    assert settings.recipes.sha256 == "a" * 64
    assert settings.recipes.names == ("sdk",)
    assert settings.binaries.catalog_tag == "v1"


@pytest.mark.req("SP-ASHIBA-034")
@pytest.mark.parametrize("sdist", [False, True], ids=["checkout", "sdist"])
def test_finds_sibling_sources_and_sources_inside_an_sdist_without_writing(
    tmp_path, sdist
):
    """One relative input locates adjacent checkout files or bundled sdist files."""
    project = tmp_path / "python"
    config = write_project(project)
    source = (project if sdist else tmp_path) / "cpp"
    source.mkdir()
    (source / "conanfile.py").write_text("# consumer\n")
    (source / "conan.lock").write_text("{}\n")
    (source / "recipe.json").write_text(
        json.dumps(
            {
                "location": "https://example.invalid/recipes.tgz",
                "sha256": "a" * 64,
                "names": ["sdk"],
            }
        )
    )
    config.write_text(
        config.read_text()
        .replace('consumer = "conanfile.py"', 'consumer = "../cpp/conanfile.py"')
        .replace('lockfile = "conan.lock"', 'lockfile = "../cpp/conan.lock"')
        + 'recipes = "../cpp/recipe.json"\n'
    )
    before = {
        str(p.relative_to(tmp_path)): p.read_bytes()
        for p in tmp_path.rglob("*")
        if p.is_file()
    }
    settings = load_settings(project, environ={})
    assert settings.consumer == source / "conanfile.py"
    assert settings.lockfile == source / "conan.lock"
    assert settings.recipes.sha256 == "a" * 64
    after = {
        str(p.relative_to(tmp_path)): p.read_bytes()
        for p in tmp_path.rglob("*")
        if p.is_file()
    }
    assert after == before
    assert not (source / "CMakeUserPresets.json").exists()
    assert not settings.output.exists()


def write_adjacent_project(project, *, python=True):
    """Declare Conan inputs in a source tree beside the project."""
    config = write_project(
        project,
        python=python,
        extra=(
            'recipes = "../cpp/declarations/recipes.json"\n'
            'binaries = "../cpp/declarations/binaries.json"\n'
        ),
    )
    config.write_text(
        config.read_text()
        .replace('consumer = "conanfile.py"', 'consumer = "../cpp"')
        .replace('lockfile = "conan.lock"', 'lockfile = "../cpp/conan.lock"')
        .replace('"profiles/', '"../cpp/profiles/')
    )
    return config


def write_adjacent_inputs(source, *, catalog_tag="bundled", include_sdist=True):
    """Give the tree its own profiles, lockfile, and archive declarations."""
    for name in ("conan.lock", "profiles/host", "profiles/build", "recipes.tgz"):
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("fixture input")
    declarations = source / "declarations"
    declarations.mkdir()
    (declarations / "recipes.json").write_text(
        json.dumps(
            {
                "location": "../recipes.tgz",
                "sha256": "a" * 64,
                "names": ["sdk"],
                "include-sdist": include_sdist,
            }
        )
    )
    (declarations / "binaries.json").write_text(
        json.dumps(
            {
                "repository": "example/deps",
                "catalog-tag": catalog_tag,
                "tool-commit": "abc",
                "catalog-sha256": "b" * 64,
            }
        )
    )


def assert_adjacent_inputs(settings, source, catalog_tag):
    assert settings.consumer == source
    assert settings.lockfile == source / "conan.lock"
    assert settings.host_profile == str(source / "profiles/host")
    assert settings.build_profile == str(source / "profiles/build")
    assert settings.recipes.location == source / "recipes.tgz"
    assert settings.binaries.catalog_tag == catalog_tag


@pytest.mark.req("SP-ASHIBA-053")
@pytest.mark.req("SP-ASHIBA-034")
@pytest.mark.parametrize("neighbor", ["absent", "empty", "matching", "lock-directory"])
def test_extracted_sdist_uses_its_bundled_inputs_regardless_of_parent(
    tmp_path, neighbor
):
    """The parent directory cannot change which Conan inputs the sdist reads."""
    project = tmp_path / "python"
    write_adjacent_project(project)
    (project / "PKG-INFO").touch()
    write_adjacent_inputs(project / "cpp")
    outside = tmp_path / "cpp"
    if neighbor == "empty":
        outside.mkdir()
    elif neighbor == "matching":
        write_adjacent_inputs(outside, catalog_tag="neighbor")
    elif neighbor == "lock-directory":
        (outside / "conan.lock").mkdir(parents=True)

    assert_adjacent_inputs(
        load_settings(project, environ={}), project / "cpp", "bundled"
    )


@pytest.mark.req("SP-ASHIBA-053")
@pytest.mark.req("SP-ASHIBA-054")
def test_sdist_uses_the_wrapper_inputs_and_rejects_a_missing_bundled_declaration(
    tmp_path,
):
    """Declared paths need a bundled file; explicit wrapper paths can use the parent."""
    project = tmp_path / "python"
    config = write_adjacent_project(project)
    (project / "PKG-INFO").touch()
    write_adjacent_inputs(project / "cpp")
    outside = tmp_path / "cpp"
    write_adjacent_inputs(outside)
    (outside / "declarations/recipes.json").write_text(
        json.dumps(
            {"location": "../recipes.tgz", "sha256": "b" * 64, "names": ["external"]}
        )
    )
    overrides = {
        "lockfile": "../cpp/conan.lock",
        "recipes": "../cpp/declarations/recipes.json",
    }
    settings = load_settings(config, overrides=overrides, environ={})
    assert settings.lockfile == outside / "conan.lock"
    assert settings.recipes.location == outside / "recipes.tgz"
    assert settings.recipes.names == ("external",)
    (outside / "conan.lock").unlink()
    with pytest.raises(SettingsError) as caught:
        load_settings(config, overrides=overrides, environ={})
    assert "lockfile" in caught.value.reason
    assert str(outside / "conan.lock") in caught.value.reason
    (outside / "declarations/recipes.json").unlink()
    explicit = load_settings(
        config, overrides={"recipes": overrides["recipes"]}, environ={}
    )
    with pytest.raises(SettingsError) as caught:
        assert explicit.recipes.names
    assert "recipes" in caught.value.reason
    assert str(outside / "declarations/recipes.json") in caught.value.reason

    missing = project / "cpp/declarations/recipes.json"
    missing.unlink()
    bundled = load_settings(config, environ={})
    with pytest.raises(SettingsError) as caught:
        assert bundled.recipes.names
    assert "recipes" in caught.value.reason
    assert str(missing) in caught.value.reason
    assert "sdist" in caught.value.next_action


@pytest.mark.req("SP-ASHIBA-053")
@pytest.mark.req("SP-ASHIBA-012")
def test_extracted_sdist_reports_a_missing_bundled_input_even_if_the_parent_has_it(
    tmp_path,
):
    """A missing bundled profile names the setting and its expected sdist path."""
    project = tmp_path / "python"
    write_adjacent_project(project)
    (project / "PKG-INFO").touch()
    write_adjacent_inputs(project / "cpp")
    write_adjacent_inputs(tmp_path / "cpp")
    missing = project / "cpp/profiles/host"
    missing.unlink()

    with pytest.raises(SettingsError) as caught:
        load_settings(project, environ={})
    assert "host-profile" in caught.value.reason
    assert str(missing) in caught.value.reason


@pytest.mark.req("SP-ASHIBA-053")
def test_extracted_sdist_rejects_a_bundled_path_that_resolves_outside(tmp_path):
    """An embedded parent component cannot make the bundled path leave the sdist."""
    project = tmp_path / "python"
    config = write_adjacent_project(project)
    (project / "PKG-INFO").touch()
    write_adjacent_inputs(project / "cpp")
    write_adjacent_inputs(tmp_path / "cpp")
    bundled = project / "cpp/../../cpp/conan.lock"
    declare_path(config, "lockfile", "../cpp/../../cpp/conan.lock")

    with pytest.raises(SettingsError) as caught:
        load_settings(project, environ={})
    assert "lockfile" in caught.value.reason
    assert str(bundled) in caught.value.reason


@pytest.mark.req("SP-ASHIBA-053")
@pytest.mark.req("SP-ASHIBA-018")
def test_recipe_inclusion_in_an_extracted_sdist_reads_the_bundled_declaration(
    tmp_path,
):
    """A neighboring declaration cannot disable recipe inclusion for the sdist."""
    project = tmp_path / "python"
    config = write_adjacent_project(project)
    (project / "PKG-INFO").touch()
    write_adjacent_inputs(project / "cpp")
    write_adjacent_inputs(tmp_path / "cpp", catalog_tag="neighbor", include_sdist=False)

    settings = load_sdist_settings(config)
    assert settings is not None
    assert settings.recipes.include_sdist
    assert settings.recipes.location == project / "cpp/recipes.tgz"


@pytest.mark.req("SP-ASHIBA-053")
@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.req("SP-ASHIBA-042")
@pytest.mark.parametrize("source", ["environment", "argument"])
@pytest.mark.parametrize("build_profile", ["named", "inherited"])
def test_extracted_sdist_preserves_profile_overrides_and_names(
    tmp_path, source, build_profile
):
    """Runtime profile paths, profile names, and host inheritance keep their meaning."""
    project = tmp_path / "python"
    config = write_adjacent_project(project)
    (project / "PKG-INFO").touch()
    write_adjacent_inputs(project / "cpp")
    outside = tmp_path / "cpp"
    write_adjacent_inputs(outside)
    config.write_text(
        config.read_text().replace(
            'build-profile = "../cpp/profiles/build"\n',
            'build-profile = "named"\n' if build_profile == "named" else "",
        )
    )
    env = {"ASHIBA_HOST_PROFILE": "../cpp/profiles/host"}
    overrides = {}
    if source == "argument":
        env["ASHIBA_HOST_PROFILE"] = "environment-profile"
        overrides["host-profile"] = "../cpp/profiles/host"

    settings = load_settings(project, environ=env, overrides=overrides)
    host = str(outside / "profiles/host")
    assert settings.host_profile == host
    assert settings.build_profile == (host if build_profile == "inherited" else "named")
    assert settings.consumer == project / "cpp"


@pytest.mark.req("SP-ASHIBA-053")
@pytest.mark.req("SP-ASHIBA-060")
@pytest.mark.parametrize("sdist", [False, True], ids=["checkout", "sdist"])
@pytest.mark.parametrize("context", ["host", "build"])
@pytest.mark.parametrize(
    "source", ["override", "environment", "overlay-str", "overlay-path"]
)
def test_runtime_profile_paths_require_the_declared_file(
    tmp_path, sdist, context, source
):
    """Runtime profile paths require their own file, even when a bundled copy exists."""
    project = tmp_path / "python"
    config = write_adjacent_project(project)
    write_adjacent_inputs(project / "cpp")
    if sdist:
        (project / "PKG-INFO").touch()
    key = f"{context}-profile"
    profile = f"../cpp/profiles/{context}"
    declared = load_settings(config, environ={})
    assert getattr(declared, key.replace("-", "_")) == str(
        project / "cpp/profiles" / context
    )

    overrides, environ = {}, {}
    if source == "override":
        overrides[key] = profile
    elif source == "environment":
        variable = "ASHIBA_" + key.upper().replace("-", "_")
        environ[variable] = profile
    else:
        key += "-overlays"
        overrides[key] = [Path(profile) if source == "overlay-path" else profile]

    outside = tmp_path / "cpp/profiles" / context
    with pytest.raises(SettingsError) as caught:
        load_settings(config, environ=environ, overrides=overrides)
    assert key in caught.value.reason
    assert str(outside) in caught.value.reason
    assert "provide the file at the declared path" in caught.value.next_action

    outside.parent.mkdir(parents=True)
    outside.touch()
    settings = load_settings(config, environ=environ, overrides=overrides)
    expected = (str(outside),) if source.startswith("overlay") else str(outside)
    assert getattr(settings, key.replace("-", "_")) == expected


@pytest.mark.req("SP-ASHIBA-053")
@pytest.mark.parametrize("neighbor", [False, True], ids=["absent", "matching"])
def test_extracted_sdist_uses_its_bundled_baseline(tmp_path, neighbor):
    """A baseline declared in the sdist resolves to the bundled file."""
    project = tmp_path / "python"
    write_project(project, extra='baseline = "../cpp/baseline.json"\n')
    (project / "PKG-INFO").touch()
    bundled = project / "cpp/baseline.json"
    bundled.parent.mkdir()
    bundled.write_text("{}")
    if neighbor:
        outside = tmp_path / "cpp/baseline.json"
        outside.parent.mkdir()
        outside.write_text("{}")

    assert load_settings(project, environ={}).baseline == bundled


@pytest.mark.req("SP-ASHIBA-053")
@pytest.mark.req("SP-ASHIBA-012")
def test_extracted_sdist_reports_a_missing_bundled_baseline(tmp_path):
    """A baseline missing from the sdist names the setting and expected path."""
    project = tmp_path / "python"
    write_project(project, extra='baseline = "../cpp/baseline.json"\n')
    (project / "PKG-INFO").touch()
    outside = tmp_path / "cpp/baseline.json"
    outside.parent.mkdir()
    outside.write_text("{}")

    with pytest.raises(SettingsError) as caught:
        load_settings(project, environ={})
    assert "baseline" in caught.value.reason
    assert str(project / "cpp/baseline.json") in caught.value.reason
    assert "sdist" in caught.value.next_action


@pytest.mark.req("SP-ASHIBA-053")
@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.parametrize("source", ["environment", "argument"])
def test_extracted_sdist_preserves_baseline_overrides(tmp_path, source):
    """A baseline supplied at runtime can still refer to the adjacent file."""
    project = tmp_path / "python"
    write_project(project, extra='baseline = "../cpp/baseline.json"\n')
    (project / "PKG-INFO").touch()
    outside = tmp_path / "cpp/baseline.json"
    for path in (outside, project / "cpp/baseline.json"):
        path.parent.mkdir()
        path.write_text("{}")
    environment = {"ASHIBA_BASELINE": "../cpp/baseline.json"}
    overrides = {}
    if source == "argument":
        environment["ASHIBA_BASELINE"] = "missing.json"
        overrides["baseline"] = "../cpp/baseline.json"

    settings = load_settings(project, environ=environment, overrides=overrides)
    assert settings.baseline == outside


@pytest.mark.req("SP-ASHIBA-034")
def test_checkout_uses_the_adjacent_baseline(tmp_path):
    """A checkout prefers the declared adjacent baseline file."""
    project = tmp_path / "python"
    write_project(project, extra='baseline = "../cpp/baseline.json"\n')
    outside = tmp_path / "cpp/baseline.json"
    for path in (outside, project / "cpp/baseline.json"):
        path.parent.mkdir()
        path.write_text("{}")

    assert load_settings(project, environ={}).baseline == outside


@pytest.mark.req("SP-ASHIBA-034")
@pytest.mark.parametrize("python", [True, False], ids=["checkout", "standalone"])
def test_checkout_and_standalone_settings_use_the_adjacent_inputs(tmp_path, python):
    """Checkout and ashiba.toml paths prefer the declared adjacent tree."""
    project = tmp_path / "project"
    write_adjacent_project(project, python=python)
    if not python:
        (project / "PKG-INFO").touch()
    write_adjacent_inputs(project / "cpp")
    outside = tmp_path / "cpp"
    write_adjacent_inputs(outside, catalog_tag="neighbor")

    assert_adjacent_inputs(load_settings(project, environ={}), outside, "neighbor")


@pytest.mark.req("SP-ASHIBA-014")
def test_explicit_config_path_selects_a_cpp_project_in_a_mixed_checkout(tmp_path):
    """An explicit ashiba.toml can be read beside an unrelated pyproject.toml."""
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "unrelated"\n')
    config = write_project(tmp_path, python=False)
    assert load_settings(config, environ={}).config_file == config
    assert load_settings(tmp_path, environ={}).config_file == config


@pytest.mark.req("SP-ASHIBA-008")
@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.parametrize("names", [None, [], "sdk", ["sdk", "sdk"], [""], ["   "], [7]])
def test_recipe_declaration_requires_distinct_nonempty_names(tmp_path, names):
    """Archive recipe names are available before deciding whether to download."""
    declaration = {"location": "https://example.invalid/r", "sha256": "a" * 64}
    if names is not None:
        declaration["names"] = names
    (tmp_path / "recipes.json").write_text(json.dumps(declaration))
    write_project(tmp_path, extra='recipes = "recipes.json"\n')
    settings = load_settings(tmp_path, environ={})
    with pytest.raises(SettingsError) as caught:
        assert settings.recipes.names
    assert "names" in caught.value.reason
    assert caught.value.next_action


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.parametrize(
    ("old", "new", "key"),
    [
        ('consumer = "conanfile.py"\n', "", "consumer"),
        ('lockfile = "conan.lock"\n', "", "lockfile"),
        ('host-profile = "profiles/host"\n', "", "host-profile"),
        ('build-profile = "profiles/build"', 'build-profile = ""', "build-profile"),
        ('build-profile = "profiles/build"', "build-profile = false", "build-profile"),
        ('output = "out"\n', "", "output"),
        ('consumer = "conanfile.py"', 'consumer = "missing.py"', "consumer"),
        ('lockfile = "conan.lock"', 'lockfile = "missing.lock"', "lockfile"),
        (
            'host-profile = "profiles/host"',
            'host-profile = "profiles/missing"',
            "host-profile",
        ),
        ('output = "out"', "output = 7", "output"),
        ('output = "out"', 'output = ""', "output"),
    ],
)
def test_missing_or_invalid_required_values_identify_the_setting(
    tmp_path, old, new, key
):
    """Invalid required inputs identify the key and how the user can correct it."""
    config = write_project(tmp_path)
    config.write_text(config.read_text().replace(old, new))
    with pytest.raises(SettingsError) as caught:
        load_settings(tmp_path, environ={})
    assert key in caught.value.reason
    assert caught.value.operation
    assert caught.value.next_action


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.parametrize(
    ("extra", "key"),
    [
        ('mode = "typo"\n', "mode"),
        ('stage = "typo"\n', "stage"),
        ('modde = "offline"\n', "modde"),
        ("options = []\n", "options"),
        ('conf = {"jobs" = [1, 2]}\n', "conf"),
        ('binaries = {repository = "example/deps"}\n', "catalog-tag"),
        ("purposes = []\n", "purposes"),
    ],
)
def test_invalid_choices_tables_and_archive_inputs_stop_with_a_diagnosis(
    tmp_path, extra, key
):
    """Malformed values stop before preparation and identify the correction."""
    write_project(tmp_path, extra=extra)
    with pytest.raises(SettingsError) as caught:
        load_settings(tmp_path, environ={})
    assert key in caught.value.reason
    assert caught.value.next_action


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.req("SP-ASHIBA-054")
@pytest.mark.parametrize("checksum", ["", ', sha256 = "bad"'])
def test_invalid_recipe_checksum_is_reported_when_the_declaration_is_used(
    tmp_path, checksum
):
    """A missing or malformed declared digest identifies the needed correction."""
    write_project(
        tmp_path,
        extra='recipes = {location = "https://example.invalid/r", names = ["sdk"]'
        + checksum
        + "}\n",
    )
    settings = load_settings(tmp_path, environ={})
    with pytest.raises(SettingsError) as caught:
        assert settings.recipes.names
    assert "sha256" in caught.value.reason
    assert caught.value.next_action


@pytest.mark.req("SP-ASHIBA-009")
def test_offline_and_release_cannot_be_selected_together(tmp_path):
    """Conflicting modes are rejected while reading the settings."""
    write_project(tmp_path)
    with pytest.raises(SettingsError) as caught:
        load_settings(tmp_path, overrides={"mode": ["offline", "release"]}, environ={})
    assert "mode" in caught.value.reason
    assert "one" in caught.value.next_action


@pytest.mark.req("SP-ASHIBA-033")
@pytest.mark.parametrize("stage", ["recipes", "fetch", "install", "all"])
def test_preparation_can_select_each_stage(tmp_path, stage):
    """Export, fetch, install, and the full preparation can be selected separately."""
    write_project(tmp_path)
    assert (
        load_settings(tmp_path, overrides={"stage": stage}, environ={}).stage == stage
    )


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.parametrize(
    "requires", ["", '"conan>=2"', '"conan==2.15.1", "conan==2.16.0"']
)
def test_python_projects_need_one_exact_conan_pin(tmp_path, requires):
    """A missing, floating, or conflicting Conan version cannot start preparation."""
    write_project(tmp_path, requires=requires)
    with pytest.raises(SettingsError) as caught:
        load_settings(tmp_path, environ={})
    assert "conan" in caught.value.reason.lower()
    assert "conan==X.Y.Z" in caught.value.next_action


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.parametrize("version", ["", "2.15", "latest", 12])
def test_cpp_projects_need_an_exact_conan_version(tmp_path, version):
    """Standalone projects reject a missing or invalid Conan version."""
    config = write_project(tmp_path, python=False)
    config.write_text(config.read_text().replace('"2.15.1"', json.dumps(version)))
    with pytest.raises(SettingsError) as caught:
        load_settings(tmp_path, environ={})
    assert "conan-version" in caught.value.reason


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.parametrize(
    "contents", ["[tool.ashiba\n", '[tool.ashiba]\nconsumer = "unterminated']
)
def test_malformed_toml_reports_the_file_and_next_action(tmp_path, contents):
    """Malformed TOML identifies the input file and an action to correct it."""
    config = tmp_path / "pyproject.toml"
    config.write_text(contents)
    with pytest.raises(SettingsError) as caught:
        load_settings(tmp_path, environ={})
    assert str(config) in caught.value.reason
    assert "TOML" in caught.value.next_action


@pytest.mark.req("SP-ASHIBA-014")
def test_missing_configuration_reports_where_to_add_inputs(tmp_path):
    """An absent consumer configuration names the configuration choices."""
    with pytest.raises(SettingsError) as caught:
        load_settings(tmp_path, environ={})
    assert "pyproject.toml" in str(caught.value)
    assert "ashiba.toml" in str(caught.value)


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.parametrize("contents", ["{invalid json", "[]"])
def test_malformed_external_json_is_a_settings_failure(tmp_path, contents):
    """Unreadable JSON and non-table declarations identify the external file."""
    manifest = tmp_path / "recipes.json"
    manifest.write_text(contents)
    write_project(tmp_path, extra='recipes = "recipes.json"\n')
    settings = load_settings(tmp_path, environ={})
    with pytest.raises(SettingsError) as caught:
        assert settings.recipes.names
    assert str(manifest) in caught.value.reason
    assert caught.value.next_action


@pytest.mark.req("SP-ASHIBA-014")
def test_unknown_purpose_is_rejected(tmp_path):
    """A misspelled purpose cannot silently select wheel inputs."""
    write_project(tmp_path)
    with pytest.raises(SettingsError, match="purpose"):
        load_settings(tmp_path, purpose="typo", environ={})


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.parametrize("key", ["lockfile", "host-profile", "output"])
def test_paths_have_the_file_or_directory_kind_required_by_the_setting(tmp_path, key):
    """Output must be a directory; lock and profile paths must be files."""
    config = write_project(tmp_path)
    old = {
        "lockfile": 'lockfile = "conan.lock"',
        "host-profile": 'host-profile = "profiles/host"',
        "output": 'output = "out"',
    }[key]
    replacement = "conanfile.py" if key == "output" else "./profiles"
    config.write_text(config.read_text().replace(old, f'{key} = "{replacement}"'))
    with pytest.raises(SettingsError) as caught:
        load_settings(tmp_path, environ={})
    assert key in caught.value.reason


@pytest.mark.req("SP-ASHIBA-014")
def test_conan_pin_is_not_confused_with_a_different_distribution_name(tmp_path):
    """Only the Conan distribution supplies its pinned version."""
    write_project(
        tmp_path,
        requires='"conan-helper==9.9.9", " CONAN == 2.15.1 "',
    )
    assert load_settings(tmp_path, environ={}).conan_version == "2.15.1"


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.req("SP-ASHIBA-012")
@pytest.mark.req("SP-ASHIBA-019")
@pytest.mark.parametrize("key", PATH_SETTINGS)
@pytest.mark.parametrize(
    "value", ["bad\x00path", "x" * 256], ids=["null-byte", "long-component"]
)
def test_invalid_paths_identify_the_setting_and_how_to_correct_it(tmp_path, key, value):
    """Invalid path values report the operation, setting, and next action."""
    config = write_project(tmp_path)
    overrides = declare_path(config, key, value)
    error = bad_path_error(config, key, overrides)
    assert error.operation == "read settings"
    assert key in error.reason
    assert key in error.next_action


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.req("SP-ASHIBA-012")
@pytest.mark.req("SP-ASHIBA-019")
@pytest.mark.parametrize("key", PATH_SETTINGS)
def test_symlink_loops_identify_the_path_setting_and_how_to_correct_it(tmp_path, key):
    """A path through a symlink loop names the setting and its corrective action."""
    config = write_project(tmp_path)
    loop = tmp_path / "loop"
    try:
        loop.symlink_to(loop.name)
    except (OSError, NotImplementedError) as error:
        pytest.skip(f"symbolic links unavailable: {error}")
    overrides = declare_path(config, key, loop.name)
    error = bad_path_error(config, key, overrides)
    assert error.operation == "read settings"
    assert key in error.reason
    assert key in error.next_action


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.req("SP-ASHIBA-012")
@pytest.mark.req("SP-ASHIBA-019")
@pytest.mark.parametrize("key", PATH_SETTINGS)
def test_paths_the_system_cannot_inspect_identify_the_setting(
    tmp_path, monkeypatch, key
):
    """A path whose status the OS cannot report names the setting to correct.

    Python 3.12 treats EBADF from stat as a missing path and Python 3.14 treats
    every stat error that way, so the result must not depend on pathlib.
    """
    config = write_project(tmp_path)
    overrides = declare_path(config, key, "uninspectable")
    target = os.fspath(tmp_path.resolve() / "uninspectable")
    real_stat = os.stat

    def stat(path, *args, **kwargs):
        if isinstance(path, (str, os.PathLike)) and os.fspath(path) == target:
            raise OSError(errno.EBADF, os.strerror(errno.EBADF), target)
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", stat)
    error = bad_path_error(config, key, overrides)
    assert error.operation == "read settings"
    assert key in error.reason
    assert key in error.next_action


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.req("SP-ASHIBA-012")
def test_required_path_below_a_regular_file_is_reported_as_absent(tmp_path):
    """A required path below a regular file is reported as absent at its location."""
    config = write_project(tmp_path)
    declare_path(config, "consumer", "conanfile.py/consumer.py")
    with pytest.raises(SettingsError) as caught:
        load_settings(tmp_path, environ={})
    assert caught.value.operation == "read settings"
    assert "consumer" in caught.value.reason
    assert (
        str(tmp_path.resolve() / "conanfile.py" / "consumer.py") in caught.value.reason
    )
    assert caught.value.next_action


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.req("SP-ASHIBA-012")
def test_output_cannot_be_created_below_an_existing_file(tmp_path):
    """An output below a regular file reports the setting and a usable correction."""
    write_project(tmp_path)
    with pytest.raises(SettingsError) as caught:
        load_settings(tmp_path, overrides={"output": "conanfile.py/out"}, environ={})
    assert caught.value.operation == "read settings"
    assert "output" in caught.value.reason
    assert str(tmp_path.resolve() / "conanfile.py") in caught.value.reason
    assert "output" in caught.value.next_action


@pytest.mark.req("SP-ASHIBA-014")
def test_output_accepts_missing_directories_below_an_existing_directory(tmp_path):
    """A future output with directory ancestors is accepted without creating it."""
    write_project(tmp_path)
    output = tmp_path / "new" / "nested" / "out"
    assert (
        load_settings(tmp_path, overrides={"output": str(output)}, environ={}).output
        == output
    )
    assert not output.parent.parent.exists()


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.req("SP-ASHIBA-033")
@pytest.mark.parametrize("source", ["file", "environment", "argument"])
def test_binary_job_inputs_use_argument_environment_file_precedence(tmp_path, source):
    """A later stage can select the same baseline, home and package storage."""
    for name in ("file", "environment", "argument"):
        (tmp_path / f"{name}.json").write_text("{}")
    write_project(
        tmp_path,
        extra='baseline = "file.json"\nconan-home = "file-home"\n'
        'package-storage = "file-packages"\nremote-binaries = false\n',
    )
    environment = {
        "ASHIBA_BASELINE": "environment.json",
        "ASHIBA_CONAN_HOME": "environment-home",
        "ASHIBA_PACKAGE_STORAGE": "environment-packages",
        "ASHIBA_REMOTE_BINARIES": "1",
    }
    overrides = {
        "baseline": "argument.json",
        "conan-home": "argument-home",
        "package-storage": "argument-packages",
        "remote-binaries": False,
    }
    settings = load_settings(
        tmp_path,
        environ={} if source == "file" else environment,
        overrides=overrides if source == "argument" else None,
    )
    assert settings.baseline == tmp_path / f"{source}.json"
    assert settings.conan_home == tmp_path / f"{source}-home"
    assert settings.package_storage == tmp_path / f"{source}-packages"
    assert settings.remote_binaries == (source == "environment")
    assert not settings.conan_home.exists()
    assert not settings.package_storage.exists()


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("baseline", "missing.json"),
        ("conan-home", "conanfile.py"),
        ("package-storage", "conanfile.py/packages"),
        ("remote-binaries", "maybe"),
    ],
)
def test_invalid_binary_job_inputs_identify_the_correction(tmp_path, key, value):
    """Bad baseline, cache locations and boolean choices stop in settings."""
    write_project(tmp_path)
    with pytest.raises(SettingsError) as caught:
        load_settings(tmp_path, overrides={key: value}, environ={})
    assert key in caught.value.reason
    assert caught.value.next_action


@pytest.mark.req("SP-ASHIBA-009")
def test_remote_binaries_are_disabled_unless_the_consumer_selects_them(tmp_path):
    """The default preparation relies on cached or archived tool binaries."""
    write_project(tmp_path)
    settings = load_settings(tmp_path, environ={})
    assert settings.remote_binaries is False
    assert settings.baseline is None
    assert settings.conan_home is None
    assert settings.package_storage is None


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.parametrize("python", [True, False], ids=["pyproject", "standalone"])
@pytest.mark.parametrize("include", [None, False, True])
def test_recipe_sdist_inclusion_is_an_explicit_boolean(tmp_path, python, include):
    """Recipe inclusion is opt-in in both configuration locations."""
    declaration = {
        "location": "https://example.invalid/recipes.tgz",
        "sha256": "a" * 64,
        "names": ["sdk"],
    }
    if include is not None:
        declaration["include-sdist"] = include
    (tmp_path / "recipes.json").write_text(json.dumps(declaration))
    write_project(tmp_path, python=python, extra='recipes = "recipes.json"\n')
    assert load_settings(tmp_path, environ={}).recipes.include_sdist is bool(include)


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.parametrize("value", ["true", "1", 1, [], None])
def test_invalid_recipe_sdist_inclusion_stops_sdist_creation(tmp_path, value):
    """Only a TOML/JSON boolean selects recipe inclusion."""
    (tmp_path / "recipes.json").write_text(
        json.dumps(
            {
                "location": "https://example.invalid/recipes.tgz",
                "sha256": "a" * 64,
                "names": ["sdk"],
                "include-sdist": value,
            }
        )
    )
    write_project(tmp_path, extra='recipes = "recipes.json"\n')
    with pytest.raises(SettingsError, match="include-sdist.*boolean"):
        load_sdist_settings(tmp_path)


@pytest.mark.req("SP-ASHIBA-018")
def test_bundled_recipes_allow_an_unavailable_local_archive(tmp_path):
    """An extracted sdist loads inputs after the original archive is removed."""
    bundled = tmp_path / "ashiba-recipes" / "sdk"
    bundled.mkdir(parents=True)
    (bundled / "conanfile.py").write_text("# bundled recipe\n")
    write_project(
        tmp_path,
        extra='[tool.ashiba.recipes]\nlocation = "missing-recipes.tgz"\n'
        'sha256 = "' + "a" * 64 + '"\nnames = ["sdk"]\ninclude-sdist = true\n',
    )
    settings = load_settings(tmp_path, environ={})
    assert settings.recipes.location == tmp_path / "missing-recipes.tgz"
    assert settings.recipe_directory == tmp_path / "ashiba-recipes"


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.parametrize("declaration", [False, True])
def test_sdist_settings_do_not_require_conan_inputs_without_inclusion(
    tmp_path, declaration
):
    """Unchanged sdists need no consumer, lock, or profiles."""
    contents = '[project]\nname = "tiny"\nversion = "1.0"\n'
    if declaration:
        contents += "[tool.ashiba.recipes]\ninclude-sdist = false\n"
    (tmp_path / "pyproject.toml").write_text(contents)
    assert load_sdist_settings(tmp_path) is None


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.req("SP-ASHIBA-042")
@pytest.mark.parametrize("python", [True, False], ids=["pyproject", "standalone"])
@pytest.mark.parametrize(
    ("system", "machine", "selected"),
    [("linux", "x86_64", "linux-x86_64"), ("win32", "AMD64", "windows-x86_64")],
)
@pytest.mark.parametrize("level", range(1, 4), ids=["platform", "purpose", "both"])
def test_omitted_build_profile_follows_platform_and_purpose_host_selection(
    tmp_path, monkeypatch, python, system, machine, selected, level
):
    """Defaulting waits until platform and purpose tables select the host profile."""
    monkeypatch.setattr(sys, "platform", system)
    monkeypatch.setattr(platform, "machine", lambda: machine)
    prefix = "tool.ashiba." if python else ""
    scopes = [
        f"{prefix}platforms.{selected}",
        f"{prefix}purposes.test",
        f"{prefix}purposes.test.platforms.{selected}",
    ]
    extra = "".join(
        f'[{scope}]\nhost-profile = "host{index}"\n'
        for index, scope in enumerate(scopes[:level], start=1)
    )
    config = write_project(tmp_path, python=python, extra=extra)
    config.write_text(
        config.read_text().replace('build-profile = "profiles/build"\n', "")
    )
    settings = load_settings(tmp_path, purpose="test", environ={})
    assert settings.host_profile == f"host{level}"
    assert settings.build_profile == f"host{level}"


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.req("SP-ASHIBA-019")
@pytest.mark.parametrize("python", [True, False], ids=["pyproject", "standalone"])
@pytest.mark.parametrize(
    ("system", "machine", "selected"),
    [("linux", "x86_64", "linux-x86_64"), ("win32", "AMD64", "windows-x86_64")],
)
@pytest.mark.parametrize("level", range(1, 4), ids=["platform", "purpose", "both"])
def test_platform_and_purpose_settings_replace_values_in_precedence_order(
    tmp_path, monkeypatch, python, system, machine, selected, level
):
    """The four file layers replace whole settings tables, including optional keys."""
    monkeypatch.setattr(sys, "platform", system)
    monkeypatch.setattr(platform, "machine", lambda: machine)
    prefix = "tool.ashiba." if python else ""
    scopes = [
        "",
        f"{prefix}platforms.{selected}",
        f"{prefix}purposes.test",
        f"{prefix}purposes.test.platforms.{selected}",
    ]
    rows = []
    for index, scope in enumerate(scopes[: level + 1]):
        if scope:
            rows.append(f"[{scope}]")
        rows.extend(
            [
                f'options = {{"layer{index}" = {index}}}',
                f'conf = {{"layer{index}" = {index}}}',
                f'recipes = {{location = "https://example.invalid/{index}.tgz", '
                f'sha256 = "{"a" * 64}", names = ["sdk{index}"]'
                + (", include-sdist = true" if index == 0 else "")
                + "}",
                f'binaries = {{repository = "example/deps{index}", '
                f'catalog-tag = "v{index}", '
                f'tool-commit = "commit{index}", catalog-sha256 = "{"b" * 64}"}}',
                f'remotes = ["remote{index}"]',
            ]
        )
        if index:
            rows.extend(
                [f'host-profile = "host{index}"', f'build-profile = "build{index}"']
            )
    write_project(tmp_path, python=python, extra="\n".join(rows) + "\n")
    settings = load_settings(tmp_path, purpose="test", environ={})
    assert settings.host_profile == f"host{level}"
    assert settings.build_profile == f"build{level}"
    assert dict(settings.options) == {f"layer{level}": str(level)}
    assert dict(settings.conf) == {f"layer{level}": str(level)}
    assert settings.recipes.names == (f"sdk{level}",)
    assert settings.recipes.include_sdist is False
    assert settings.binaries.repository == f"example/deps{level}"
    assert settings.remotes == (f"remote{level}",)


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.parametrize("python", [True, False], ids=["pyproject", "standalone"])
def test_arguments_and_environment_override_selected_platform_values(
    tmp_path, monkeypatch, python
):
    """File selection happens before the existing environment and argument overrides."""
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    prefix = "tool.ashiba." if python else ""
    write_project(
        tmp_path,
        python=python,
        extra=(
            f"[{prefix}purposes.wheel.platforms.linux-x86_64]\n"
            'host-profile = "platform-host"\nbuild-profile = "platform-build"\n'
            'output = "platform-out"\n'
        ),
    )
    for source in ("platform", "env", "arg"):
        settings = load_settings(
            tmp_path,
            environ={}
            if source == "platform"
            else {
                "ASHIBA_HOST_PROFILE": "env-host",
                "ASHIBA_BUILD_PROFILE": "env-build",
                "ASHIBA_OUTPUT": "env-out",
            },
            overrides={
                "host-profile": "arg-host",
                "build-profile": "arg-build",
                "output": "arg-out",
            }
            if source == "arg"
            else None,
        )
        assert settings.host_profile == f"{source}-host"
        assert settings.build_profile == f"{source}-build"
        assert settings.output == tmp_path / f"{source}-out"


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.parametrize("python", [True, False], ids=["pyproject", "standalone"])
@pytest.mark.parametrize("purpose", [False, True], ids=["base", "purpose"])
@pytest.mark.parametrize(
    "base_profile", [False, True], ids=["without-profile", "with-profile"]
)
def test_missing_platform_row_reports_the_scope_and_row_to_add(
    tmp_path, monkeypatch, python, purpose, base_profile
):
    """Declaring platforms requires the current row even when a base profile exists."""
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(platform, "machine", lambda: "AMD64")
    scope = (
        ("tool.ashiba." if python else "")
        + ("purposes.wheel." if purpose else "")
        + "platforms"
    )
    config = write_project(tmp_path, python=python, extra=f"[{scope}.linux-x86_64]\n")
    if not base_profile:
        config.write_text(
            config.read_text().replace('host-profile = "profiles/host"\n', "")
        )
    with pytest.raises(SettingsError) as caught:
        load_settings(tmp_path, environ={})
    assert "windows-x86_64" in caught.value.reason
    assert scope in caught.value.reason
    assert f"[{scope}.windows-x86_64]" in caught.value.next_action


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.parametrize("python", [True, False], ids=["pyproject", "standalone"])
@pytest.mark.parametrize("purpose", [False, True], ids=["base", "purpose"])
def test_empty_platform_row_inherits_and_unselected_purpose_is_ignored(
    tmp_path, monkeypatch, python, purpose
):
    """An empty current row inherits its scope; other purposes need no current row."""
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(platform, "machine", lambda: "AMD64")
    prefix = "tool.ashiba." if python else ""
    scope = prefix + ("purposes.wheel." if purpose else "")
    write_project(
        tmp_path,
        python=python,
        extra=(
            "options = {shared = true}\n"
            f"[{scope}platforms.linux-x86_64]\n"
            f"[{prefix}purposes.test.platforms.windows-x86_64]\n"
            'host-profile = "./missing-windows-profile"\n'
        ),
    )
    settings = load_settings(tmp_path, environ={})
    assert settings.host_profile == str(tmp_path / "profiles/host")
    assert dict(settings.options) == {"shared": "True"}


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.req("SP-ASHIBA-019")
@pytest.mark.parametrize(
    ("system", "machine", "selected"),
    [
        ("linux", "x86_64", "linux-x86_64"),
        ("linux", "AMD64", "linux-x86_64"),
        ("win32", "AMD64", "windows-x86_64"),
        ("win32", "x86_64", "windows-x86_64"),
        ("darwin", "arm64", "macos-aarch64"),
        ("darwin", "aarch64", "macos-aarch64"),
    ],
)
def test_each_supported_host_selects_its_own_row_from_either_cpu_spelling(
    tmp_path, monkeypatch, system, machine, selected
):
    """A project with rows for every supported platform loads the running host's row."""
    monkeypatch.setattr(sys, "platform", system)
    monkeypatch.setattr(platform, "machine", lambda: machine)
    write_project(
        tmp_path,
        extra="".join(
            f'[tool.ashiba.platforms.{name}]\nhost-profile = "{name}-host"\n'
            for name in ("linux-x86_64", "windows-x86_64", "macos-aarch64")
        ),
    )
    assert load_settings(tmp_path, environ={}).host_profile == f"{selected}-host"


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.req("SP-ASHIBA-019")
@pytest.mark.parametrize(
    ("system", "machine"),
    [("darwin", "x86_64"), ("linux", "aarch64"), ("win32", "ARM64")],
)
def test_platform_tables_reject_unsupported_hosts_but_legacy_settings_still_load(
    tmp_path, monkeypatch, system, machine
):
    """Only declared platform selection requires a supported OS and architecture."""
    monkeypatch.setattr(sys, "platform", system)
    monkeypatch.setattr(platform, "machine", lambda: machine)
    config = write_project(tmp_path)
    assert load_settings(tmp_path, environ={}).host_profile == str(
        tmp_path / "profiles/host"
    )
    config.write_text(config.read_text() + "[tool.ashiba.platforms.linux-x86_64]\n")
    for loader in (load_settings, load_sdist_settings):
        with pytest.raises(SettingsError) as caught:
            loader(tmp_path)
        assert system in caught.value.reason
        assert machine in caught.value.reason
        assert "unsupported" in caught.value.reason
        for name in ("linux-x86_64", "windows-x86_64", "macos-aarch64"):
            assert name in caught.value.next_action


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.parametrize("purpose", [False, True], ids=["base", "purpose"])
@pytest.mark.parametrize(
    ("extra", "key"),
    [
        ("platforms = []\n", "platforms"),
        ("[SCOPEplatforms.linux]\n", "linux"),
        ("[SCOPEplatforms]\nlinux-x86_64 = []\n", "linux-x86_64"),
        ('[SCOPEplatforms.linux-x86_64]\nconan-version = "2.34.0"\n', "conan-version"),
        ("[SCOPEplatforms.linux-x86_64.platforms.linux-x86_64]\n", "platforms"),
        ("[SCOPEplatforms.linux-x86_64.purposes.wheel]\n", "purposes"),
        (
            '[SCOPEplatforms.windows-x86_64]\nconan-version = "2.34.0"\n'
            "[SCOPEplatforms.linux-x86_64]\n",
            "conan-version",
        ),
    ],
)
def test_invalid_platform_tables_identify_the_invalid_name_or_shape(
    tmp_path, monkeypatch, purpose, extra, key
):
    """Platform rows accept documented names and settings without further nesting."""
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    scope = "tool.ashiba." + ("purposes.wheel." if purpose else "")
    extra = extra.replace("SCOPE", scope)
    if purpose and extra.startswith("platforms ="):
        extra = "[tool.ashiba.purposes.wheel]\n" + extra
    write_project(tmp_path, extra=extra)
    with pytest.raises(SettingsError) as caught:
        load_settings(tmp_path, environ={})
    assert key in caught.value.reason
    assert caught.value.next_action
    if "= []" in extra:
        assert "must be a table" in caught.value.reason
    if ".linux-x86_64.platforms" in extra or ".linux-x86_64.purposes" in extra:
        assert f"{scope}platforms.linux-x86_64" in caught.value.reason
    if key != "platforms":
        assert caught.value.reason != "unknown setting platforms"


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.parametrize(
    ("key", "base", "selected", "missing"),
    [
        (
            "recipes",
            '{location = "https://example.invalid/r", sha256 = "'
            + "a" * 64
            + '", names = ["sdk"]}',
            '{location = "https://example.invalid/other"}',
            "sha256",
        ),
        (
            "binaries",
            '{repository = "example/deps", catalog-tag = "v1", '
            'tool-commit = "abc", catalog-sha256 = "' + "a" * 64 + '"}',
            '{repository = "example/other"}',
            "catalog-tag",
        ),
    ],
)
def test_platform_archive_tables_do_not_inherit_missing_entries(
    tmp_path, monkeypatch, key, base, selected, missing
):
    """A partial archive declaration replaces the base and reports its missing key."""
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    write_project(
        tmp_path,
        extra=(
            f"{key} = {base}\n[tool.ashiba.platforms.linux-x86_64]\n"
            f"{key} = {selected}\n"
        ),
    )
    error = bad_path_error(tmp_path, key, overrides=None)
    assert missing in error.reason


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.req("SP-ASHIBA-034")
@pytest.mark.parametrize("sdist", [False, True], ids=["checkout", "sdist"])
@pytest.mark.parametrize("suffix", ["json", "toml"])
def test_selected_platform_paths_use_checkout_sdist_and_external_declaration_roots(
    tmp_path, monkeypatch, sdist, suffix
):
    """Only chosen paths must exist, using config and external declaration roots."""
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(platform, "machine", lambda: "AMD64")
    project = tmp_path / "python"
    source = (project if sdist else tmp_path) / "cpp"
    source.mkdir(parents=True)
    for name in ("conanfile.py", "conan.lock", "host", "build", "recipes.tgz"):
        (source / name).write_text("fixture input")
    declaration = {
        "location": "recipes.tgz",
        "sha256": "a" * 64,
        "names": ["sdk"],
        "include-sdist": True,
    }
    (source / f"recipes.{suffix}").write_text(
        json.dumps(declaration)
        if suffix == "json"
        else "\n".join(
            f"{key} = {json.dumps(value)}" for key, value in declaration.items()
        )
    )
    (source / "binaries.json").write_text(
        json.dumps(
            {
                "repository": "example/deps",
                "catalog-tag": "v1",
                "tool-commit": "abc",
                "catalog-sha256": "b" * 64,
            }
        )
    )
    write_project(
        project,
        extra=(
            "[tool.ashiba.platforms.linux-x86_64]\n"
            'consumer = "missing.py"\nhost-profile = "./missing-profile"\n'
            'recipes = "missing.json"\n'
            "[tool.ashiba.platforms.windows-x86_64]\n"
            "[tool.ashiba.purposes.wheel.platforms.windows-x86_64]\n"
            'consumer = "../cpp/conanfile.py"\nlockfile = "../cpp/conan.lock"\n'
            'host-profile = "../cpp/host"\nbuild-profile = "../cpp/build"\n'
            f'recipes = "../cpp/recipes.{suffix}"\nbinaries = "../cpp/binaries.json"\n'
            'output = "out/windows"\n'
        ),
    )
    for loader in (load_settings, load_sdist_settings):
        settings = loader(project)
        assert settings.consumer == source / "conanfile.py"
        assert settings.lockfile == source / "conan.lock"
        assert settings.host_profile == str(source / "host")
        assert settings.build_profile == str(source / "build")
        assert settings.recipes.location == source / "recipes.tgz"
        assert settings.binaries.repository == "example/deps"
        assert settings.output == project / "out/windows"
    assert not (project / "out").exists()


@pytest.mark.req("SP-ASHIBA-014")
def test_sdist_uses_selected_platform_before_deciding_recipe_inclusion(
    tmp_path, monkeypatch
):
    """A platform can disable sdist inclusion without requiring preparation inputs."""
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(platform, "machine", lambda: "AMD64")
    (tmp_path / "pyproject.toml").write_text(
        "[tool.ashiba.recipes]\ninclude-sdist = true\n"
        "[tool.ashiba.platforms.windows-x86_64.recipes]\ninclude-sdist = false\n"
    )
    assert load_sdist_settings(tmp_path) is None


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.parametrize(
    ("tables", "included", "locked", "cache_platform"),
    [
        pytest.param(
            "[tool.ashiba.platforms.windows-x86_64]\n"
            "[tool.ashiba.platforms.macos-aarch64]\n"
            "recipes = { include-sdist = false }\n",
            {"windows-x86_64": "base"},
            {"windows-x86_64", "macos-aarch64"},
            "windows-x86_64",
            id="base-without-host",
        ),
        pytest.param(
            "[tool.ashiba.purposes.wheel.platforms.linux-x86_64]\n"
            "[tool.ashiba.purposes.wheel.platforms.macos-aarch64]\n"
            'conan-home = ["not", "a", "path"]\n',
            {"linux-x86_64": "base", "macos-aarch64": "base"},
            {"linux-x86_64", "macos-aarch64"},
            "linux-x86_64",
            id="wheel-only",
        ),
        pytest.param(
            "[tool.ashiba.platforms.linux-x86_64]\n"
            'lockfile = "no-linux-input"\n'
            "[tool.ashiba.platforms.windows-x86_64]\n"
            'recipes = "no-windows-declaration"\n'
            "[tool.ashiba.purposes.wheel.platforms.windows-x86_64]\n"
            'lockfile = "windows.lock"\nrecipes = {location = "wheel.tgz", '
            'sha256 = "' + "a" * 64 + '", names = ["wheel"], include-sdist = true}\n'
            "[tool.ashiba.purposes.wheel.platforms.macos-aarch64]\n"
            'lockfile = "no-macos-input"\n',
            {"windows-x86_64": "wheel"},
            {"windows-x86_64"},
            "windows-x86_64",
            id="intersection-and-override",
        ),
        pytest.param(
            "",
            {"wheel": "base"},
            {"wheel"},
            "wheel",
            id="single-setting",
        ),
        pytest.param(
            "[tool.ashiba.platforms.linux-x86_64]\n"
            "[tool.ashiba.purposes.wheel.platforms.windows-x86_64]\n",
            {},
            set(),
            None,
            id="disjoint-tables",
        ),
    ],
)
def test_sdist_resolves_supported_wheel_rows_and_selects_one_conan_home(
    tmp_path, monkeypatch, tables, included, locked, cache_platform
):
    """Inclusion uses inherited or overridden declarations on eligible wheel rows."""
    monkeypatch.delenv("ASHIBA_CONAN_HOME", raising=False)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    config = write_project(
        tmp_path,
        extra=(
            'conan-home = "sdist-home"\n'
            'recipes = { location = "base.tgz", sha256 = "'
            + "a" * 64
            + '", names = ["base"], include-sdist = true }\n'
            + tables
        ),
    )
    (tmp_path / "windows.lock").touch()
    settings = load_sdist_recipe_settings(config, output=tmp_path / "sdist-output")
    if cache_platform is None:
        assert settings is None
    else:
        assert settings.platform == cache_platform
        assert settings.conan_home == tmp_path / "sdist-home"
        assert set(settings.platform_locks) == locked
        assert {
            name: archive.names[0] for name, archive in settings.recipe_archives.items()
        } == included
        if "wheel" in included.values():
            assert (
                settings.platform_locks["windows-x86_64"] == tmp_path / "windows.lock"
            )
