"""Locked recipe preparation verifies archives before populating a real cache."""

import errno
import fnmatch
import hashlib
import io
import json
import ntpath
import os
import shutil
import subprocess
import sys
import tarfile
import threading
import traceback
from dataclasses import replace
from functools import partial
from http.server import (
    BaseHTTPRequestHandler,
    SimpleHTTPRequestHandler,
    ThreadingHTTPServer,
)
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace

import pytest

from ashiba import preparation
from ashiba.errors import AshibaError, SettingsError
from ashiba.gateway import checked_conan
from ashiba.settings import BinaryRestore, RecipeArchive, load_settings


@pytest.fixture
def conan(tmp_path):
    return checked_conan(
        "2.34.0",
        tmp_path / "out",
        environ={**os.environ, "CONAN_HOME": str(tmp_path / "home")},
    )


@pytest.fixture
def generated_environments(tmp_path, conan, run_conan, write_profile):
    """Generate both environments directly with Conan, without ashiba preparation."""
    consumer = tmp_path / "separate graph"
    consumer.mkdir()
    (consumer / "conanfile.py").write_text(
        "from conan import ConanFile\nclass Consumer(ConanFile):\n"
        "    settings = 'os', 'arch', 'build_type'\n"
        "    generators = 'VirtualBuildEnv', 'VirtualRunEnv'\n"
    )
    profile = consumer / "profile"
    write_profile(
        profile,
        settings={"build_type": "Release"},
        extra="[buildenv]\nASHIBA_FIXTURE_BUILD=from-conan-build\n"
        "[runenv]\nASHIBA_FIXTURE_RUN=from-conan-run\n",
    )
    generators = consumer / "generated environments"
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
    return generators


@pytest.mark.req("SP-ASHIBA-039")
@pytest.mark.parametrize("kind", ["build", "run"])
@pytest.mark.parametrize("base", ["current", "empty", "mapping"])
def test_generated_conan_environment_is_available_without_preparation(
    generated_environments, monkeypatch, kind, base
):
    """A separate graph supplies either environment and respects an empty base."""
    monkeypatch.setenv("ASHIBA_FIXTURE_BASE", "inherited")
    environment = (
        None
        if base == "current"
        else {}
        if base == "empty"
        else {"ASHIBA_FIXTURE_BASE": "explicit"}
    )
    before = dict(os.environ)
    # Also exercise relative directory paths, including spaces.
    monkeypatch.chdir(generated_environments.parent)
    options = {} if kind == "build" else {"kind": kind}
    result = preparation.conan_environment(
        generated_environments.name, environ=environment, **options
    )
    assert result[f"ASHIBA_FIXTURE_{kind.upper()}"] == f"from-conan-{kind}"
    other = "RUN" if kind == "build" else "BUILD"
    assert f"ASHIBA_FIXTURE_{other}" not in result
    assert (
        result.get("ASHIBA_FIXTURE_BASE")
        == {"current": "inherited", "empty": None, "mapping": "explicit"}[base]
    )
    assert (
        sorted(
            key
            for key in os.environ.keys() | before.keys()
            if os.environ.get(key) != before.get(key)
        )
        == []
    )
    if environment is not None:
        assert environment == (
            {} if base == "empty" else {"ASHIBA_FIXTURE_BASE": "explicit"}
        )


@pytest.mark.req("SP-ASHIBA-039")
@pytest.mark.req("SP-ASHIBA-010")
@pytest.mark.req("SP-ASHIBA-011")
@pytest.mark.parametrize("kind", ["build", "run"])
def test_generated_conan_environment_excludes_credentials_and_consumer_git(
    generated_environments, kind
):
    """Neither base inputs nor activated scripts can return tokens or Git paths."""
    excluded = {
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "GH_ENTERPRISE_TOKEN",
        "GITHUB_ENTERPRISE_TOKEN",
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_COMMON_DIR",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_CEILING_DIRECTORIES",
    }
    suffix = "bat" if os.name == "nt" else "sh"
    script = generated_environments / f"conan{kind}.{suffix}"
    with script.open("a") as target:
        target.write("\n")
        for key in excluded:
            target.write(
                f'set "{key}=fixture-script-value"\n'
                if os.name == "nt"
                else f"export {key}=fixture-script-value\n"
            )
    result = preparation.conan_environment(
        generated_environments,
        kind=kind,
        environ={key: "fixture-base-value" for key in excluded},
    )
    assert excluded.isdisjoint(result)
    assert result[f"ASHIBA_FIXTURE_{kind.upper()}"] == f"from-conan-{kind}"


@pytest.mark.req("SP-ASHIBA-039")
@pytest.mark.parametrize("kind", ["build", "run"])
def test_failed_generated_environment_activation_preserves_the_caller(
    generated_environments, kind
):
    """Activation failure leaves the parent unchanged and hides script output."""
    suffix = "bat" if os.name == "nt" else "sh"
    script = generated_environments / f"conan{kind}.{suffix}"
    with script.open("a") as target:
        target.write(
            '\nset "ASHIBA_FIXTURE_PARTIAL=changed"\n'
            "echo fixture-private-activation-output >&2\nexit /b 7\n"
            if os.name == "nt"
            else "\nexport ASHIBA_FIXTURE_PARTIAL=changed\n"
            "echo fixture-private-activation-output >&2\nexit 7\n"
        )
    before = dict(os.environ)
    with pytest.raises(AshibaError) as caught:
        preparation.conan_environment(generated_environments, kind=kind)
    assert caught.value.operation == f"read {kind} environment"
    assert f"conan{kind}" in caught.value.next_action
    assert "fixture-private-activation-output" not in str(caught.value)
    assert (
        sorted(
            key
            for key in os.environ.keys() | before.keys()
            if os.environ.get(key) != before.get(key)
        )
        == []
    )


@pytest.mark.req("SP-ASHIBA-039")
@pytest.mark.parametrize("kind", ["build", "run", "other"])
def test_unavailable_generated_environment_reports_the_operation_and_next_action(
    tmp_path, kind
):
    """An absent script or unsupported kind stops with instructions to recover."""
    with pytest.raises(AshibaError) as caught:
        preparation.conan_environment(tmp_path, kind=kind, environ={})
    assert "environment" in caught.value.operation
    assert caught.value.reason
    assert caught.value.next_action
    if kind == "other":
        assert "build" in caught.value.next_action
        assert "run" in caught.value.next_action
    else:
        assert f"conan{kind}" in caught.value.next_action


def recipe_source(name, *, extra=""):
    return (
        "from conan import ConanFile\n"
        f"class Recipe(ConanFile):\n    name = {name!r}\n" + extra
    ).encode()


def export_fixture(tmp_path, conan, name="sdk", version="1.2.3", *, namespace=""):
    folder = tmp_path / (name + "-source")
    folder.mkdir(exist_ok=True)
    (folder / "conanfile.py").write_bytes(recipe_source(name))
    return conan.export_recipe(folder, f"{name}/{version}{namespace}#" + "0" * 32)


def archive_fixture(tmp_path, names=("sdk",)):
    archive = tmp_path / "recipes.tar.gz"
    with tarfile.open(archive, "w:gz") as package:
        for name in names:
            data = recipe_source(name)
            entry = tarfile.TarInfo(f"recipes/{name}/conanfile.py")
            entry.size = len(data)
            package.addfile(entry, io.BytesIO(data))
    return archive


def settings_fixture(tmp_path, lock, *, archive=None, names=("sdk",), checksum=None):
    (tmp_path / "conanfile.py").write_text("# consumer\n")
    (tmp_path / "conan.lock").write_text(json.dumps(lock))
    values = (
        'conan-version = "2.34.0"\nconsumer = "conanfile.py"\n'
        'lockfile = "conan.lock"\nhost-profile = "default"\n'
        'build-profile = "default"\noutput = "out"\n'
    )
    if archive is not None:
        checksum = checksum or hashlib.sha256(archive.read_bytes()).hexdigest()
        values += (
            f"[recipes]\nlocation = {json.dumps(str(archive))}\n"
            f"sha256 = {json.dumps(checksum)}\nnames = {json.dumps(list(names))}\n"
        )
    (tmp_path / "ashiba.toml").write_text(values)
    return load_settings(tmp_path, environ={})


@pytest.mark.req("SP-ASHIBA-035")
@pytest.mark.parametrize("as_string", [False, True], ids=["path", "string"])
@pytest.mark.parametrize("existing", [False, True], ids=["new", "empty"])
def test_extract_recipe_archive_leaves_unlocked_recipes_for_editing_and_export(
    tmp_path, conan, monkeypatch, as_string, existing
):
    """The caller retains editable recipes without lock checks or automatic export."""
    archive = archive_fixture(tmp_path, ("sdk", "unlocked"))
    original = archive.read_bytes()
    destination = tmp_path / "caller" / "recipes"
    if existing:
        destination.mkdir(parents=True)
    calls = observe_processes(monkeypatch)
    result = preparation.extract_recipe_archive(
        str(archive) if as_string else archive,
        hashlib.sha256(original).hexdigest().upper(),
        destination,
        conan_version="2.34.0",
        environ=conan.environment,
    )
    assert result == destination
    assert calls and all(command[1:] == ["--version"] for command in calls)
    assert (result / "recipes" / "sdk" / "conanfile.py").read_bytes() == recipe_source(
        "sdk"
    )
    recipe = result / "recipes" / "unlocked"
    assert (recipe / "conanfile.py").read_bytes() == recipe_source("unlocked")
    assert not conan.recipe_cached("unlocked/9.0#" + "0" * 32)
    (recipe / "conanfile.py").write_bytes(
        recipe_source("unlocked", extra="    exports = 'caller.txt'\n")
    )
    (recipe / "caller.txt").write_text("caller-owned changes\n")
    reference = conan.export_recipe(recipe, "unlocked/9.0#" + "0" * 32)
    assert reference.startswith("unlocked/9.0#")
    assert (conan.recipe_folder(reference) / "caller.txt").read_text() == (
        "caller-owned changes\n"
    )
    assert (recipe / "caller.txt").is_file()
    assert archive.read_bytes() == original


@pytest.mark.req("SP-ASHIBA-035")
@pytest.mark.req("SP-ASHIBA-057")
def test_extract_recipe_archive_uses_the_explicit_conan(
    tmp_path, monkeypatch, selected_conan_with_path_decoy
):
    """Extraction uses the selected Conan for its version check."""
    selected, search_path, decoy_ran = selected_conan_with_path_decoy
    environment = {
        **os.environ,
        "PATH": search_path,
        "CONAN_HOME": str(tmp_path / "home"),
    }
    archive = archive_fixture(tmp_path)
    calls = observe_processes(monkeypatch)
    destination = preparation.extract_recipe_archive(
        archive,
        hashlib.sha256(archive.read_bytes()).hexdigest(),
        tmp_path / "extracted",
        conan_version="2.34.0",
        conan_executable=selected,
        environ=environment,
    )
    assert (destination / "recipes" / "sdk" / "conanfile.py").is_file()
    assert calls == [[str(selected), "--version"]]
    assert not decoy_ran.exists()


@pytest.mark.req("SP-ASHIBA-008")
@pytest.mark.req("SP-ASHIBA-035")
@pytest.mark.parametrize("existing", [False, True], ids=["new", "empty"])
def test_extract_recipe_archive_rejects_wrong_checksum_before_extracting(
    tmp_path, conan, existing
):
    """A wrong hash takes precedence over parsing and leaves no destination files."""
    archive = tmp_path / "not-an-archive"
    archive.write_bytes(b"not a tar archive")
    destination = tmp_path / "destination"
    if existing:
        destination.mkdir()
    with pytest.raises(AshibaError) as caught:
        preparation.extract_recipe_archive(
            archive,
            "0" * 64,
            destination,
            conan_version="2.34.0",
            environ=conan.environment,
        )
    assert caught.value.operation == "verify recipe archive"
    assert "SHA-256" in caught.value.reason
    assert caught.value.next_action
    assert not list(destination.rglob("*"))
    assert set(tmp_path.iterdir()) == (
        {archive, tmp_path / "home", destination}
        if existing
        else {archive, tmp_path / "home"}
    )


@pytest.mark.req("SP-ASHIBA-035")
@pytest.mark.parametrize("contents", ["file", "directory", "nested-directory"])
def test_extract_recipe_archive_preserves_nonempty_destinations_before_any_operations(
    tmp_path, monkeypatch, contents
):
    """An occupied destination is rejected without a CLI call or file changes."""
    destination = tmp_path / "destination"
    destination.mkdir()
    if contents == "file":
        (destination / "keep.txt").write_bytes(b"keep this file")
    else:
        child = destination / "keep"
        child.mkdir()
        if contents == "nested-directory":
            (child / "keep.txt").write_bytes(b"keep this nested file")
    before = {
        path.relative_to(tmp_path): path.read_bytes() if path.is_file() else None
        for path in tmp_path.rglob("*")
    }
    calls = observe_processes(monkeypatch)
    with pytest.raises(AshibaError) as caught:
        preparation.extract_recipe_archive(
            tmp_path / "missing-archive",
            "0" * 64,
            destination,
            conan_version="2.34.0",
            environ={"PATH": str(tmp_path / "no-cli")},
        )
    assert "destination" in caught.value.operation
    assert caught.value.next_action
    assert not calls
    assert {
        path.relative_to(tmp_path): path.read_bytes() if path.is_file() else None
        for path in tmp_path.rglob("*")
    } == before


@pytest.mark.req("SP-ASHIBA-008")
@pytest.mark.req("SP-ASHIBA-010")
@pytest.mark.req("SP-ASHIBA-035")
@pytest.mark.parametrize("response", ["success", "wrong-checksum", "download-failure"])
def test_extract_recipe_archive_downloads_with_real_conan_and_sanitizes_failures(
    tmp_path, conan, monkeypatch, capsys, response
):
    """URL downloads verify contents and erase temporary files, even on failure."""
    token = "fixture-only-extraction-download-token"
    archive = archive_fixture(tmp_path)
    content = archive.read_bytes()
    checksum = hashlib.sha256(content).hexdigest()
    environment = {**conan.environment, "GH_TOKEN": token, "GITHUB_TOKEN": token}
    before = dict(environment)
    requests, calls = [], []
    real_run = subprocess.run

    class Assets(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            requests.append(self.path)
            assert self.headers.get("Authorization") is None
            self.send_response(403 if response == "download-failure" else 200)
            self.end_headers()
            self.wfile.write(
                token.encode() if response == "download-failure" else content
            )

    def run(command, **kwargs):
        calls.append(command)
        assert Path(command[0]).stem != "gh"
        assert all(token not in value for value in kwargs["env"].values())
        return real_run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Assets)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    destination = tmp_path / "destination"
    try:
        arguments = (
            f"http://127.0.0.1:{server.server_port}/recipes.tar.gz",
            "0" * 64 if response == "wrong-checksum" else checksum,
            destination,
        )
        if response == "success":
            result = preparation.extract_recipe_archive(
                *arguments, conan_version="2.34.0", environ=environment
            )
            assert result == destination
            assert (result / "recipes" / "sdk" / "conanfile.py").read_bytes() == (
                recipe_source("sdk")
            )
        else:
            with pytest.raises(AshibaError) as caught:
                preparation.extract_recipe_archive(
                    *arguments, conan_version="2.34.0", environ=environment
                )
            assert caught.value.operation == (
                "verify recipe archive"
                if response == "wrong-checksum"
                else "fetch recipe archive"
            )
            assert caught.value.next_action
            assert token not in "".join(traceback.format_exception(caught.value))
            assert not list(destination.rglob("*"))
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert requests == ["/recipes.tar.gz"]
    assert [command[1] for command in calls] == ["--version", "source"]
    assert environment == before
    output = capsys.readouterr()
    assert token not in output.out + output.err
    assert not list(tmp_path.rglob("source_credentials.json"))
    assert all(
        token.encode() not in path.read_bytes()
        for path in tmp_path.rglob("*")
        if path.is_file()
    )
    assert not list(tmp_path.glob(".recipes-*"))


@pytest.fixture
def served_recipe_archive(tmp_path):
    assets = tmp_path / "assets"
    assets.mkdir()
    archive = archive_fixture(assets)
    handler = partial(SimpleHTTPRequestHandler, directory=assets)
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/{archive.name}"
            yield url, hashlib.sha256(archive.read_bytes()).hexdigest()
        finally:
            server.shutdown()
            thread.join(timeout=5)


@pytest.mark.req("SP-ASHIBA-035")
@pytest.mark.req("SP-ASHIBA-057")
@pytest.mark.req("SP-ASHIBA-059")
@pytest.mark.skipif(
    os.name == "nt", reason="Windows does not use /usr/bin/env shebangs"
)
@pytest.mark.parametrize(
    ("operation", "entry"),
    [
        ("extract", "cli"),
        ("prepare", "cli"),
        pytest.param("extract", "link/..", id="symlink-parent"),
        pytest.param("extract", "", id="empty-entry"),
    ],
)
def test_recipe_downloads_keep_the_callers_executable_search_path(
    tmp_path, conan, monkeypatch, served_recipe_archive, operation, entry
):
    """An absolute Conan wrapper can find its interpreter through a relative PATH."""
    monkeypatch.chdir(tmp_path)
    cli = tmp_path / "cli" if entry else tmp_path
    cli.mkdir(exist_ok=True)
    if entry == "link/..":
        (cli / "child").mkdir()
        (tmp_path / "link").symlink_to(cli / "child")
    (cli / "ashiba-python").symlink_to(sys.executable)
    wrapper = tmp_path / "selected-conan"
    wrapper.write_text(
        "#!/usr/bin/env ashiba-python\n"
        "import os, sys\n"
        f"os.execv({conan.executable!r}, sys.argv)\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    absolute = f"{tmp_path}/unused/../bin"
    search_path = os.pathsep.join((entry, absolute))
    environment = {
        **conan.environment,
        "CONAN_HOME": str(tmp_path / "caller-home"),
        "PATH": search_path,
    }
    paths = []
    real_run = subprocess.run

    def run(command, **kwargs):
        if command[0] == str(wrapper):
            paths.append((command[1], kwargs["env"]["PATH"]))
        return real_run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    url, checksum = served_recipe_archive
    if operation == "extract":
        destination = preparation.extract_recipe_archive(
            url,
            checksum,
            tmp_path / "extracted",
            conan_version="2.34.0",
            conan_executable=wrapper,
            environ=environment,
        )
        assert (destination / "recipes" / "sdk" / "conanfile.py").is_file()
    else:
        reference = export_fixture(tmp_path, conan)
        settings = settings_fixture(
            tmp_path, {"requires": [reference]}, archive=url, checksum=checksum
        )
        result = preparation.prepare(
            replace(settings, stage="recipes", conan_executable=wrapper),
            environ=environment,
        )
        assert result.recipe_references == (reference,)
    (download_path,) = [path for cmd, path in paths if cmd == "source"]
    first, second = download_path.split(os.pathsep)
    assert Path(first).is_absolute() and Path(first).samefile(cli)
    assert second == absolute
    assert all(path == search_path for cmd, path in paths if cmd != "source")
    assert environment["PATH"] == search_path


@pytest.mark.req("SP-ASHIBA-035")
@pytest.mark.req("SP-ASHIBA-059")
@pytest.mark.parametrize(
    "output_name",
    [
        pytest.param("out=cache", id="equals"),
        pytest.param(
            "out\ncache",
            id="line-feed",
            marks=pytest.mark.skipif(
                os.name == "nt", reason="Windows filenames cannot contain LF"
            ),
        ),
        pytest.param(
            "out\rcache",
            id="carriage-return",
            marks=pytest.mark.skipif(
                os.name == "nt", reason="Windows filenames cannot contain CR"
            ),
        ),
        pytest.param(
            "out-\udcff",
            id="non-utf8-byte",
            marks=pytest.mark.skipif(
                os.name == "nt", reason="Windows does not use POSIX byte filenames"
            ),
        ),
    ],
)
def test_recipe_downloads_use_a_temporary_home_in_special_output_paths(
    tmp_path, conan, monkeypatch, output_name
):
    """Both entry points isolate Conan downloads and remove their work dirs."""
    output = tmp_path / output_name
    try:
        output.mkdir()
    except (OSError, UnicodeError) as error:
        if (
            sys.platform == "darwin"
            and output_name == "out-\udcff"
            and (
                isinstance(error, UnicodeError)
                or error.errno in (errno.EILSEQ, errno.EINVAL)
            )
        ):
            pytest.skip("the test filesystem requires valid UTF-8 filenames")
        raise
    reference = export_fixture(tmp_path, conan)
    archive = archive_fixture(tmp_path)
    content = archive.read_bytes()
    caller_home = tmp_path / "caller-home"
    environment = {**conan.environment, "CONAN_HOME": str(caller_home)}
    settings = settings_fixture(tmp_path, {"requires": [reference]}, archive=archive)
    (tmp_path / ".conanrc").write_text("conan_home=./caller-home\n", encoding="utf-8")
    cwd = tmp_path / "caller"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    requests, download_dirs = [], []
    real_run = subprocess.run

    class Assets(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            requests.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(content)

    def run(command, **kwargs):
        result = real_run(command, **kwargs)
        if command[1:2] == ["source"]:
            stage = Path(kwargs["cwd"])
            home = Path(kwargs["env"]["CONAN_HOME"])
            assert stage == home.parent
            assert (home / "global.conf").is_file()
            download_dirs.append(stage)
        return result

    monkeypatch.setattr(subprocess, "run", run)
    with ThreadingHTTPServer(("127.0.0.1", 0), Assets) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/archive"
            destination = output / "extracted"
            assert (
                preparation.extract_recipe_archive(
                    url,
                    settings.recipes.sha256,
                    destination,
                    conan_version=settings.conan_version,
                    environ=environment,
                )
                == destination
            )
            assert (destination / "recipes" / "sdk" / "conanfile.py").is_file()
            result = preparation.prepare(
                replace(
                    settings,
                    recipes=replace(settings.recipes, location=url),
                    output=output,
                    stage="recipes",
                ),
                environ=environment,
            )
            assert result.recipe_references == (reference,)
        finally:
            server.shutdown()
            thread.join(timeout=5)
    assert requests == ["/archive", "/archive"]
    assert len(download_dirs) == 2
    assert all(not stage.exists() for stage in download_dirs)
    assert not list(output.glob(".recipes-*"))


@pytest.mark.req("SP-ASHIBA-010")
@pytest.mark.req("SP-ASHIBA-035")
@pytest.mark.parametrize(
    "explicit_environment", [False, True], ids=["default", "passed"]
)
def test_extract_recipe_archive_authentication_failures_leave_no_tokens_or_files(
    tmp_path, conan, monkeypatch, capsys, explicit_environment
):
    """Authentication uses the caller's credentials and removes all staging files."""
    token = "fixture-only-extraction-auth-token"
    environment = {**conan.environment, "GH_TOKEN": token}
    if not explicit_environment:
        monkeypatch.setenv("CONAN_HOME", environment["CONAN_HOME"])
        monkeypatch.setenv("GH_TOKEN", token)
    real_run = subprocess.run
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        if Path(command[0]).stem == "gh":
            assert kwargs["env"]["GH_TOKEN"] == token
            return subprocess.CompletedProcess(command, 1, token, token)
        assert all(token not in value for value in kwargs["env"].values())
        return real_run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    destination = tmp_path / "destination"
    with pytest.raises(AshibaError) as caught:
        preparation.extract_recipe_archive(
            "https://api.github.com/repos/example/fixture/releases/assets/123",
            "0" * 64,
            destination,
            conan_version="2.34.0",
            environ=environment if explicit_environment else None,
        )
    assert caught.value.operation == "fetch recipe archive"
    assert caught.value.next_action
    assert token not in "".join(traceback.format_exception(caught.value))
    assert [command[1:] for command in calls] == [["--version"], ["auth", "token"]]
    assert not list(destination.rglob("*"))
    assert not list(tmp_path.rglob("source_credentials.json"))
    assert not list(tmp_path.glob(".recipes-*"))
    assert all(
        token.encode() not in path.read_bytes()
        for path in tmp_path.rglob("*")
        if path.is_file()
    )
    output = capsys.readouterr()
    assert token not in output.out + output.err


@pytest.mark.req("SP-ASHIBA-008")
@pytest.mark.req("SP-ASHIBA-029")
def test_cached_declared_recipes_need_no_authentication_or_archive_download(
    tmp_path, conan, monkeypatch
):
    """Cached archive recipes are reused even when a remote recipe is absent."""
    reference = export_fixture(tmp_path, conan)
    settings = settings_fixture(
        tmp_path,
        {"requires": [reference + "%1234567890.0", "remote/9.0#" + "1" * 32]},
        archive=archive_fixture(tmp_path),
    )
    # An inaccessible location proves the cache check precedes any archive I/O.
    settings = replace(
        settings,
        recipes=replace(
            settings.recipes,
            location="https://api.github.com/repos/example/fixture/releases/assets/123",
        ),
    )
    real_run = subprocess.run
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        assert Path(command[0]).stem != "gh", "cached recipes must not authenticate"
        assert command[1] in ("cache", "list"), "only local cache lookups are needed"
        assert not any(arg.startswith(("-r", "--remote")) for arg in command[2:])
        return real_run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    assert preparation._export_recipes(settings, conan) == (reference,)
    assert calls
    assert not settings.output.exists()


@pytest.mark.req("SP-ASHIBA-008")
@pytest.mark.req("SP-ASHIBA-029")
@pytest.mark.parametrize("namespace", ["", "@sync-dev-org"])
def test_local_archive_exports_only_declared_locked_recipes_and_reuses_cached_ones(
    tmp_path, conan, monkeypatch, namespace
):
    """Generic recipe names and lock groups select exact exports from an archive."""
    cached = export_fixture(tmp_path, conan, "first-sdk")
    # Obtain the second revision using a separate test-private Conan home.
    other = checked_conan(
        "2.34.0",
        tmp_path / "other-out",
        environ={**os.environ, "CONAN_HOME": str(tmp_path / "other-home")},
    )
    missing = export_fixture(tmp_path, other, "other-sdk", "4.5.6", namespace=namespace)
    archive = archive_fixture(tmp_path, ("first-sdk", "other-sdk", "unrequested"))
    settings = settings_fixture(
        tmp_path,
        {"requires": [cached], "build_requires": [missing + "%1234"]},
        archive=archive,
        names=("first-sdk", "other-sdk"),
    )
    real_run = subprocess.run
    exported = []

    def run(command, **kwargs):
        assert Path(command[0]).stem != "gh", "local files need no authentication"
        assert command[1] not in ("source", "install")
        if command[1] == "export":
            exported.append(Path(command[2]).name)
        return real_run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    result = preparation.prepare(
        replace(settings, stage="recipes"), environ=conan.environment
    )
    assert result.recipe_references == (cached, missing)
    assert exported == ["other-sdk"]
    assert conan.recipe_cached(missing)
    assert not conan.recipe_cached("unrequested/1.2.3#" + "0" * 32)
    assert archive.is_file()


@pytest.mark.req("SP-ASHIBA-008")
def test_checksum_mismatch_stops_before_opening_or_extracting_the_archive(
    tmp_path, conan
):
    """A corrupt non-archive with a wrong hash fails at checksum verification."""
    archive = tmp_path / "not-a-tar.gz"
    archive.write_bytes(b"unparseable archive with an incorrect hash")
    settings = settings_fixture(
        tmp_path,
        {"requires": ["sdk/1.2.3#" + "0" * 32]},
        archive=archive,
        checksum="0" * 64,
    )
    with pytest.raises(AshibaError) as caught:
        preparation._export_recipes(settings, conan)
    assert caught.value.operation == "verify recipe archive"
    assert "SHA-256" in caught.value.reason
    assert caught.value.next_action


@pytest.mark.req("SP-ASHIBA-008")
@pytest.mark.parametrize("namespace", ["", "@sync-dev-org"])
def test_exported_revision_mismatch_stops_before_dependency_install(
    tmp_path, conan, monkeypatch, namespace
):
    """Exporting different recipe contents prevents progression to Conan install."""
    locked = f"sdk/1.2.3{namespace}#" + "0" * 32
    settings = settings_fixture(
        tmp_path, {"requires": [locked]}, archive=archive_fixture(tmp_path)
    )
    real_run = subprocess.run
    calls = []

    def run(command, **kwargs):
        calls.append(command[1])
        return real_run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(AshibaError) as caught:
        preparation._export_recipes(settings, conan)
    assert caught.value.operation == "verify recipe revision"
    assert locked in caught.value.reason
    assert "install" not in calls
    assert not conan.recipe_cached(locked)
    assert caught.value.next_action


@pytest.mark.req("SP-ASHIBA-008")
@pytest.mark.parametrize("defect", ["not-locked", "no-revision", "not-in-archive"])
def test_missing_archive_recipe_or_locked_revision_identifies_the_input_to_correct(
    tmp_path, conan, defect
):
    """Declared recipes must have a locked revision and a matching archive entry."""
    reference = "sdk/1.2.3#" + "0" * 32
    lock = {"requires": [] if defect == "not-locked" else [reference]}
    if defect == "no-revision":
        lock["requires"] = ["sdk/1.2.3"]
    archive = archive_fixture(tmp_path, () if defect == "not-in-archive" else ("sdk",))
    settings = settings_fixture(tmp_path, lock, archive=archive)
    with pytest.raises(AshibaError) as caught:
        preparation._export_recipes(settings, conan)
    assert "sdk" in caught.value.reason
    assert caught.value.next_action
    assert not conan.recipe_cached(reference)


@pytest.mark.req("SP-ASHIBA-008")
def test_no_recipe_declaration_leaves_archive_preparation_empty(tmp_path, conan):
    """Consumers that declare no recipe archive need no recipe export."""
    settings = settings_fixture(tmp_path, {})
    assert preparation._export_recipes(settings, conan) == ()
    assert not settings.output.exists()


def template_conan(root):
    """Check the pinned CLI for a template directory's own Conan home."""
    return checked_conan(
        "2.34.0",
        root / "out",
        environ={**os.environ, "CONAN_HOME": str(root / "home")},
    )


def copy_template(template, tmp_path):
    """Give one test a private copy of a prepared project and its Conan home.

    Reuse the environment checked by the real CLI when creating the template.
    The cache stores package folders relative to the cache, so only the home
    needs to change when copying the project to a test's directory.
    """
    root, environment = template
    shutil.copytree(root, tmp_path, symlinks=True, dirs_exist_ok=True)
    env = {**environment, "CONAN_HOME": str(tmp_path / "home")}
    return env


@pytest.fixture(scope="session")
def native_project_template(tmp_path_factory, run_conan, write_profile):
    """Create tiny real Conan packages, profiles and a locked consumer graph once."""
    root = tmp_path_factory.mktemp("native-project")
    conan = template_conan(root)
    profile = root / "profile"
    write_profile(
        profile,
        settings={"compiler.cppstd": "17", "build_type": "Release"},
        extra="[conf]\ntools.build:jobs=1\n",
    )
    env = dict(conan.environment)
    for name in ("cmake", "ninja", "dependency"):
        folder = root / name
        folder.mkdir()
        # Builds append to "built" beside the Conan home that runs them, so each
        # test's copy of this cache records its builds in its own directory.
        (folder / "conanfile.py").write_text(
            "from conan import ConanFile\nfrom conan.tools.files import save\n"
            "import os\nclass Package(ConanFile):\n"
            f"    name = {name!r}\n    version = '1.0'\n"
            "    settings = 'os', 'arch', 'compiler', 'build_type'\n"
            "    package_type = 'application'\n"
            "    options = {'variant': ['a', 'b', 'compatible']}\n"
            "    default_options = {'variant': 'a'}\n"
            "    def compatibility(self):\n"
            "        if self.options.variant == 'compatible':\n"
            "            return [{'options': [('variant', 'a')]}]\n"
            "    def build(self):\n"
            "        home = os.environ['CONAN_HOME']\n"
            "        built = os.path.join(os.path.dirname(home), 'built')\n"
            "        with open(built, 'a') as log:\n"
            "            log.write(self.name + '\\n')\n"
            "        assert not os.environ.get('GIT_DIR')\n"
            "        assert not os.environ.get('GH_TOKEN')\n"
            "    def package(self):\n"
            "        save(self, os.path.join(self.package_folder, 'value'),\n"
            "             str(self.options.variant))\n"
            "    def package_info(self):\n"
            f"        self.buildenv_info.define('ASHIBA_FIXTURE_{name.upper()}',\n"
            "                                  'from-conan')\n"
        )
        if name == "dependency":
            conan.export_recipe(folder, name + "/1.0#" + "0" * 32)
        else:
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
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
    consumer = root / "conanfile.py"
    consumer.write_text(
        "from conan import ConanFile\nclass Consumer(ConanFile):\n"
        "    settings = 'os', 'arch', 'compiler', 'build_type'\n"
        "    requires = 'dependency/1.0'\n"
        "    tool_requires = 'cmake/1.0', 'ninja/1.0'\n"
        "    generators = 'CMakeToolchain', 'VirtualBuildEnv'\n"
    )
    lock = root / "conan.lock"
    run_conan(
        [
            conan.executable,
            "lock",
            "create",
            str(consumer),
            "-pr:h",
            str(profile),
            "-pr:b",
            str(profile),
            "--no-remote",
            "--lockfile-out",
            str(lock),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    config = root / "ashiba.toml"
    config.write_text(
        'conan-version = "2.34.0"\nconsumer = "conanfile.py"\n'
        'lockfile = "conan.lock"\nhost-profile = "./profile"\n'
        'build-profile = "./profile"\noutput = "out"\n'
    )
    return root, conan.environment


@pytest.fixture
def native_project(native_project_template, tmp_path):
    """Copy the tiny packages, profiles and locked consumer graph for one test."""
    env = copy_template(native_project_template, tmp_path)
    return load_settings(tmp_path, environ={}), env


def observe_processes(monkeypatch):
    """Retain only argv and selected nonsecret facts from external operations."""
    real_run = subprocess.run
    calls = []

    def run(command, **kwargs):
        calls.append(list(command) if not isinstance(command, str) else command)
        return real_run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    return calls


@pytest.fixture
def conan_home_settings(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return replace(
        settings_fixture(tmp_path, {"requires": []}),
        conan_home=tmp_path / "Home",
        mode="offline",
        stage="recipes",
    )


@pytest.fixture(params=["check", "recipes", "extract"])
def conan_home_operation(request, conan_home_settings, tmp_path):
    settings = replace(conan_home_settings, conan_home=None)
    if request.param == "check":
        return lambda environment: preparation.check_conan_home(
            settings, environ=environment
        )
    if request.param == "recipes":
        return lambda environment: (
            preparation.prepare(settings, environ=environment).conan_home
        )
    archive = archive_fixture(tmp_path)
    checksum = hashlib.sha256(archive.read_bytes()).hexdigest()
    return lambda environment: preparation.extract_recipe_archive(
        archive,
        checksum,
        tmp_path / "caller output" / "extracted",
        conan_version=settings.conan_version,
        environ=environment,
    )


@pytest.fixture
def conan_home_arguments(monkeypatch):
    """Observe the home passed to real Conan processes without retaining secrets."""
    homes = []
    real_run = subprocess.run

    def run(command, **kwargs):
        if not isinstance(command, str) and Path(command[0]).stem == "conan":
            homes.append(kwargs["env"]["CONAN_HOME"])
        return real_run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    return homes


def conan_reported_storage(run_conan, environment):
    report = run_conan(
        ["conan", "config", "show", "core.cache:storage_path", "--format=json"],
        env=environment,
        capture_output=True,
        text=True,
        check=True,
    )
    return Path(json.loads(report.stdout)["core.cache:storage_path"]).resolve()


@pytest.mark.req("SP-ASHIBA-051")
@pytest.mark.req("SP-ASHIBA-058")
@pytest.mark.req("SP-ASHIBA-062")
@pytest.mark.parametrize("tilde", [False, True], ids=["absolute", "tilde"])
def test_conan_home_keeps_the_trailing_separator_and_package_storage(
    conan_home_operation, conan_home_arguments, tmp_path, run_conan, tilde
):
    """Home lookup, preparation and extraction open the same cache as direct Conan."""
    home = tmp_path / "recipe cache"
    home.mkdir()
    (home / "global.conf").write_text(
        "core.cache:storage_path={{ conan_home_folder }}-packages\n", encoding="utf-8"
    )
    expanded = f"{home}{os.sep}"
    environment = {
        **os.environ,
        "HOME": str(tmp_path),
        "USERPROFILE": str(tmp_path),
        "CONAN_HOME": f"~{os.sep}{home.name}{os.sep}" if tilde else expanded,
    }

    conan_home_operation(environment)

    assert conan_home_arguments and set(conan_home_arguments) == {expanded}
    storage = home / "-packages"
    assert (storage / "cache.sqlite3").is_file()
    assert conan_reported_storage(run_conan, environment) == storage.resolve()


@pytest.mark.req("SP-ASHIBA-062")
@pytest.mark.parametrize(
    ("source", "suffix", "explicit_storage"),
    [
        pytest.param(
            "environment",
            "/",
            False,
            id="implicit-storage",
            marks=pytest.mark.req("SP-ASHIBA-051"),
        ),
        pytest.param(
            "environment",
            "/",
            True,
            id="explicit-storage",
            marks=pytest.mark.req("SP-ASHIBA-043"),
        ),
        pytest.param(
            "environment",
            "",
            False,
            id="no-separator",
            marks=pytest.mark.req("SP-ASHIBA-051"),
        ),
        pytest.param(
            "file", "/", False, id="file", marks=pytest.mark.req("SP-ASHIBA-051")
        ),
        pytest.param(
            "override",
            os.sep * 2,
            False,
            id="override",
            marks=pytest.mark.req("SP-ASHIBA-051"),
        ),
    ],
)
def test_configured_conan_home_preserves_template_storage(
    tmp_path,
    monkeypatch,
    conan_home_arguments,
    run_conan,
    source,
    suffix,
    explicit_storage,
):
    """A configured Conan home uses the same package storage as direct Conan."""
    project = tmp_path / "project"
    project.mkdir()
    settings_fixture(project, {"requires": []})
    monkeypatch.chdir(tmp_path)
    home = project / "recipe cache"
    home.mkdir()
    configuration = home / "global.conf"
    template = b'core.cache:storage_path={{ os.getenv("CONAN_HOME") }}p\n'
    configuration.write_bytes(template)
    expected_home = f"{home}{suffix}"
    storage = home / "p" if suffix else home.with_name(f"{home.name}p")
    environment = {
        name: os.environ[name]
        for name in ("PATH", "SYSTEMROOT", "WINDIR")
        if name in os.environ
    }
    environment["CONAN_HOME"] = str(tmp_path / "other home")
    overrides = {"mode": "offline", "stage": "recipes"}
    if source == "environment":
        environment["ASHIBA_CONAN_HOME"] = expected_home
    elif source == "file":
        with (project / "ashiba.toml").open("a", encoding="utf-8") as stream:
            stream.write(f"conan-home = {json.dumps(home.name + suffix)}\n")
    else:
        overrides["conan-home"] = home.name + suffix
    if explicit_storage:
        environment["ASHIBA_PACKAGE_STORAGE"] = str(storage)

    settings = load_settings(project, overrides=overrides, environ=environment)
    result = preparation.prepare(settings, environ=environment)

    assert configuration.read_bytes() == template
    assert result.package_storage == storage.resolve()
    assert (storage / "cache.sqlite3").is_file()
    assert result.conan_home == home
    assert conan_home_arguments and set(conan_home_arguments) == {expected_home}
    assert (
        conan_reported_storage(run_conan, {**environment, "CONAN_HOME": expected_home})
        == result.package_storage
    )


@pytest.mark.req("SP-ASHIBA-051")
@pytest.mark.req("SP-ASHIBA-062")
@pytest.mark.parametrize("source", ["conan-home", "ASHIBA_CONAN_HOME"])
def test_configured_conan_home_keeps_the_symlink_and_package_storage(
    conan_home_settings, conan_home_arguments, tmp_path, run_conan, source
):
    """The settings keep the symlink, and Conan runs only with a verifiable target."""
    target = conan_home_settings.conan_home
    target.mkdir()
    (target / "global.conf").write_text(
        "core.cache:storage_path={{ conan_home_folder }}-packages\n", encoding="utf-8"
    )
    alias = tmp_path / "cache alias"
    alias.symlink_to(target, target_is_directory=True)
    environment = {**os.environ, "CONAN_HOME": str(tmp_path / "lower priority home")}
    if source == "conan-home":
        configuration = tmp_path / "ashiba.toml"
        with configuration.open("a", encoding="utf-8") as stream:
            stream.write(f"conan-home = {json.dumps(alias.name)}\n")
    else:
        environment[source] = str(alias)
    settings = load_settings(tmp_path, environ=environment)
    settings = replace(settings, mode="offline", stage="recipes")

    verified = preparation.check_conan_home(settings, environ=environment)
    result = preparation.prepare(settings, environ=environment)

    assert conan_home_arguments and set(conan_home_arguments) == {str(alias)}
    assert verified == result.conan_home == alias
    storage = tmp_path / "cache alias-packages"
    assert (storage / "cache.sqlite3").is_file()
    assert result.package_storage == storage.resolve()
    assert result.package_storage == conan_reported_storage(
        run_conan, {**environment, "CONAN_HOME": str(alias)}
    )

    conan_home_arguments.clear()
    alias.unlink()
    invalid_target = tmp_path / "cache\ufffdname"
    alias.symlink_to(invalid_target, target_is_directory=True)

    with pytest.raises(AshibaError, match="cannot verify the Conan home"):
        preparation.check_conan_home(settings, environ=environment)

    assert conan_home_arguments == []
    assert not invalid_target.exists()


@pytest.mark.req("SP-ASHIBA-058")
def test_conan_home_tilde_uses_the_child_environments_user_home(
    conan_home_operation, tmp_path
):
    """The home check, recipe preparation and extraction honor the caller's HOME."""
    user_home = tmp_path / "user profile"
    user_home.mkdir()
    expected = user_home / "recipe cache"
    environment = {
        **os.environ,
        "HOME": str(user_home),
        "USERPROFILE": str(user_home),
        "CONAN_HOME": "~/recipe cache",
    }

    conan_home_operation(environment)

    assert (expected / "global.conf").is_file()
    assert not (tmp_path / "~").exists()


@pytest.mark.req("SP-ASHIBA-058")
@pytest.mark.parametrize(
    "value",
    ["relative-home", "", "~/recipe cache"],
    ids=["relative", "empty", "relative-user-home"],
)
def test_invalid_conan_home_stops_before_starting_conan(
    conan_home_operation, tmp_path, monkeypatch, value
):
    """The wrapper entry points reject relative and empty paths before launch."""
    calls = observe_processes(monkeypatch)
    before = set(tmp_path.iterdir())
    environment = {
        **os.environ,
        "CONAN_HOME": value,
        "HOME": "relative-user-home",
        "USERPROFILE": "relative-user-home",
    }

    with pytest.raises(AshibaError) as caught:
        conan_home_operation(environment)

    assert calls == []
    assert "CONAN_HOME" in str(caught.value)
    assert "absolute path" in caught.value.next_action
    assert "~" in caught.value.next_action
    assert set(tmp_path.iterdir()) == before


@pytest.mark.req("SP-ASHIBA-055")
@pytest.mark.req("SP-ASHIBA-058")
@pytest.mark.parametrize(
    "name",
    [
        pytest.param("cache\nname", id="line-feed"),
        pytest.param("cache\ufffdname", id="replacement"),
        pytest.param(
            "cache\udcffname",
            id="non-utf8-byte",
            marks=pytest.mark.skipif(
                os.name == "nt", reason="Windows does not use POSIX byte filenames"
            ),
        ),
    ],
)
def test_unverifiable_environment_home_stops_before_conan_can_create_it(
    conan_home_operation, tmp_path, monkeypatch, name
):
    """Conan cannot report these CONAN_HOME values as a single UTF-8 line."""
    home = tmp_path / name
    calls = observe_processes(monkeypatch)

    with pytest.raises(AshibaError) as caught:
        conan_home_operation({**os.environ, "CONAN_HOME": str(home)})

    assert calls == []
    assert home not in tmp_path.iterdir()
    assert "CONAN_HOME" in caught.value.reason
    assert "CONAN_HOME" in caught.value.next_action
    assert "UTF-8" in caught.value.next_action


@pytest.mark.req("SP-ASHIBA-055")
@pytest.mark.req("SP-ASHIBA-058")
@pytest.mark.parametrize(
    "operation", [preparation.check_conan_home, preparation.prepare]
)
@pytest.mark.parametrize(
    ("source", "name"),
    [
        pytest.param("output", "out\rname", id="carriage-return"),
        pytest.param("conan-home", "cache\0name", id="nul"),
        pytest.param(
            "ASHIBA_CONAN_HOME",
            os.fsdecode("cache\ufffdname".encode("utf-8")),
            id="ashiba-env",
        ),
    ],
)
def test_unverifiable_home_stops_before_conan_can_create_it(
    conan_home_settings, tmp_path, monkeypatch, operation, source, name
):
    """The caller can fix the selected setting before the version check runs."""
    path = tmp_path / name
    environment = dict(os.environ)
    environment.pop("CONAN_HOME", None)
    if source == "output":
        settings = replace(conan_home_settings, conan_home=None, output=path)
    elif source == "conan-home":
        settings = replace(conan_home_settings, conan_home=path)
    else:
        environment[source] = str(path)
        settings = load_settings(tmp_path, environ=environment)
    calls = observe_processes(monkeypatch)

    with pytest.raises(AshibaError) as caught:
        operation(settings, environ=environment)

    assert calls == []
    assert not (path / "home" if source == "output" else path).exists()
    assert source in caught.value.reason
    assert source in caught.value.next_action
    assert "UTF-8" in caught.value.next_action


@pytest.mark.req("SP-ASHIBA-055")
@pytest.mark.req("SP-ASHIBA-058")
def test_unverifiable_output_home_symlink_identifies_the_output_setting(
    conan_home_settings, tmp_path, monkeypatch
):
    """The resolved output home still comes from output, even through a link."""
    settings = replace(conan_home_settings, conan_home=None)
    settings.output.mkdir()
    target = tmp_path / os.fsdecode("cache\ufffdname".encode("utf-8"))
    (settings.output / "home").symlink_to(target, target_is_directory=True)
    monkeypatch.delenv("CONAN_HOME", raising=False)
    calls = observe_processes(monkeypatch)

    with pytest.raises(AshibaError) as caught:
        preparation.check_conan_home(settings)

    assert calls == []
    assert not target.exists()
    assert "output" in caught.value.next_action


@pytest.mark.req("SP-ASHIBA-055")
@pytest.mark.req("SP-ASHIBA-058")
@pytest.mark.req("SP-ASHIBA-007")
@pytest.mark.parametrize("operation", ["prepare", "check_conan_home"])
@pytest.mark.parametrize("source", ["explicit", "unwritable-user-home"])
def test_conanrc_mismatch_leaves_the_selected_home_absent(
    conan_home_settings, tmp_path, monkeypatch, operation, source
):
    """An override leaves the selected home absent, and removing it allows setup."""
    settings = replace(conan_home_settings, conan_home=None)
    user_home = tmp_path / "unwritable"
    user_home.mkdir()
    real_access = os.access

    def access(path, mode, *args, **kwargs):
        if Path(path) == user_home and mode == os.W_OK:
            return False
        return real_access(path, mode, *args, **kwargs)

    monkeypatch.setattr(os, "access", access)
    environment = {**os.environ, "HOME": str(user_home), "USERPROFILE": str(user_home)}
    environment.pop("CONAN_HOME", None)
    chosen = tmp_path / "selected home"
    if source == "explicit":
        environment["CONAN_HOME"] = str(chosen)
    else:
        chosen = settings.output / "home"
    actual = tmp_path / "effective home"
    caller = tmp_path / "checkout" / "caller"
    caller.mkdir(parents=True)
    (caller.parent / ".conanrc").write_text(
        f"conan_home={actual.as_posix()}\n", encoding="utf-8"
    )
    monkeypatch.chdir(caller)
    calls = observe_processes(monkeypatch)
    invoke = getattr(preparation, operation)

    with pytest.raises(AshibaError) as caught:
        invoke(settings, environ=environment)

    assert caught.value.operation == "check Conan home"
    assert str(chosen) in caught.value.reason and str(actual) in caught.value.reason
    assert ".conanrc" in caught.value.next_action
    assert [call[1:] for call in calls] == [["--version"], ["config", "home"]]
    assert not chosen.exists()
    assert list(user_home.iterdir()) == []

    monkeypatch.chdir(tmp_path)
    result = invoke(settings, environ=environment)
    verified = result.conan_home if operation == "prepare" else result
    assert verified.samefile(chosen)
    assert list(user_home.iterdir()) == []


@pytest.mark.req("SP-ASHIBA-055")
@pytest.mark.req("SP-ASHIBA-056")
@pytest.mark.parametrize("operation", ["prepare", "check_conan_home"])
def test_distinct_homes_are_rejected_when_path_comparison_ignores_case(
    conan_home_settings, tmp_path, monkeypatch, operation
):
    """Windows path spelling can compare equal for distinct cache directories."""
    chosen = conan_home_settings.conan_home
    chosen.mkdir()
    actual = tmp_path / "home"
    if actual.exists():
        # A case-insensitive filesystem needs separate parents for both entries.
        actual = tmp_path / "effective" / "home"
    actual.mkdir(parents=True)
    assert not actual.samefile(chosen)
    chosen, actual = chosen.resolve(), actual.resolve()
    (tmp_path / ".conanrc").write_text(
        f"conan_home={actual.as_posix()}\n", encoding="utf-8"
    )
    calls = observe_processes(monkeypatch)
    real_eq = Path.__eq__
    paths = {str(chosen), str(actual)}

    def case_insensitive_eq(left, right):
        if isinstance(right, Path) and {str(left), str(right)} == paths:
            return PureWindowsPath(left.name) == PureWindowsPath(right.name)
        return real_eq(left, right)

    with monkeypatch.context() as windows_paths:
        windows_paths.setattr(Path, "__eq__", case_insensitive_eq)
        assert actual == chosen
        with pytest.raises(AshibaError) as caught:
            getattr(preparation, operation)(conan_home_settings)

    assert caught.value.operation == "check Conan home"
    assert str(chosen) in caught.value.reason
    assert str(actual) in caught.value.reason
    assert [call[1:] for call in calls] == [["--version"], ["config", "home"]]
    assert not conan_home_settings.output.exists()


@pytest.mark.req("SP-ASHIBA-055")
@pytest.mark.req("SP-ASHIBA-056")
def test_conan_home_check_accepts_a_symlink_to_the_selected_directory(
    conan_home_settings, tmp_path
):
    """A .conanrc alias still identifies the directory used for preparation."""
    chosen = conan_home_settings.conan_home
    chosen.mkdir()
    alias = tmp_path / "cache alias"
    alias.symlink_to(chosen, target_is_directory=True)
    (tmp_path / ".conanrc").write_text(
        f"conan_home={alias.as_posix()}\n", encoding="utf-8"
    )

    assert preparation.check_conan_home(conan_home_settings) == chosen.resolve()
    assert preparation.prepare(conan_home_settings).conan_home == chosen.resolve()


@pytest.mark.req("SP-ASHIBA-055")
@pytest.mark.req("SP-ASHIBA-056")
@pytest.mark.parametrize("operation", ["prepare", "check_conan_home"])
def test_conan_home_check_stops_if_the_directory_disappears_after_the_probe(
    conan_home_settings, tmp_path, monkeypatch, operation
):
    """A successful probe cannot verify a home that has since disappeared."""
    chosen = conan_home_settings.conan_home
    real_run = subprocess.run
    calls = []

    def run(command, **kwargs):
        calls.append(command[1:])
        result = real_run(command, **kwargs)
        if command[1:] == ["config", "home"]:
            assert result.returncode == 0
            chosen.rename(tmp_path / "moved home")
        return result

    monkeypatch.setattr(subprocess, "run", run)

    with pytest.raises(AshibaError) as caught:
        getattr(preparation, operation)(conan_home_settings)

    assert caught.value.operation == "check Conan home"
    assert "could not verify" in caught.value.reason
    assert str(chosen) in caught.value.reason
    assert ".conanrc" in caught.value.next_action
    assert calls == [["--version"], ["config", "home"]]
    assert not conan_home_settings.output.exists()


@pytest.mark.req("SP-ASHIBA-033")
@pytest.mark.req("SP-ASHIBA-043")
@pytest.mark.req("SP-ASHIBA-051")
@pytest.mark.req("SP-ASHIBA-055")
@pytest.mark.parametrize("stage", ["recipes", "fetch", "install", "all"])
@pytest.mark.parametrize("rc_location", ["cwd", "parent"])
def test_each_stage_checks_conans_home_before_configuring_cache(
    native_project, tmp_path, monkeypatch, stage, rc_location
):
    """A stage returns matching paths and stops before any work on a mismatch."""
    settings, env = native_project
    actual = Path(env["CONAN_HOME"])
    chosen = tmp_path / "different home"
    chosen.mkdir()
    (chosen / "global.conf").write_text("# selected configuration\n", encoding="utf-8")
    storage = actual / "p"
    configurations = [home / "global.conf" for home in (chosen, actual)]
    for conf in configurations:
        os.utime(conf, ns=(1_600_000_000_000_000_000,) * 2)
    before = [(conf.read_bytes(), conf.stat().st_mtime_ns) for conf in configurations]
    cwd = tmp_path / "Conan working directory"
    cwd.mkdir()
    conanrc = (cwd if rc_location == "cwd" else tmp_path) / ".conanrc"
    conanrc.write_text(f"conan_home={actual.as_posix()}\n", encoding="utf-8")
    monkeypatch.chdir(cwd)
    calls = observe_processes(monkeypatch)
    settings = replace(settings, stage=stage, package_storage=storage)

    with pytest.raises(AshibaError) as caught:
        preparation.prepare(replace(settings, conan_home=chosen), environ=env)

    assert caught.value.operation == "check Conan home"
    assert str(chosen) in caught.value.reason
    assert str(actual) in caught.value.reason
    assert all(
        name in caught.value.next_action
        for name in ("conan-home", "ASHIBA_CONAN_HOME", "CONAN_HOME", ".conanrc")
    )
    assert [call[1:] for call in calls] == [["--version"], ["config", "home"]]
    assert not settings.output.exists()
    assert [
        (conf.read_bytes(), conf.stat().st_mtime_ns) for conf in configurations
    ] == before

    result = preparation.prepare(settings, environ=env)

    assert result.conan_home == actual
    assert result.package_storage == storage
    assert [
        (conf.read_bytes(), conf.stat().st_mtime_ns) for conf in configurations
    ] == before


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.req("SP-ASHIBA-033")
@pytest.mark.req("SP-ASHIBA-043")
def test_sequential_outputs_share_default_storage_without_rewriting_configuration(
    native_project, tmp_path
):
    """Two outputs reuse one home's binary without adding a storage setting."""
    settings, env = native_project
    home = Path(env["CONAN_HOME"])
    conf = home / "global.conf"
    assert "core.cache:storage_path=" not in conf.read_text()
    os.utime(conf, ns=(1_600_000_000_000_000_000,) * 2)
    before = conf.read_bytes(), conf.stat().st_mtime_ns
    for output, binary in (("first", "Build"), ("second", "Cache")):
        result = preparation.prepare(
            replace(settings, output=tmp_path / output), environ=env
        )
        assert (conf.read_bytes(), conf.stat().st_mtime_ns) == before
        assert result.package_storage == home / "p"
        nodes = json.loads(result.install_graph.read_text())["graph"]["nodes"].values()
        (dependency,) = [n for n in nodes if n.get("name") == "dependency"]
        assert dependency["binary"] == binary
        assert Path(dependency["package_folder"]).is_relative_to(result.package_storage)


@pytest.mark.req("SP-ASHIBA-051")
@pytest.mark.parametrize("home_source", ["setting", "environment"])
@pytest.mark.parametrize("configured_storage", [False, True], ids=["default", "custom"])
@pytest.mark.parametrize("fails", [False, True], ids=["success", "failure"])
def test_selected_home_keeps_effective_storage_configuration(
    native_project, tmp_path, home_source, configured_storage, fails
):
    """Preserve the selected home's storage settings on success and failure."""
    settings, env = native_project
    home = Path(env["CONAN_HOME"])
    conf = home / "global.conf"
    storage = home / "p"
    if configured_storage:
        storage = tmp_path / "existing packages"
        (home / "p").rename(storage)
        conf.write_text(f"core.cache:storage_path={storage}\n", encoding="utf-8")
    os.utime(conf, ns=(1_600_000_000_000_000_000,) * 2)
    before = conf.read_bytes(), conf.stat().st_mtime_ns
    if home_source == "setting":
        settings = load_settings(
            tmp_path, overrides={"conan-home": str(home)}, environ={}
        )
        del env["CONAN_HOME"]

    if fails:
        with pytest.raises(AshibaError) as caught:
            preparation.prepare(replace(settings, mode="offline"), environ=env)
        assert caught.value.operation == "install dependencies"
    else:
        result = preparation.prepare(replace(settings, stage="recipes"), environ=env)
        assert result.conan_home == home
        assert result.package_storage == storage
    assert (conf.read_bytes(), conf.stat().st_mtime_ns) == before


@pytest.mark.req("SP-ASHIBA-051")
@pytest.mark.req("SP-ASHIBA-012")
def test_overridden_explicit_storage_stops_before_dependency_retrieval(
    native_project, tmp_path, monkeypatch
):
    """An overriding user setting stops preparation and points to the correction."""
    settings, env = native_project
    home = Path(env["CONAN_HOME"])
    effective = tmp_path / "user packages"
    (home / "p").rename(effective)
    override = home / "global_user.conf"
    override.write_text(f"core.cache:storage_path={effective}\n", encoding="utf-8")
    calls = observe_processes(monkeypatch)
    requested = tmp_path / "requested packages"

    with pytest.raises(AshibaError) as caught:
        preparation.prepare(replace(settings, package_storage=requested), environ=env)

    assert "storage" in caught.value.operation
    assert str(override) in caught.value.next_action
    assert "core.cache:storage_path" in caught.value.next_action
    assert "correct" in caught.value.next_action
    assert "another Conan home" in caught.value.next_action
    assert f"core.cache:storage_path={requested}" in (home / "global.conf").read_text(
        encoding="utf-8"
    )
    assert not any(
        Path(call[0]).stem == "gh" or call[1:2] in (["export"], ["graph"], ["install"])
        for call in calls
    )


@pytest.mark.req("SP-ASHIBA-014")
def test_omitting_home_and_storage_uses_output_directories(native_project):
    """Preparation provides its own home and package storage under its output."""
    settings, env = native_project
    del env["CONAN_HOME"]
    result = preparation.prepare(replace(settings, stage="recipes"), environ=env)
    assert result.conan_home == settings.output / "home"
    assert result.package_storage == settings.output / "packages"
    assert f"core.cache:storage_path={result.package_storage}" in (
        result.conan_home / "global.conf"
    ).read_text(encoding="utf-8")


@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.req("SP-ASHIBA-033")
@pytest.mark.req("SP-ASHIBA-043")
@pytest.mark.parametrize("default_storage", [False, True])
def test_different_storage_is_selected_once_then_reused_without_rewriting(
    native_project, tmp_path, default_storage
):
    """A different existing setting is replaced, including when selecting home/p."""
    settings, env = native_project
    home = Path(env["CONAN_HOME"])
    storage = home / "p" if default_storage else tmp_path / "selected packages"
    if not default_storage:
        (home / "p").rename(storage)
    conf = home / "global.conf"
    conf.write_text(f"core.cache:storage_path={tmp_path / 'previous packages'}\n")
    os.utime(conf, ns=(1_600_000_000_000_000_000,) * 2)
    previous = conf.read_bytes(), conf.stat().st_mtime_ns
    settings = replace(settings, package_storage=storage)
    first = preparation.prepare(settings, environ=env)
    selected = conf.read_bytes(), conf.stat().st_mtime_ns
    assert selected != previous
    second = preparation.prepare(
        replace(settings, output=tmp_path / "later output"), environ=env
    )
    assert (conf.read_bytes(), conf.stat().st_mtime_ns) == selected
    for result, binary in ((first, "Build"), (second, "Cache")):
        assert result.package_storage == storage
        nodes = json.loads(result.install_graph.read_text())["graph"]["nodes"].values()
        (dependency,) = [n for n in nodes if n.get("name") == "dependency"]
        assert dependency["binary"] == binary
        assert Path(dependency["package_folder"]).is_relative_to(result.package_storage)


@pytest.mark.req("SP-ASHIBA-038")
@pytest.mark.parametrize("stage", ["recipes", "fetch", "toolchain"])
def test_preparation_without_install_returns_no_graph_or_built_packages(
    native_project, stage
):
    """Stages that skip installation return no install record and an empty list."""
    settings, env = native_project
    result = preparation.prepare(
        replace(settings, stage="all" if stage == "toolchain" else stage),
        environ=env,
        toolchain=settings.output / "supplied.cmake" if stage == "toolchain" else None,
    )
    assert result.install_graph is None
    assert result.built_packages == ()
    assert not (settings.output / "install-graph.json").exists()


@pytest.mark.req("SP-ASHIBA-009")
@pytest.mark.req("SP-ASHIBA-011")
@pytest.mark.req("SP-ASHIBA-013")
@pytest.mark.req("SP-ASHIBA-015")
def test_prepare_installs_once_and_returns_complete_generated_environment(
    native_project, tmp_path, monkeypatch
):
    """Real preparation builds missing dependencies and returns Conan tool variables."""
    settings, env = native_project
    # Preserve the populated fixture cache and its normal package location.
    settings = replace(settings, package_storage=Path(env["CONAN_HOME"]) / "p")
    env.update(GH_TOKEN="fixture-token", GIT_DIR=str(tmp_path / "foreign-git"))
    before, process_before = dict(env), dict(os.environ)
    calls = observe_processes(monkeypatch)
    result = preparation.prepare(settings, environ=env)
    installs = [c for c in calls if isinstance(c, list) and c[1:2] == ["install"]]
    assert len(installs) == 1
    assert result.toolchain.is_file()
    assert result.output == settings.output
    assert result.environment["ASHIBA_FIXTURE_CMAKE"] == "from-conan"
    assert result.environment["ASHIBA_FIXTURE_NINJA"] == "from-conan"
    assert "GH_TOKEN" not in result.environment
    assert "GIT_DIR" not in result.environment
    assert env == before and dict(os.environ) == process_before
    assert "--lockfile-partial" not in installs[0]
    assert not any(a.startswith("--tool-requires") for a in installs[0])


@pytest.mark.req("SP-ASHIBA-011")
@pytest.mark.req("SP-ASHIBA-046")
@pytest.mark.parametrize("stage", ["recipes", "fetch", "install"])
def test_python_added_for_windows_conan_is_absent_from_the_returned_environment(
    native_project, tmp_path, monkeypatch, stage, python_command
):
    """The PATH entry for Conan's children on Windows does not reach later builds."""
    settings, env = native_project
    settings = replace(
        settings, stage=stage, package_storage=Path(env["CONAN_HOME"]) / "p"
    )
    python = str(tmp_path / "running python")
    executable = sys.executable
    command = python_command(
        Path(python),
        "python",
        "import subprocess, sys\n"
        f"sys.exit(subprocess.run([{executable!r}, *sys.argv[1:]]).returncode)\n",
    )
    monkeypatch.setattr(sys, "executable", str(command))
    launched = []

    def windows_conan(version, output, **kwargs):
        conan = checked_conan(version, output, **kwargs)
        if os.name != "nt":
            # On POSIX, supply the same boundary result as checked_conan on Windows.
            path = os.pathsep.join([python, conan.environment["PATH"]])
            conan = replace(conan, environment={**conan.environment, "PATH": path})
        launched.append(conan.environment["PATH"])
        return conan

    monkeypatch.setattr(preparation, "checked_conan", windows_conan)
    result = preparation.prepare(settings, environ=env)
    assert launched == [os.pathsep.join([python, env["PATH"]])]
    path = result.environment["PATH"]
    assert python not in path.split(os.pathsep)
    assert path.endswith(env["PATH"])
    assert result.environment["CONAN_HOME"] == env["CONAN_HOME"]


@pytest.mark.req("SP-ASHIBA-009")
@pytest.mark.req("SP-ASHIBA-012")
def test_offline_missing_binary_explains_preparation_without_remote_access(
    native_project, monkeypatch
):
    """An offline cache miss stops with a preparation command and no authentication."""
    settings, env = native_project
    settings = replace(
        settings,
        mode="offline",
        package_storage=Path(env["CONAN_HOME"]) / "p",
        remotes=("unconfigured-offline-remote",),
    )
    calls = observe_processes(monkeypatch)
    with pytest.raises(AshibaError) as caught:
        preparation.prepare(settings, environ=env)
    assert "ashiba" in caught.value.next_action
    assert "prepare" in caught.value.next_action
    assert not any(c[0] == "gh" or c[1:2] == ["remote"] for c in calls)
    (install,) = [c for c in calls if c[1:2] == ["install"]]
    assert "--no-remote" in install and "--build=never" in install
    assert not any(a.startswith("--remote") for a in install)


@pytest.mark.req("SP-ASHIBA-033")
def test_recipe_stage_stops_before_graph_restore_and_install(
    native_project, monkeypatch
):
    """The recipe stage returns its cache locations without binary or build work."""
    settings, env = native_project
    calls = observe_processes(monkeypatch)
    result = preparation.prepare(
        replace(settings, stage="recipes", remotes=("unconfigured[remote]",)),
        environ=env,
    )
    assert result.toolchain is None
    assert result.conan_home == Path(env["CONAN_HOME"])
    assert not any(c[1:2] in (["graph"], ["install"], ["remote"]) for c in calls)


@pytest.mark.req("SP-ASHIBA-013")
@pytest.mark.req("SP-ASHIBA-058")
@pytest.mark.parametrize(
    "value", [None, "", "relative-home"], ids=["valid", "empty", "relative"]
)
def test_supplied_toolchain_is_returned_without_starting_conan(
    native_project, monkeypatch, value
):
    """An embedding caller's toolchain bypasses dependency preparation entirely."""
    settings, env = native_project
    toolchain = settings.config_file.parent / "supplied toolchain.cmake"
    toolchain.write_text("# supplied\n")
    env["PATH"] = ""
    if value is not None:
        env["CONAN_HOME"] = value
    calls = observe_processes(monkeypatch)
    result = preparation.prepare(settings, environ=env, toolchain=toolchain)
    assert result.toolchain == toolchain
    if value is None:
        assert result.conan_home == Path(env["CONAN_HOME"])
        assert result.package_storage == (result.conan_home / "p").resolve()
    else:
        assert result.conan_home == (settings.output / "home").resolve()
        assert result.package_storage == (settings.output / "packages").resolve()
    assert not calls


@pytest.mark.req("SP-ASHIBA-009")
@pytest.mark.req("SP-ASHIBA-032")
@pytest.mark.parametrize("mode", ["development", "release"])
@pytest.mark.parametrize("tool", ["cmake", "ninja"])
def test_missing_tools_stop_before_install_instead_of_building_from_source(
    native_project, mode, tool, monkeypatch, run_conan
):
    """Missing CMake/Ninja binaries never fall back to a source build or host tool."""
    settings, env = native_project
    if mode == "release":
        baseline = settings.config_file.parent / "baseline.json"
        baseline.write_text('{"host": [], "build": []}')
        settings = replace(
            settings,
            stage="install",
            baseline=baseline,
            binaries=BinaryRestore(
                "example/dependencies", "binary-v1", "a" * 40, catalog_sha256="b" * 64
            ),
        )
    run_conan(
        ["conan", "remove", f"{tool}/1.0:*", "-c"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    calls = observe_processes(monkeypatch)
    with pytest.raises(AshibaError) as caught:
        preparation.prepare(
            replace(settings, mode=mode, package_storage=Path(env["CONAN_HOME"]) / "p"),
            environ=env,
        )
    assert tool in caught.value.reason
    assert caught.value.next_action
    assert not any(c[1:2] == ["install"] for c in calls)


@pytest.mark.req("SP-ASHIBA-009")
@pytest.mark.parametrize("mode", ["offline", "release"])
def test_remote_binary_choice_is_rejected_outside_development(native_project, mode):
    """A development-only binary source cannot weaken offline or release policy."""
    settings, env = native_project
    with pytest.raises(AshibaError, match="remote-binaries"):
        preparation.prepare(
            replace(settings, mode=mode, remote_binaries=True), environ=env
        )


@pytest.fixture(scope="session")
def binary_job_template(native_project_template, tmp_path_factory, run_conan):
    """Save the dependency binary from the native project to a local archive once."""
    root = tmp_path_factory.mktemp("binary-job")
    env = copy_template(native_project_template, root)
    source = root / "dependency"
    run_conan(
        [
            "conan",
            "create",
            str(source),
            "-pr:h",
            str(root / "profile"),
            "-pr:b",
            str(root / "profile"),
            "--no-remote",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    archive = root / "binary.tgz"
    # Conan writes pkglist.json directly in the temporary directory while saving.
    temporary = root / "conan-save"
    temporary.mkdir()
    run_conan(
        ["conan", "cache", "save", "dependency/1.0:*", "--file", str(archive)],
        env={**env, "TMPDIR": str(temporary)},
        capture_output=True,
        text=True,
        check=True,
    )
    run_conan(
        ["conan", "remove", "dependency/1.0:*", "-c"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return root, env


@pytest.fixture
def binary_job(binary_job_template, tmp_path, monkeypatch):
    """Replace authenticated retrieval; the fetched fixture uses real cache restore."""
    env = copy_template(binary_job_template, tmp_path)
    settings = load_settings(tmp_path, environ={})
    archive = tmp_path / "binary.tgz"
    baseline = tmp_path / "baseline.json"
    baseline.write_text('{"host": [], "build": []}')
    catalog = tmp_path / "catalog.json"
    catalog.write_text('{"schema": 1, "packages": []}')
    checksum = hashlib.sha256(catalog.read_bytes()).hexdigest()
    restored = tmp_path / "restore-started"
    settings = replace(
        settings,
        baseline=baseline,
        binaries=BinaryRestore(
            "example/dependencies", "binary-v1", "a" * 40, catalog_sha256=checksum
        ),
        package_storage=Path(env["CONAN_HOME"]) / "p",
        options={"dependency/*:variant": "a"},
        conf={"tools.build:skip_test": "True"},
    )
    token = "fixture-only-binary-token"
    env.update(GH_TOKEN=token, GIT_WORK_TREE="/foreign/git")
    state = {
        "failure": None,
        "calls": [],
        "credentials": [],
        "graphs": [],
        "installed_dependencies": [],
        "catalog": catalog,
        "restored": restored,
    }
    real_run = subprocess.run
    # Catalog selection belongs to the pinned tool. This fetched fixture verifies
    # a local catalog before restoring an actual Conan archive.
    script = (
        "import hashlib, json, os, subprocess, sys\n"
        "from pathlib import Path\n"
        "a = sys.argv\n"
        "expected = a[a.index('--catalog-sha256') + 1]\n"
        f"catalog = Path({str(catalog)!r})\n"
        "actual = hashlib.sha256(catalog.read_bytes()).hexdigest()\n"
        "if actual != expected:\n"
        "    sys.exit('Binary cache restore failed: catalog SHA-256 mismatch: '\n"
        "             f'expected {expected}, actual {actual}')\n"
        "assert 'GH_TOKEN' not in os.environ and 'GIT_WORK_TREE' not in os.environ\n"
        "home = a[a.index('--conan-home') + 1]\n"
        "assert os.environ['CONAN_HOME'] == home\n"
        "exe = a[a.index('--conan') + 1]\n"
        f"Path({str(restored)!r}).touch()\n"
        "subprocess.run([exe, 'cache', 'restore', "
        + repr(str(archive))
        + "], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "print(json.dumps({'schema': 1, 'restored': [{'context': 'host',\n"
        "'reference': 'dependency/1.0#fixture:pid#prev'}], 'misses': [{\n"
        "'context': 'host', 'reference': 'changed/2.0#r:pid',\n"
        "'reason': 'not_in_catalog'}]}))\n"
    )

    def run(command, **kwargs):
        state["calls"].append(list(command))
        if Path(command[0]).stem == "gh":
            if command[1:3] == ["auth", "token"]:
                assert kwargs["env"]["GH_TOKEN"] == token
                return subprocess.CompletedProcess(command, 0, token + "\n", "")
            assert command[1] == "api"
            assert "ref=" + "a" * 40 in command[-1]
            assert token not in repr(kwargs["env"])
            credential = Path(kwargs["env"]["GH_CONFIG_DIR"]) / "hosts.yml"
            assert token in credential.read_text()
            state["credentials"].append(credential)
            if state["failure"] == "download":
                return subprocess.CompletedProcess(command, 1, token, token)
            return subprocess.CompletedProcess(command, 0, script, "")
        if len(command) > 2 and command[2:3] == ["restore"]:
            assert token not in repr(kwargs["env"])
            state["graphs"].append(command[command.index("--") + 1 :])
            if state["failure"] in ("restore", "invalid-json"):
                return subprocess.CompletedProcess(
                    command,
                    int(state["failure"] == "restore"),
                    "not-json" if state["failure"] == "invalid-json" else token,
                    token,
                )
        if command[1:2] == ["install"]:
            assert not any(p.exists() for p in state["credentials"])
            assert token not in repr(kwargs["env"])
        result = real_run(command, **kwargs)
        if command[1:2] == ["install"] and result.returncode == 0:
            state["installed_dependencies"].extend(
                n["binary"]
                for n in json.loads(result.stdout)["graph"]["nodes"].values()
                if str(n.get("ref")).startswith("dependency/")
            )
        return result

    monkeypatch.setattr(subprocess, "run", run)
    return settings, env, state, token


def add_local_remote(conan, directory, name, run_conan):
    """Register a real filesystem recipes index without network access."""
    (directory / "recipes").mkdir(parents=True)
    run_conan(
        [conan.executable, "remote", "add", "--force", "--", name, str(directory)],
        env=conan.environment,
        capture_output=True,
        text=True,
        check=True,
    )


@pytest.fixture(scope="session")
def remote_recipe(native_project_template, tmp_path_factory):
    """Export the remote-only recipe once, in its own home, to learn its revision.

    The revision depends only on the exported conanfile.py, so every test's remote
    serves the same locked reference without exporting to the test's cache.
    """
    root = tmp_path_factory.mktemp("remote-recipe")
    folder = root / "remoteonly"
    folder.mkdir()
    template, _ = native_project_template
    content = (
        (template / "dependency" / "conanfile.py")
        .read_text()
        .replace("name = 'dependency'", "name = 'remoteonly'")
    )
    (folder / "conanfile.py").write_text(content)
    reference = template_conan(root).export_recipe(folder, "remoteonly/1.0#" + "0" * 32)
    return content, reference


def configure_remote_recipe(
    settings, conan, tmp_path, names, location, remote_recipe, run_conan
):
    """Lock one recipe that only a local remote has, outside the test's cache."""
    content, reference = remote_recipe
    directories = {name: tmp_path / f"remote-{i}" for i, name in enumerate(names)}
    for name, directory in directories.items():
        add_local_remote(conan, directory, name, run_conan=run_conan)
    folder = directories[location] / "recipes" / "remoteonly" / "all"
    folder.mkdir(parents=True)
    (folder / "conanfile.py").write_text(content)
    (folder.parent / "config.yml").write_text('versions:\n  "1.0":\n    folder: all\n')
    lock = json.loads(settings.lockfile.read_text())
    lock["requires"] = [reference]
    settings.lockfile.write_text(json.dumps(lock))
    settings.consumer.write_text(
        settings.consumer.read_text().replace("dependency/1.0", "remoteonly/1.0")
    )
    return reference


@pytest.fixture
def upload_binaries(conan, run_conan):
    """Register an empty loopback remote and store what real Conan uploads to it."""
    files = {}

    class Remote(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, status, content=b""):
            self.send_response(status)
            self.send_header("X-Conan-Server-Capabilities", "revisions")
            if isinstance(content, dict):
                self.send_header("Content-Type", "application/json")
                content = json.dumps(content).encode()
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def do_PUT(self):
            files[self.path] = self.rfile.read(int(self.headers["Content-Length"]))
            self.reply(201)

        def do_GET(self):
            if self.path in ("/v1/ping", "/v2/users/check_credentials"):
                return self.reply(200)
            if self.path in files:
                return self.reply(200, files[self.path])
            # Uploaded paths end in revisions/<revision>/files/<name>, and each
            # test uploads a single revision of every recipe and package.
            parent, _, leaf = self.path.rpartition("/")
            folder = f"{parent}/{'revisions' if leaf == 'latest' else leaf}/"
            names = [
                path.removeprefix(folder).split("/")[0]
                for path in files
                if path.startswith(folder)
            ]
            if not names:
                return self.reply(404)
            if leaf == "files":
                return self.reply(200, {"files": dict.fromkeys(names, {})})
            return self.reply(
                200, {"revision": names[0], "time": "2026-01-01T00:00:00.000+0000"}
            )

    def run(*arguments):
        run_conan(
            [conan.executable, *arguments],
            env=conan.environment,
            capture_output=True,
            text=True,
            check=True,
        )

    server = ThreadingHTTPServer(("127.0.0.1", 0), Remote)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        run("remote", "add", "binaries", f"http://127.0.0.1:{server.server_port}")
        yield lambda pattern: run("upload", pattern, "--remote=binaries", "--confirm")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.req("SP-ASHIBA-044")
@pytest.mark.req("SP-ASHIBA-009")
@pytest.mark.parametrize(
    ("mode", "location"),
    [
        ("development", "cache"),
        ("development", "remote"),
        ("release", "archive"),
        ("offline", "cache"),
    ],
)
def test_available_compatible_binary_is_used_instead_of_building_the_dependency(
    binary_job, conan, upload_binaries, tmp_path, mode, location, run_conan
):
    """Each mode installs its compatible binary when the requested ID is absent."""
    settings, env, state, _ = binary_job
    package_ids = {}
    for variant in ("a", "compatible"):
        # Forcing a build in the graph shows the ID requested before compatibility.
        resolved = run_conan(
            [
                conan.executable,
                "graph",
                "info",
                str(settings.consumer),
                "--lockfile",
                str(settings.lockfile),
                "-pr:h",
                settings.host_profile,
                "-pr:b",
                settings.build_profile,
                "-o",
                f"dependency/*:variant={variant}",
                "--build=dependency/*",
                "--no-remote",
                "--format=json",
            ],
            env=conan.environment,
            capture_output=True,
            text=True,
            check=True,
        )
        nodes = json.loads(resolved.stdout)["graph"]["nodes"].values()
        (requested,) = [node for node in nodes if node["name"] == "dependency"]
        package_ids[variant] = requested["package_id"]
    assert package_ids["compatible"] != package_ids["a"]
    if location != "archive":
        settings = replace(settings, baseline=None)
        run_conan(
            [
                conan.executable,
                "create",
                str(tmp_path / "dependency"),
                "-pr:h",
                settings.host_profile,
                "-pr:b",
                settings.build_profile,
                "--no-remote",
            ],
            env=conan.environment,
            capture_output=True,
            text=True,
            check=True,
        )
    if location == "remote":
        settings = replace(settings, remote_binaries=True, remotes=("binaries",))
        upload_binaries("dependency/1.0:*")
        run_conan(
            [conan.executable, "remove", "dependency/1.0:*", "-c"],
            env=conan.environment,
            capture_output=True,
            text=True,
            check=True,
        )
    (tmp_path / "built").unlink()
    result = preparation.prepare(
        replace(settings, mode=mode, options={"dependency/*:variant": "compatible"}),
        environ=env,
    )
    assert state["restored"].exists() == (location == "archive")
    nodes = json.loads(result.install_graph.read_text())["graph"]["nodes"].values()
    (selected,) = [node for node in nodes if node["name"] == "dependency"]
    assert selected["package_id"] == package_ids["a"]
    assert selected["binary"] == ("Download" if location == "remote" else "Cache")
    assert result.built_packages == ()
    assert not (tmp_path / "built").exists()


@pytest.mark.req("SP-ASHIBA-009")
@pytest.mark.parametrize("uploaded", [True, False], ids=["remote", "nowhere"])
def test_development_with_remote_binaries_downloads_or_builds_uncached_tools(
    native_project, upload_binaries, tmp_path, uploaded, run_conan
):
    """Uncached CMake/Ninja come from the remote, or from source when it has none."""
    settings, env = native_project
    for tool in ("cmake", "ninja"):
        if uploaded:
            upload_binaries(f"{tool}/1.0:*")
        run_conan(
            ["conan", "remove", f"{tool}/1.0:*", "-c"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
    (tmp_path / "built").unlink()
    result = preparation.prepare(
        replace(settings, remote_binaries=True, remotes=("binaries",)), environ=env
    )
    nodes = json.loads(result.install_graph.read_text())["graph"]["nodes"].values()
    expected = "Download" if uploaded else "Build"
    assert {
        node["name"]: node["binary"]
        for node in nodes
        if node["name"] in ("cmake", "ninja")
    } == {"cmake": expected, "ninja": expected}
    assert sorted((tmp_path / "built").read_text().split()) == (
        ["dependency"] if uploaded else ["cmake", "dependency", "ninja"]
    )
    assert result.environment["ASHIBA_FIXTURE_CMAKE"] == "from-conan"
    assert result.environment["ASHIBA_FIXTURE_NINJA"] == "from-conan"


@pytest.mark.req("SP-ASHIBA-037")
@pytest.mark.req("SP-ASHIBA-033")
@pytest.mark.req("SP-ASHIBA-043")
@pytest.mark.parametrize("mode", ["development", "release"])
@pytest.mark.parametrize(
    ("declared", "location", "succeeds"),
    [
        (None, "conancenter", True),
        (None, "extra", False),
        (("extra",), "extra", True),
        (("conancenter", "extra"), "extra", True),
        pytest.param(
            ("team*",),
            "team*",
            True,
            marks=pytest.mark.skipif(
                os.name == "nt",
                reason="Conan remote directories cannot contain * or ? on Windows",
            ),
        ),
        (("--team",), "--team", True),
    ],
)
def test_online_preparation_limits_recipe_resolution_to_declared_remotes(
    binary_job,
    conan,
    tmp_path,
    mode,
    declared,
    location,
    succeeds,
    remote_recipe,
    run_conan,
):
    """Graph, restore and install share names and cannot fetch from other remotes."""
    settings, env, state, _ = binary_job
    reference = configure_remote_recipe(
        settings,
        conan,
        tmp_path,
        tuple(dict.fromkeys(("conancenter", "extra", *(declared or ())))),
        location,
        remote_recipe,
        run_conan=run_conan,
    )
    settings = replace(settings, mode=mode, options={})
    if declared is not None:
        settings = replace(settings, remotes=declared)
    state["calls"].clear()
    if succeeds:
        result = preparation.prepare(settings, environ=env)
        assert result.toolchain.is_file()
        assert conan.recipe_cached(reference)
    else:
        with pytest.raises(AshibaError) as caught:
            preparation.prepare(settings, environ=env)
        assert caught.value.operation == "check build tool binaries"
        assert not conan.recipe_cached(reference)
        assert not any(c[1:2] == ["install"] for c in state["calls"])
    graphs = [c[3:] for c in state["calls"] if c[1:3] == ["graph", "info"]]
    installs = [c[2:] for c in state["calls"] if c[1:2] == ["install"]]
    assert graphs and state["graphs"]
    assert bool(installs) == succeeds
    for arguments in [*graphs, *state["graphs"], *installs]:
        assert tuple(
            value.removeprefix("--remote=")
            for value in arguments
            if value.startswith("--remote=")
        ) == (declared or ("conancenter",))
        assert "--no-remote" not in arguments
    remotes = json.loads(
        run_conan(
            [conan.executable, "remote", "list", "--format=json"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )
    assert all(
        remote["enabled"]
        and remote["recipes_only"] == (remote["name"] in settings.remotes)
        for remote in remotes
    )


@pytest.mark.req("SP-ASHIBA-037")
@pytest.mark.parametrize("operation", ["graph", "restore", "install"])
@pytest.mark.parametrize("declared", [None, ("team",), ("team", "backup")])
def test_declared_remotes_exclude_recipes_from_other_remotes(
    binary_job,
    conan,
    tmp_path,
    monkeypatch,
    operation,
    declared,
    remote_recipe,
    run_conan,
):
    """Each retrieval operation uses only declared remotes, including the default."""
    settings, env, state, _ = binary_job
    names = declared or settings.remotes
    reference = configure_remote_recipe(
        settings,
        conan,
        tmp_path,
        ("conancenter", *names, "team-extra"),
        "team-extra",
        remote_recipe,
        run_conan=run_conan,
    )
    settings = replace(
        settings,
        remotes=names,
        options={},
        stage="fetch" if operation == "restore" else "install",
        remote_binaries=operation == "install",
    )
    if operation == "restore":
        # The authenticated fixture also resolves its received graph through
        # real Conan before restoring, as an importer would do.
        previous_run = subprocess.run

        def run(command, **kwargs):
            result = previous_run(command, **kwargs)
            if command[:2] == ["gh", "api"]:
                graph_check = (
                    "import subprocess, sys\n"
                    "a = sys.argv\n"
                    "exe = a[a.index('--conan') + 1]\n"
                    "graph = a[a.index('--') + 1:]\n"
                    "subprocess.run([exe, 'graph', 'info', *graph, '--build=missing', "
                    "'--format=json'], check=True, stdout=subprocess.DEVNULL, "
                    "stderr=subprocess.DEVNULL)\n"
                )
                return subprocess.CompletedProcess(
                    command,
                    result.returncode,
                    graph_check + result.stdout,
                    result.stderr,
                )
            return result

        monkeypatch.setattr(subprocess, "run", run)
    state["calls"].clear()
    with pytest.raises(AshibaError) as caught:
        preparation.prepare(settings, environ=env)
    assert (
        caught.value.operation
        == {
            "graph": "check build tool binaries",
            "restore": "restore dependency binaries",
            "install": "install dependencies",
        }[operation]
    )
    assert not conan.recipe_cached(reference)
    if operation == "restore":
        (arguments,) = state["graphs"]
        assert not state["restored"].exists()
    else:
        (command,) = [c for c in state["calls"] if c[1:2] == [operation]]
        end = command.index(
            "--build=missing" if operation == "graph" else "--output-folder"
        )
        arguments = command[3 if operation == "graph" else 2 : end]
    assert arguments[-len(names) :] == [f"--remote={name}" for name in names]
    # A positive control proves this same graph can obtain the locked recipe
    # when its actual remote is selected instead.
    result = preparation.prepare(
        replace(settings, remotes=("team-extra",)), environ=env
    )
    assert conan.recipe_cached(reference)
    if operation == "restore":
        assert state["restored"].exists()
        assert result.restore_report.is_file()
    else:
        assert result.toolchain.is_file()


@pytest.mark.req("SP-ASHIBA-037")
@pytest.mark.req("SP-ASHIBA-012")
@pytest.mark.req("SP-ASHIBA-019")
@pytest.mark.parametrize("mode", ["development", "release"])
@pytest.mark.parametrize(
    ("declared", "other", "windows", "unmatched"),
    [
        pytest.param(
            ("team*",),
            "team-extra",
            False,
            False,
            marks=pytest.mark.skipif(
                os.name == "nt",
                reason="Conan remote directories cannot contain * or ? on Windows",
            ),
        ),
        pytest.param(
            ("team?",),
            "team1",
            False,
            False,
            marks=pytest.mark.skipif(
                os.name == "nt",
                reason="Conan remote directories cannot contain * or ? on Windows",
            ),
        ),
        (("team[1]",), "team1", False, False),
        (("team[1]",), None, False, True),
        pytest.param(
            ("team*", "team[1]"),
            None,
            False,
            True,
            marks=pytest.mark.skipif(
                os.name == "nt",
                reason="Conan remote directories cannot contain * or ? on Windows",
            ),
        ),
        (("team",), "TEAM", True, False),
        (("conancenter",), "CONANCENTER", True, False),
        (("team/dev",), "team\\dev", True, False),
    ],
)
def test_remote_selection_mismatch_stops_before_any_retrieval(
    binary_job,
    conan,
    tmp_path,
    monkeypatch,
    mode,
    declared,
    other,
    windows,
    unmatched,
    remote_recipe,
    run_conan,
):
    """Unintended matches or unmatched declarations stop all dependency work."""
    settings, env, state, _ = binary_job
    names = tuple(
        dict.fromkeys(("conancenter", *declared, *((other,) if other else ())))
    )
    reference = configure_remote_recipe(
        settings,
        conan,
        tmp_path,
        names,
        declared[0],
        remote_recipe,
        run_conan=run_conan,
    )
    settings = replace(
        settings,
        mode=mode,
        remotes=declared,
        # A missing archive recipe would trigger a download if validation were late.
        recipes=RecipeArchive(
            "https://api.github.com/repos/example/recipes/releases/assets/1",
            "0" * 64,
            ("remoteonly",),
        ),
    )
    registrations = Path(env["CONAN_HOME"]) / "remotes.json"
    before = registrations.read_bytes()
    state["calls"].clear()
    with monkeypatch.context() as matching:
        if windows:
            matching.setattr(
                fnmatch,
                "os",
                SimpleNamespace(path=SimpleNamespace(normcase=ntpath.normcase)),
            )
        with pytest.raises(AshibaError) as caught:
            preparation.prepare(settings, environ=env)
    assert caught.value.operation == "check Conan remotes"
    assert all(name in caught.value.reason for name in declared)
    if other:
        assert other in caught.value.reason
    if unmatched:
        assert "unmatched" in caught.value.reason
    assert "conan remote" in caught.value.next_action
    assert "rename" in caught.value.next_action
    assert "disable" in caught.value.next_action
    assert sum(c[1:3] == ["remote", "list"] for c in state["calls"]) == 1
    assert not any(
        c[1:2] in (["graph"], ["install"], ["cache"], ["export"])
        or c[1:3] == ["remote", "update"]
        or c[2:3] == ["restore"]
        or c[0] == "gh"
        for c in state["calls"]
    )
    assert registrations.read_bytes() == before
    assert not conan.recipe_cached(reference)


@pytest.mark.req("SP-ASHIBA-037")
@pytest.mark.req("SP-ASHIBA-012")
@pytest.mark.parametrize("mode", ["development", "release"])
@pytest.mark.parametrize("status", ["missing", "disabled"])
def test_unavailable_declared_remotes_stop_before_graph_or_restore(
    binary_job, conan, tmp_path, mode, status, run_conan
):
    """An absent or disabled declared name fails before any dependency resolution."""
    settings, env, state, _ = binary_job
    if status == "disabled":
        add_local_remote(
            conan, tmp_path / "unavailable", "unavailable", run_conan=run_conan
        )
        run_conan(
            [conan.executable, "remote", "disable", "unavailable"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
    settings = replace(settings, mode=mode, remotes=("conancenter", "unavailable"))
    state["calls"].clear()
    with pytest.raises(AshibaError) as caught:
        preparation.prepare(settings, environ=env)
    assert "unavailable" in caught.value.reason
    assert "conan remote" in caught.value.next_action
    assert not any(
        c[1:2] in (["graph"], ["install"]) or c[2:3] == ["restore"] or c[0] == "gh"
        for c in state["calls"]
    )


@pytest.mark.req("SP-ASHIBA-009")
@pytest.mark.req("SP-ASHIBA-012")
@pytest.mark.req("SP-ASHIBA-033")
@pytest.mark.parametrize("mode", ["development", "release"])
@pytest.mark.parametrize("missing_tool", ["cmake", "ninja", None])
def test_fetch_checks_release_tool_binaries_after_recording_restore(
    binary_job, mode, missing_tool, run_conan
):
    """Release fetch requires cached tools and preserves restoration on failure."""
    settings, env, state, _ = binary_job
    if missing_tool:
        run_conan(
            ["conan", "remove", f"{missing_tool}/1.0:*", "-c"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
    settings = replace(settings, mode=mode, stage="fetch")
    if mode == "release" and missing_tool:
        with pytest.raises(AshibaError) as caught:
            preparation.prepare(settings, environ=env)
        assert caught.value.operation == "check build tool binaries"
        assert missing_tool in caught.value.reason
        assert "ashiba prepare" in caught.value.next_action
    else:
        result = preparation.prepare(settings, environ=env)
        assert result.toolchain is None
        assert result.restore_report == settings.output / "restore.json"
    assert state["restored"].is_file()
    report = json.loads((settings.output / "restore.json").read_text())
    assert report["restored"][0]["reference"].startswith("dependency/")
    assert report["misses"][0]["reason"] == "not_in_catalog"
    assert not any(c[1:2] == ["install"] for c in state["calls"])


@pytest.mark.req("SP-ASHIBA-012")
@pytest.mark.req("SP-ASHIBA-036")
@pytest.mark.req("SP-ASHIBA-032")
@pytest.mark.req("SP-ASHIBA-033")
@pytest.mark.parametrize("staged", [False, True])
@pytest.mark.parametrize("mode", ["development", "release"])
@pytest.mark.parametrize("storage_choice", ["default", "configured", "explicit"])
def test_binary_restore_and_install_share_inputs_and_reuse_archived_packages(
    binary_job, tmp_path, staged, mode, storage_choice
):
    """Archive restoration and installation resolve one graph across both stages."""
    settings, env, state, token = binary_job
    home = Path(env["CONAN_HOME"])
    storage = (
        home / "p" if storage_choice == "default" else tmp_path / "custom packages"
    )
    if storage_choice != "default":
        (home / "p").rename(storage)
    if storage_choice == "configured":
        (home / "global.conf").write_text(
            f"core.cache:storage_path={storage}\n", encoding="utf-8"
        )
    settings = replace(
        settings,
        mode=mode,
        package_storage=storage if storage_choice == "explicit" else None,
    )
    if staged:
        fetched = preparation.prepare(replace(settings, stage="fetch"), environ=env)
        assert not any(c[1:2] == ["install"] for c in state["calls"])
        assert fetched.restore_report.is_file()
        assert fetched.package_storage == storage
        result = preparation.prepare(
            replace(
                settings,
                stage="install",
                output=tmp_path / "later-output",
                conan_home=fetched.conan_home,
                package_storage=fetched.package_storage,
            ),
            environ=env,
        )
    else:
        result = preparation.prepare(settings, environ=env)
    assert len(state["graphs"]) == 1
    assert state["restored"].is_file()
    (restore,) = [c for c in state["calls"] if c[2:3] == ["restore"]]
    assert (
        restore[restore.index("--catalog-sha256") + 1]
        == settings.binaries.catalog_sha256
    )
    assert state["installed_dependencies"] == ["Cache"]
    assert result.package_storage == storage
    nodes = json.loads(result.install_graph.read_text())["graph"]["nodes"].values()
    (dependency,) = [n for n in nodes if n.get("name") == "dependency"]
    assert Path(dependency["package_folder"]).is_relative_to(storage)
    (install,) = [c for c in state["calls"] if c[1:2] == ["install"]]
    assert install[2 : install.index("--output-folder")] == state["graphs"][0]
    assert sum(c[1:3] == ["auth", "token"] for c in state["calls"]) == 1
    report = json.loads((settings.output / "restore.json").read_text())
    assert report["restored"][0]["reference"].startswith("dependency/")
    assert report["misses"][0]["reference"].startswith("changed/")
    assert not any(p.exists() for p in state["credentials"])
    assert token not in repr(result.environment)
    assert result.toolchain.is_file()
    assert token not in (settings.output / "restore.json").read_text()


@pytest.mark.req("SP-ASHIBA-033")
@pytest.mark.req("SP-ASHIBA-060")
def test_profile_overlays_reach_restore_tool_check_and_install(binary_job, tmp_path):
    """Each graph operation accepts an overlay name starting with a hyphen."""
    settings, env, state, _ = binary_job
    main = Path(settings.host_profile)
    main.write_text(
        main.read_text().replace(
            "build_type=Release",
            'build_type={{ "Release" if profile_name == "profile" else "Debug" }}',
        ),
        encoding="utf-8",
    )
    recipe = settings.consumer.read_text()
    settings.consumer.write_text(
        recipe.replace("    tool_requires = 'cmake/1.0', 'ninja/1.0'\n", ""),
        encoding="utf-8",
    )
    tools = Path(env["CONAN_HOME"]) / "profiles/-review-tools"
    tools.parent.mkdir(exist_ok=True)
    project = tmp_path / "consumer-profile"
    tools.write_text(
        "[tool_requires]\ncmake/1.0\nninja/1.0\n"
        "[conf]\ntools.cmake.cmaketoolchain:generator=Ninja\n"
        "[buildenv]\nASHIBA_OVERLAY_ORDER=tools\n",
        encoding="utf-8",
    )
    project.write_text("[buildenv]\nASHIBA_OVERLAY_ORDER=project\n", encoding="utf-8")
    result = preparation.prepare(
        replace(settings, host_profile_overlays=(tools.name, str(project))), environ=env
    )

    (restore,) = state["graphs"]
    (tool_check,) = [c for c in state["calls"] if c[1:3] == ["graph", "info"]]
    (install,) = [c for c in state["calls"] if c[1:2] == ["install"]]
    for args in (restore, tool_check, install):
        assert [arg for arg in args if arg.startswith("--profile:host=")] == [
            f"--profile:host={profile}" for profile in (main, tools.name, project)
        ]
    nodes = json.loads(result.install_graph.read_text())["graph"]["nodes"].values()
    assert {n["name"]: n["binary"] for n in nodes if n.get("name")} == {
        "cmake": "Cache",
        "ninja": "Cache",
        "dependency": "Cache",
    }
    presets = json.loads(result.toolchain.with_name("CMakePresets.json").read_text())
    configure_preset = presets["configurePresets"][0]
    assert configure_preset["generator"] == "Ninja"
    assert configure_preset["cacheVariables"]["CMAKE_BUILD_TYPE"] == "Release"
    assert result.environment["ASHIBA_OVERLAY_ORDER"] == "project"


@pytest.mark.req("SP-ASHIBA-042")
@pytest.mark.req("SP-ASHIBA-060")
@pytest.mark.parametrize(
    ("host", "build", "inherit_build"),
    [
        (True, False, False),
        (False, True, False),
        (True, True, False),
        (True, False, True),
    ],
    ids=["host", "build", "both", "inherited-build"],
)
def test_install_keeps_profile_overlays_in_their_context(
    native_project, tmp_path, monkeypatch, host, build, inherit_build
):
    """Build can inherit the main host profile and keep an independent overlay list."""
    settings, env = native_project
    build_main = tmp_path / "build-main"
    build_main.write_bytes(Path(settings.host_profile).read_bytes())
    host_overlay, build_overlay = tmp_path / "host-overlay", tmp_path / "build-overlay"
    for profile in (host_overlay, build_overlay):
        profile.write_text("[conf]\ntools.build:jobs=1\n", encoding="utf-8")
    overrides = {}
    if host:
        overrides["host-profile-overlays"] = [host_overlay]
    if build:
        overrides["build-profile-overlays"] = [build_overlay]
    if inherit_build:
        config = settings.config_file
        config.write_text(
            config.read_text().replace('build-profile = "./profile"\n', "")
        )
    else:
        overrides["build-profile"] = str(build_main)

    calls = observe_processes(monkeypatch)
    preparation.prepare(
        load_settings(tmp_path, overrides=overrides, environ={}), environ=env
    )

    (install,) = [c for c in calls if c[1:2] == ["install"]]
    expected = {
        "--profile:host": [
            settings.host_profile,
            *([str(host_overlay)] if host else []),
        ],
        "--profile:build": [
            settings.host_profile if inherit_build else str(build_main),
            *([str(build_overlay)] if build else []),
        ],
    }
    for flag, profiles in expected.items():
        assert [arg for arg in install if arg.startswith(f"{flag}=")] == [
            f"{flag}={profile}" for profile in profiles
        ]


@pytest.mark.req("SP-ASHIBA-055")
@pytest.mark.req("SP-ASHIBA-057")
@pytest.mark.parametrize("stage", ["recipes", "fetch", "install", "all"])
def test_preparation_uses_only_the_selected_conan_at_each_stage(
    binary_job, tmp_path, selected_conan_with_path_decoy, stage
):
    """One executable carries through probes, export, the importer, and install."""
    settings, environment, state, _ = binary_job
    selected, search_path, decoy_ran = selected_conan_with_path_decoy
    environment["PATH"] = search_path
    bundle = settings.recipe_directory / "dependency"
    bundle.mkdir(parents=True)
    shutil.copyfile(tmp_path / "dependency" / "conanfile.py", bundle / "conanfile.py")
    settings = replace(
        settings,
        stage=stage,
        conan_executable=selected,
        recipes=RecipeArchive(tmp_path / "unused.tgz", "0" * 64, ("dependency",)),
    )
    result = preparation.prepare(settings, environ=environment)
    commands = [c for c in state["calls"] if Path(c[0]).stem == "conan"]
    assert commands[:2] == [
        [str(selected), "--version"],
        [str(selected), "config", "home"],
    ]
    assert all(c[0] == str(selected) for c in commands)
    assert any(c[1] == "export" for c in commands) == (stage != "install")
    assert any(c[1] == "install" for c in commands) == (stage in {"install", "all"})
    if result.restore_report is not None:
        (importer,) = [c for c in state["calls"] if c[2:3] == ["restore"]]
        assert importer[importer.index("--conan") + 1] == str(selected)
        assert state["restored"].is_file()
    assert (result.restore_report is not None) == (stage in {"fetch", "all"})
    assert not decoy_ran.exists()


@pytest.mark.req("SP-ASHIBA-051")
@pytest.mark.req("SP-ASHIBA-009")
def test_offline_preparation_uses_binary_restored_into_configured_storage(
    binary_job_template, tmp_path, conan, run_conan
):
    """An offline install uses the binary restored by Conan into the home's cache."""
    env = copy_template(binary_job_template, tmp_path)
    settings = load_settings(tmp_path, environ={})
    home = Path(env["CONAN_HOME"])
    storage = tmp_path / "existing packages"
    (home / "p").rename(storage)
    (home / "global.conf").write_text(
        f"core.cache:storage_path={storage}\n", encoding="utf-8"
    )
    run_conan(
        [conan.executable, "cache", "restore", str(tmp_path / "binary.tgz")],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )

    result = preparation.prepare(replace(settings, mode="offline"), environ=env)

    assert result.package_storage == storage
    nodes = json.loads(result.install_graph.read_text())["graph"]["nodes"].values()
    (dependency,) = [node for node in nodes if node.get("name") == "dependency"]
    assert dependency["binary"] == "Cache"
    assert Path(dependency["package_folder"]).is_relative_to(storage)


@pytest.mark.req("SP-ASHIBA-038")
@pytest.mark.parametrize("missing_dependency", [False, True])
def test_preparation_returns_graph_and_only_packages_missing_from_restoration(
    binary_job, conan, tmp_path, missing_dependency, run_conan
):
    """Restored binaries are omitted while an unrestored dependency is reported."""
    settings, env, state, _ = binary_job
    if missing_dependency:
        reference = export_fixture(tmp_path, conan, name="unrestored")
        consumer = settings.consumer
        consumer.write_text(
            consumer.read_text()
            + "    def requirements(self):\n"
            + "        self.requires('unrestored/1.2.3')\n"
        )
        run_conan(
            [
                conan.executable,
                "lock",
                "create",
                str(consumer),
                "-pr:h",
                settings.host_profile,
                "-pr:b",
                settings.build_profile,
                "--no-remote",
                "--lockfile-out",
                str(settings.lockfile),
            ],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
    state["calls"].clear()
    result = preparation.prepare(settings, environ=env)
    assert result.install_graph == settings.output / "install-graph.json"
    nodes = json.loads(result.install_graph.read_text())["graph"]["nodes"].values()
    if missing_dependency:
        (built,) = [node for node in nodes if node["name"] == "unrestored"]
        assert built["binary"] == "Build"
        assert result.built_packages == (reference + ":" + built["package_id"],)
    else:
        assert result.built_packages == ()
    assert result.restore_report.is_file()
    assert state["installed_dependencies"] == ["Cache"]
    assert sum(c[1:2] == ["install"] for c in state["calls"]) == 1


@pytest.mark.req("SP-ASHIBA-012")
@pytest.mark.req("SP-ASHIBA-010")
@pytest.mark.req("SP-ASHIBA-040")
@pytest.mark.parametrize("failure", ["download", "restore", "invalid-json"])
def test_binary_failures_stop_install_and_erase_credentials(
    binary_job, failure, capsys
):
    """Failed retrieval, restore and malformed reports never reach installation."""
    settings, env, state, token = binary_job
    state["failure"] = failure
    with pytest.raises(AshibaError) as caught:
        preparation.prepare(settings, environ=env)
    assert caught.value.operation in (
        "fetch binary tool",
        "restore dependency binaries",
    )
    assert caught.value.next_action
    assert token not in str(caught.value)
    assert not any(c[1:2] == ["install"] for c in state["calls"])
    assert not any(p.exists() for p in state["credentials"])
    assert not (settings.output / "restore.json").exists()
    assert not (settings.output / "logs").exists()
    assert all(
        token.encode() not in path.read_bytes()
        for path in settings.output.rglob("*")
        if path.is_file()
    )
    captured = capsys.readouterr()
    assert token not in captured.out + captured.err


@pytest.mark.req("SP-ASHIBA-036")
@pytest.mark.req("SP-ASHIBA-012")
def test_catalog_checksum_mismatch_stops_before_restoration_and_install(binary_job):
    """A changed catalog stops cache restoration, install and toolchain creation,
    and the error names the declared and actual catalog digests."""
    settings, env, state, _ = binary_job
    state["catalog"].write_text('{"schema": 1, "packages": ["changed"]}')
    actual = hashlib.sha256(state["catalog"].read_bytes()).hexdigest()
    with pytest.raises(AshibaError) as caught:
        preparation.prepare(settings, environ=env)
    assert caught.value.operation == "restore dependency binaries"
    assert f"declared {settings.binaries.catalog_sha256}" in caught.value.reason
    assert f"actual {actual}" in caught.value.reason
    assert "binaries.catalog-tag" in caught.value.next_action
    assert "catalog-sha256" in caught.value.next_action
    assert not state["restored"].exists()
    assert not any(c[1:2] == ["install"] for c in state["calls"])
    assert not list(settings.output.rglob("conan_toolchain.cmake"))
    assert not (settings.output / "restore.json").exists()
    assert not any(p.exists() for p in state["credentials"])


@pytest.mark.req("SP-ASHIBA-009")
@pytest.mark.req("SP-ASHIBA-033")
def test_offline_and_install_stages_reuse_prepared_cache_without_authentication(
    native_project, tmp_path, monkeypatch
):
    """A prepared cache runs offline and install skips private recipe/binary inputs."""
    settings, env = native_project
    first = preparation.prepare(settings, environ=env)
    calls = observe_processes(monkeypatch)
    declared = replace(
        settings,
        conan_home=first.conan_home,
        package_storage=first.package_storage,
        recipes=RecipeArchive(
            "https://example.invalid/private.tgz", "0" * 64, ("absent",)
        ),
        binaries=BinaryRestore(
            "example/dependencies", "unused", "a" * 40, catalog_sha256="b" * 64
        ),
    )
    for mode in ("offline", "development"):
        result = preparation.prepare(
            replace(declared, mode=mode, stage="install", output=tmp_path / mode),
            environ=env,
        )
        assert result.toolchain.is_file()
    assert not any(c[0] == "gh" or c[1:2] == ["source"] for c in calls)
    assert sum(c[1:2] == ["install"] for c in calls) == 2


@pytest.mark.req("SP-ASHIBA-009")
@pytest.mark.req("SP-ASHIBA-033")
@pytest.mark.req("SP-ASHIBA-054")
@pytest.mark.parametrize(
    ("mode", "stage"),
    [
        ("offline", "all"),
        ("offline", "fetch"),
        ("offline", "install"),
        ("development", "install"),
        ("release", "install"),
    ],
)
def test_prepared_cache_works_without_an_unused_recipe_declaration(
    native_project, tmp_path, monkeypatch, mode, stage
):
    """Preparation uses the existing Conan cache even when the declaration is absent."""
    original, env = native_project
    prepared = preparation.prepare(original, environ=env)
    with original.config_file.open("a") as config:
        config.write('recipes = "missing-recipes.json"\n')
    settings = load_settings(
        tmp_path, overrides={"mode": mode, "stage": stage}, environ={}
    )
    if mode == "release":
        settings = replace(
            settings,
            binaries=BinaryRestore(
                "example/dependencies", "unused", "a" * 40, "b" * 64
            ),
            baseline=tmp_path / "unused-baseline.json",
        )
    calls = observe_processes(monkeypatch)
    result = preparation.prepare(settings, environ=env)
    assert result.conan_home == prepared.conan_home
    assert result.package_storage == prepared.package_storage
    assert result.recipe_references == ()
    assert not any(Path(c[0]).stem == "gh" or c[1:2] == ["source"] for c in calls)
    if stage == "fetch":
        assert result.toolchain is None
        assert not any(c[1:2] == ["install"] for c in calls)
    else:
        assert result.toolchain.is_file()


@pytest.mark.req("SP-ASHIBA-033")
@pytest.mark.req("SP-ASHIBA-054")
def test_offline_recipe_stage_reads_the_declaration_to_return_cached_recipes(
    tmp_path, conan
):
    """A specified declaration is required even when its recipe is already cached."""
    reference = export_fixture(tmp_path, conan)
    config = settings_fixture(tmp_path, {"requires": [reference]}).config_file
    with config.open("a") as stream:
        stream.write('recipes = "recipes.json"\n')
    settings = load_settings(
        config, overrides={"mode": "offline", "stage": "recipes"}, environ={}
    )
    with pytest.raises(SettingsError) as caught:
        preparation.prepare(settings, environ=conan.environment)
    assert "recipes" in caught.value.reason
    assert "recipes.json" in caught.value.reason
    assert caught.value.next_action

    (tmp_path / "recipes.json").write_text(
        json.dumps({"location": "unused.tgz", "sha256": "a" * 64, "names": ["sdk"]})
    )
    result = preparation.prepare(settings, environ=conan.environment)
    assert result.recipe_references == (reference,)
    assert dict(result.recipe_folders) == {"sdk": conan.recipe_folder(reference)}


@pytest.mark.req("SP-ASHIBA-008")
@pytest.mark.req("SP-ASHIBA-054")
@pytest.mark.parametrize("cached", [True, False], ids=["cached", "missing"])
def test_recipe_stage_requires_the_local_archive_only_on_a_cache_miss(
    tmp_path, conan, cached
):
    """Only a missing locked revision requires access to the declared archive."""
    if cached:
        reference = export_fixture(tmp_path, conan)
    else:
        seed = checked_conan(
            "2.34.0",
            tmp_path / "seed-out",
            environ={**os.environ, "CONAN_HOME": str(tmp_path / "seed-home")},
        )
        reference = export_fixture(tmp_path, seed)
    config = settings_fixture(tmp_path, {"requires": [reference]}).config_file
    with config.open("a") as stream:
        stream.write(
            '[recipes]\nlocation = "missing-archive.tgz"\n'
            f'sha256 = "{"a" * 64}"\nnames = ["sdk"]\n'
        )
    settings = load_settings(config, overrides={"stage": "recipes"}, environ={})
    if cached:
        result = preparation.prepare(settings, environ=conan.environment)
        assert result.recipe_references == (reference,)
        assert dict(result.recipe_folders) == {"sdk": conan.recipe_folder(reference)}
    else:
        with pytest.raises(AshibaError) as caught:
            preparation.prepare(settings, environ=conan.environment)
        assert "recipes.location" in caught.value.reason
        assert "missing-archive.tgz" in caught.value.reason
        assert caught.value.next_action
        assert not conan.recipe_cached(reference)


@pytest.mark.req("SP-ASHIBA-013")
def test_a_tool_reference_missing_from_the_lock_is_not_added(
    native_project, monkeypatch
):
    """Preparation refuses an incomplete tool lock instead of adding a requirement."""
    settings, env = native_project
    lock = json.loads(settings.lockfile.read_text())
    lock["build_requires"] = [
        r for r in lock["build_requires"] if not r.startswith("cmake/")
    ]
    settings.lockfile.write_text(json.dumps(lock))
    before = settings.lockfile.read_bytes()
    calls = observe_processes(monkeypatch)
    with pytest.raises(AshibaError) as caught:
        preparation.prepare(settings, environ=env)
    assert caught.value.next_action
    assert settings.lockfile.read_bytes() == before
    assert not any(c[1:2] == ["install"] for c in calls)


@pytest.mark.req("SP-ASHIBA-032")
@pytest.mark.parametrize("change", ["option", "version", "revision", "profile"])
def test_changed_dependency_identity_builds_only_that_package_from_source(
    binary_job, tmp_path, change, monkeypatch, run_conan
):
    """A package outside the restored identity builds while cached tools stay Cache."""
    settings, env, state, _ = binary_job
    if change == "option":
        settings = replace(settings, options={"dependency/*:variant": "b"})
    elif change == "profile":
        changed_profile = tmp_path / "changed-profile"
        changed_profile.write_text(
            Path(settings.host_profile)
            .read_text()
            .replace("build_type=Release", "build_type=Debug")
        )
        settings = replace(settings, host_profile=str(changed_profile))
    else:
        recipe = tmp_path / "dependency" / "conanfile.py"
        content = recipe.read_text()
        if change == "version":
            recipe.write_text(content.replace("version = '1.0'", "version = '2.0'"))
            consumer = settings.consumer
            consumer.write_text(
                consumer.read_text().replace("dependency/1.0", "dependency/2.0")
            )
        else:
            recipe.write_text(content + "# deliberate revision change\n")
        run_conan(
            ["conan", "export", str(recipe.parent)],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        run_conan(
            [
                "conan",
                "lock",
                "create",
                str(settings.consumer),
                "--lockfile=",
                "--lockfile-out",
                str(settings.lockfile),
                "-pr:h",
                settings.host_profile,
                "-pr:b",
                settings.build_profile,
                "--no-remote",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
    current_run = subprocess.run
    installed = []

    def run(command, **kwargs):
        result = current_run(command, **kwargs)
        if command[1:2] == ["install"] and result.returncode == 0:
            installed.extend(json.loads(result.stdout)["graph"]["nodes"].values())
        return result

    monkeypatch.setattr(subprocess, "run", run)
    preparation.prepare(settings, environ=env)
    dependencies = [n for n in installed if str(n.get("ref")).startswith("dependency/")]
    assert len(dependencies) == 1 and dependencies[0]["binary"] == "Build"
    tools = [
        n for n in installed if str(n.get("ref")).split("/", 1)[0] in ("cmake", "ninja")
    ]
    assert len(tools) == 2 and all(n["binary"] == "Cache" for n in tools)
    assert len(state["graphs"]) == 1


@pytest.mark.req("SP-ASHIBA-034")
@pytest.mark.parametrize("selected", [False, True], ids=["default", "selected"])
def test_user_presets_write_to_sources_only_when_the_consumer_selects_them(
    native_project, tmp_path, selected
):
    """A real CMake consumer keeps its source files unless user presets are chosen."""
    settings, env = native_project
    source = tmp_path / "source"
    source.mkdir()
    consumer = source / "conanfile.py"
    consumer.write_bytes(settings.consumer.read_bytes())
    (source / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.20)\nproject(Fixture LANGUAGES NONE)\n"
    )
    conf = (
        {"tools.cmake.cmaketoolchain:user_presets": "CMakeUserPresets.json"}
        if selected
        else {}
    )
    settings = replace(settings, consumer=consumer, conf=conf)
    before = {
        str(p.relative_to(source)): p.read_bytes()
        for p in source.rglob("*")
        if p.is_file()
    }
    preparation.prepare(settings, environ=env)
    after = {
        str(p.relative_to(source)): p.read_bytes()
        for p in source.rglob("*")
        if p.is_file()
    }
    if selected:
        assert after.keys() - before.keys() == {"CMakeUserPresets.json"}
        assert json.loads(after.pop("CMakeUserPresets.json"))["include"]
    assert after == before


@pytest.mark.req("SP-ASHIBA-009")
@pytest.mark.parametrize("stage", ["all", "fetch"])
def test_development_without_a_baseline_skips_declared_binary_archives(
    native_project, monkeypatch, stage
):
    """A permanent binary declaration does not force archive use for development."""
    settings, env = native_project
    settings = replace(
        settings,
        stage=stage,
        binaries=BinaryRestore(
            "example/dependencies", "binary-v1", "a" * 40, catalog_sha256="b" * 64
        ),
    )
    calls = observe_processes(monkeypatch)
    result = preparation.prepare(settings, environ=env)
    assert result.restore_report is None
    assert not any(c[0] == "gh" or c[2:3] == ["restore"] for c in calls)
    assert sum(c[1:2] == ["install"] for c in calls) == int(stage == "all")
    if stage == "all":
        assert result.toolchain.is_file()


@pytest.mark.req("SP-ASHIBA-009")
@pytest.mark.req("SP-ASHIBA-032")
@pytest.mark.parametrize("missing", ["binaries", "baseline", "both"])
def test_release_requires_binary_archive_inputs_before_starting_conan(
    native_project, tmp_path, monkeypatch, missing
):
    """Release names missing archive inputs and stops before its first command."""
    settings, env = native_project
    baseline = tmp_path / "baseline.json"
    baseline.write_text('{"host": [], "build": []}')
    settings = replace(
        settings,
        mode="release",
        binaries=None
        if missing in ("binaries", "both")
        else BinaryRestore(
            "example/dependencies", "binary-v1", "a" * 40, catalog_sha256="b" * 64
        ),
        baseline=None if missing in ("baseline", "both") else baseline,
    )
    calls = observe_processes(monkeypatch)
    with pytest.raises(AshibaError) as caught:
        preparation.prepare(settings, environ=env)
    for key in ("binaries", "baseline") if missing == "both" else (missing,):
        assert key in caught.value.reason
        assert key in caught.value.next_action
    assert not calls


@pytest.mark.req("SP-ASHIBA-018")
def test_recipe_stage_returns_cache_export_folders_for_all_declared_names(
    tmp_path, conan
):
    """Both reused and newly exported recipes expose their complete cache folder."""
    cached = export_fixture(tmp_path, conan, "cached")
    other = checked_conan(
        "2.34.0",
        tmp_path / "other-out",
        environ={**os.environ, "CONAN_HOME": str(tmp_path / "other-home")},
    )
    missing = export_fixture(tmp_path, other, "fresh")
    settings = settings_fixture(
        tmp_path,
        {"requires": [cached, missing]},
        archive=archive_fixture(tmp_path, ("cached", "fresh")),
        names=("cached", "fresh"),
    )
    result = preparation.prepare(
        replace(settings, stage="recipes"), environ=conan.environment
    )
    assert dict(result.recipe_folders) == {
        "cached": conan.recipe_folder(cached),
        "fresh": conan.recipe_folder(missing),
    }
    for name, folder in result.recipe_folders.items():
        assert (folder / "conanfile.py").read_bytes() == recipe_source(name)


@pytest.fixture(scope="session")
def mixed_recipe_template(tmp_path_factory):
    """Compute locked revisions and share a seed cache containing only one recipe."""
    root = tmp_path_factory.mktemp("mixed-recipes")
    cached_home = template_conan(root)
    seed = template_conan(root / "seed")
    references = {
        name: export_fixture(root, cached_home if name == "cached" else seed, name)
        for name in ("first", "cached", "bundled", "last")
    }
    return root, references, archive_fixture(root, ("first", "last"))


@pytest.fixture
def mixed_recipe_project(tmp_path, conan, mixed_recipe_template):
    """Give each test an extracted sdist and a private copy of the cache."""
    template, references, archive = mixed_recipe_template
    shutil.copytree(template / "home", tmp_path / "home", dirs_exist_ok=True)
    project = tmp_path / "sdist"
    bundled = project / "ashiba-recipes" / "bundled"
    bundled.mkdir(parents=True)
    (bundled / "conanfile.py").write_bytes(recipe_source("bundled"))
    (project / "PKG-INFO").touch()
    (project / "conanfile.py").touch()
    (project / "conan.lock").write_text(
        json.dumps({"requires": list(references.values())})
    )
    config = project / "pyproject.toml"
    config.write_text(
        '[build-system]\nrequires = ["conan==2.34.0"]\n[tool.ashiba]\n'
        'consumer = "conanfile.py"\nlockfile = "conan.lock"\n'
        'host-profile = "default"\nbuild-profile = "default"\noutput = "out"\n'
        'stage = "recipes"\nrecipes = "recipes.json"\n'
    )
    assert conan.recipe_cached(references["cached"])
    return config, references, archive


@pytest.mark.req("SP-ASHIBA-008")
@pytest.mark.req("SP-ASHIBA-014")
@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-054")
@pytest.mark.parametrize("override", [False, True], ids=["configured", "overridden"])
def test_sdist_resolves_bundled_and_cached_recipes_without_opening_an_archive(
    mixed_recipe_project, conan, monkeypatch, override
):
    """A partially bundled sdist uses the cached revision for each uncovered name."""
    config, references, _ = mixed_recipe_project
    names = ("bundled", "cached")
    declaration = {"location": "missing.tgz", "sha256": "a" * 64, "names": list(names)}
    declared = {**declaration, "names": ["bundled"]} if override else declaration
    (config.parent / "recipes.json").write_text(json.dumps(declared))
    (config.parent / "ashiba-recipes" / "cached").mkdir()

    real_stat = os.stat

    def stat(path, *args, **kwargs):
        assert str(path) != str(config.parent / "missing.tgz"), "unused archive path"
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", stat)
    if override:
        default = preparation.prepare(
            load_settings(config, environ={}), environ=conan.environment
        )
        assert default.recipe_references == (references["bundled"],)
    calls = observe_processes(monkeypatch)
    selected = load_settings(
        config, overrides={"recipes": declaration} if override else None, environ={}
    )
    result = preparation.prepare(selected, environ=conan.environment)
    assert result.recipe_references == tuple(references[name] for name in names)
    assert tuple(result.recipe_folders.items()) == tuple(
        (name, conan.recipe_folder(references[name])) for name in names
    )
    assert [Path(c[2]).name for c in calls if c[1:2] == ["export"]] == ["bundled"]
    assert not any(Path(c[0]).stem == "gh" or c[1:2] == ["source"] for c in calls)


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-012")
def test_sdist_stops_when_a_bundled_recipe_cannot_be_inspected_even_if_cached(
    mixed_recipe_project, conan, monkeypatch
):
    """An inaccessible bundled recipe must not be replaced by a cached revision."""
    config, references, _ = mixed_recipe_project
    declaration = {"location": "missing.tgz", "sha256": "a" * 64, "names": ["cached"]}
    (config.parent / "recipes.json").write_text(json.dumps(declaration))
    conanfile = config.parent / "ashiba-recipes" / "cached" / "conanfile.py"
    conanfile.parent.mkdir()
    conanfile.write_bytes(recipe_source("cached"))
    settings = load_settings(config, environ={})
    real_stat = os.stat

    def stat(path, *args, **kwargs):
        if str(path) == str(conanfile):
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), path)
        assert str(path) != str(config.parent / "missing.tgz"), "unused archive path"
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", stat)
    calls = observe_processes(monkeypatch)
    with pytest.raises(AshibaError) as caught:
        preparation.prepare(settings, environ=conan.environment)
    assert "recipe" in caught.value.operation
    assert str(conanfile) in caught.value.reason
    assert "permission" in caught.value.next_action
    assert not any(c[1:4] == ["cache", "path", references["cached"]] for c in calls)


@pytest.mark.req("SP-ASHIBA-008")
@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-054")
@pytest.mark.parametrize("defect", [None, "digest", "bundled-revision"])
def test_sdist_extracts_the_archive_once_for_recipes_missing_from_bundle_and_cache(
    mixed_recipe_project, conan, monkeypatch, defect
):
    """Only uncovered recipes are extracted and exported, preserving declared order."""
    config, references, archive = mixed_recipe_project
    names = ("first", "cached", "bundled", "last")
    project = config.parent
    bundled = project / "ashiba-recipes" / "bundled"
    if defect == "bundled-revision":
        conan.export_recipe(bundled, references["bundled"])
        assert conan.recipe_cached(references["bundled"])
        (bundled / "conanfile.py").write_bytes(recipe_source("bundled", extra="# edit"))
    local_archive = project / "recipes.tgz"
    shutil.copyfile(archive, local_archive)
    (project / "recipes.json").write_text(
        json.dumps(
            {
                "location": local_archive.name,
                "sha256": "0" * 64
                if defect == "digest"
                else hashlib.sha256(local_archive.read_bytes()).hexdigest(),
                "names": names,
            }
        )
    )
    extractall = tarfile.TarFile.extractall
    extracted = []

    def record_extraction(package, *args, **kwargs):
        extracted.append(Path(package.name))
        return extractall(package, *args, **kwargs)

    monkeypatch.setattr(tarfile.TarFile, "extractall", record_extraction)
    calls = observe_processes(monkeypatch)
    settings = load_settings(config, environ={})
    if defect:
        with pytest.raises(AshibaError) as caught:
            preparation.prepare(settings, environ=conan.environment)
        if defect == "digest":
            assert caught.value.operation == "verify recipe archive"
            assert "SHA-256" in caught.value.reason
        else:
            assert caught.value.operation == "verify recipe revision"
            assert references["bundled"] in caught.value.reason
        assert caught.value.next_action
        assert extracted == []
        assert not any(
            conan.recipe_cached(references[name]) for name in ("first", "last")
        )
    else:
        result = preparation.prepare(settings, environ=conan.environment)
        assert result.recipe_references == tuple(references[name] for name in names)
        assert tuple(result.recipe_folders.items()) == tuple(
            (name, conan.recipe_folder(references[name])) for name in names
        )
        assert extracted == [local_archive]
    exports = [Path(c[2]).name for c in calls if c[1:2] == ["export"]]
    assert exports == (["bundled"] if defect else ["bundled", "first", "last"])
    assert not any(Path(c[0]).stem == "gh" or c[1:2] == ["source"] for c in calls)


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-008")
@pytest.mark.parametrize("cached", [False, True])
@pytest.mark.parametrize("tampered", [False, True])
def test_bundled_recipe_exports_without_archive_access_and_checks_revision(
    tmp_path, conan, monkeypatch, cached, tampered
):
    """Bundled contents are checked against the lock even with a populated cache."""
    other = checked_conan(
        "2.34.0",
        tmp_path / "other-out",
        environ={**os.environ, "CONAN_HOME": str(tmp_path / "other-home")},
    )
    reference = export_fixture(tmp_path, conan if cached else other)
    settings = settings_fixture(
        tmp_path, {"requires": [reference]}, archive=archive_fixture(tmp_path)
    )
    settings = replace(
        settings,
        stage="recipes",
        recipes=replace(
            settings.recipes, location="https://example.invalid/unavailable"
        ),
    )
    bundled = tmp_path / "ashiba-recipes" / "sdk"
    bundled.mkdir(parents=True)
    (bundled / "conanfile.py").write_bytes(
        recipe_source("sdk") + (b"# changed\n" if tampered else b"")
    )
    real_run = subprocess.run
    commands = []

    def run(command, **kwargs):
        assert Path(command[0]).stem != "gh", "bundled recipes must not authenticate"
        assert command[1] != "source", "bundled recipes must not download"
        commands.append(command[1])
        return real_run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    if tampered:
        with pytest.raises(AshibaError) as caught:
            preparation.prepare(settings, environ=conan.environment)
        assert caught.value.operation == "verify recipe revision"
        assert reference in caught.value.reason
        assert "install" not in commands
    else:
        result = preparation.prepare(settings, environ=conan.environment)
        assert result.recipe_references == (reference,)
        assert conan.recipe_cached(reference)
        assert "export" in commands


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-012")
@pytest.mark.parametrize("source", ["archive", "cache", "bundled"])
@pytest.mark.parametrize("difference", ["version", "revision"])
def test_recipe_stage_rejects_different_locked_references_for_one_name(
    tmp_path, conan, monkeypatch, source, difference
):
    """All recipe sources reject an ambiguous name before export or install."""
    seed = (
        conan
        if source == "cache"
        else checked_conan(
            "2.34.0",
            tmp_path / "seed-output",
            environ={**os.environ, "CONAN_HOME": str(tmp_path / "seed-home")},
        )
    )
    first = export_fixture(tmp_path, seed, version="1.0")
    recipe = tmp_path / "sdk-source"
    if difference == "revision":
        (recipe / "conanfile.py").write_bytes(
            recipe_source("sdk") + b"# other revision\n"
        )
    version = "2.0" if difference == "version" else "1.0"
    second = seed.export_recipe(recipe, f"sdk/{version}#" + "0" * 32)
    assert (first.split("#")[1] == second.split("#")[1]) is (difference == "version")
    settings = settings_fixture(
        tmp_path,
        {"requires": [first], "build_requires": [second]},
        archive=archive_fixture(tmp_path),
    )
    if source == "bundled":
        bundled = settings.recipe_directory / "sdk"
        bundled.mkdir(parents=True)
        (bundled / "conanfile.py").write_bytes(recipe_source("sdk"))
    real_run = subprocess.run
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        assert Path(command[0]).stem != "gh"
        assert command[1] != "source"
        return real_run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(AshibaError) as caught:
        preparation.prepare(
            replace(settings, stage="recipes"), environ=conan.environment
        )
    error = caught.value
    assert error.operation == "read recipe lock"
    assert "sdk" in error.reason
    assert first in error.reason and second in error.reason
    assert "lock" in error.next_action and "recipes.names" in error.next_action
    assert not any(command[1] in ("export", "install") for command in calls)


@pytest.mark.req("SP-ASHIBA-018")
@pytest.mark.req("SP-ASHIBA-012")
def test_recipe_stage_accepts_one_reference_repeated_across_lock_groups(
    tmp_path, conan
):
    """One exact recipe in two contexts remains a single unambiguous export."""
    reference = export_fixture(tmp_path, conan)
    settings = settings_fixture(
        tmp_path,
        {"requires": [reference + "%123"], "build_requires": [reference + "%456"]},
        archive=archive_fixture(tmp_path),
    )
    result = preparation.prepare(
        replace(settings, stage="recipes"), environ=conan.environment
    )
    assert result.recipe_references == (reference,)
    assert dict(result.recipe_folders) == {"sdk": conan.recipe_folder(reference)}
