"""Stub generation runs consumer tools while DLL registrations are active."""

import json
import os
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

from ashiba.errors import AshibaError
from ashiba.stubs import generate_stubs


def write_generator(tmp_path, monkeypatch, source):
    """Supply a small real module at the external generator boundary."""
    name = "consumer_stub_generator"
    (tmp_path / f"{name}.py").write_text(source, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    return name


@pytest.mark.req("SP-ASHIBA-006")
@pytest.mark.req("SP-ASHIBA-003")
def test_consumer_generator_receives_arguments_after_consumer_validation(
    tmp_path, monkeypatch
):
    """The caller chooses the generator, module, output and native validation."""
    generator = write_generator(
        tmp_path,
        monkeypatch,
        "import json, sys\nfrom pathlib import Path\n"
        "assert __name__ == '__main__'\n"
        "assert Path(sys.argv[3]).read_text() == 'verified native library'\n"
        "Path(sys.argv[2]).write_text('def answer() -> int: ...\\n')\n"
        "Path(sys.argv[4]).write_text(json.dumps(sys.argv[1:]))\n",
    )
    output, proof, observed = (
        tmp_path / name for name in ("widget.pyi", "proof", "args.json")
    )
    arguments = ["consumer._native", str(output), str(proof), str(observed)]
    original_argv = sys.argv
    original_values = list(sys.argv)

    def verify_native():
        proof.write_text("verified native library")

    assert (
        generate_stubs(arguments, generator=generator, before_generate=verify_native)
        is None
    )
    assert output.read_text() == "def answer() -> int: ...\n"
    assert json.loads(observed.read_text()) == arguments
    assert sys.argv is original_argv and sys.argv == original_values


@pytest.mark.req("SP-ASHIBA-006")
@pytest.mark.req("SP-ASHIBA-019")
def test_windows_directories_enclose_validation_and_generation(tmp_path, monkeypatch):
    """Build DLL paths remain registered until validation and generation finish."""
    events = []
    active = []
    directories = [tmp_path / "first DLL directory", tmp_path / "second"]
    output = tmp_path / "widget.pyi"

    @contextmanager
    def register(directory):
        events.append(("register", directory))
        active.append(directory)
        marker = Path(directory) / "registered"
        marker.parent.mkdir()
        marker.touch()
        try:
            yield
        finally:
            marker.unlink()
            active.remove(directory)
            events.append(("close", directory))

    generator = write_generator(
        tmp_path,
        monkeypatch,
        "from pathlib import Path\nimport sys\n"
        "assert Path(sys.argv[2]).exists()\n"
        "assert all((Path(p) / 'registered').exists() for p in sys.argv[3:])\n"
        "Path(sys.argv[1]).write_text('class Native: ...\\n')\n",
    )
    proof = tmp_path / "checked"

    def check_libraries():
        assert active == list(map(str, directories))
        assert not output.exists()
        proof.touch()

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "add_dll_directory", register, raising=False)
    generate_stubs(
        [str(output), str(proof), *map(str, directories)],
        generator=generator,
        dll_directories=directories,
        before_generate=check_libraries,
    )
    assert output.read_text() == "class Native: ...\n"
    assert active == []
    assert events == [
        ("register", str(directories[0])),
        ("register", str(directories[1])),
        ("close", str(directories[1])),
        ("close", str(directories[0])),
    ]


@pytest.mark.req("SP-ASHIBA-006")
@pytest.mark.req("SP-ASHIBA-019")
def test_linux_ignores_dll_directories(tmp_path, monkeypatch):
    """The same build input works on Linux without Windows DLL registration."""
    generator = write_generator(
        tmp_path,
        monkeypatch,
        "from pathlib import Path\nimport sys\nPath(sys.argv[1]).touch()\n",
    )

    def reject_registration(directory):
        pytest.fail("Linux must not call add_dll_directory")

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "add_dll_directory", reject_registration, raising=False)
    output = tmp_path / "widget.pyi"
    generate_stubs(
        [str(output)], generator=generator, dll_directories=[tmp_path / "unused"]
    )
    assert output.exists()


@pytest.mark.req("SP-ASHIBA-006")
@pytest.mark.parametrize("code", [None, 0, 2, "cannot inspect native module"])
def test_generator_exit_status_preserves_caller_arguments(tmp_path, monkeypatch, code):
    """Successful exits return; other exits identify stub generation failure."""
    generator = write_generator(
        tmp_path,
        monkeypatch,
        "import sys\nsys.argv = ['changed by generator']\n"
        f"raise SystemExit({code!r})\n",
    )
    original_argv = sys.argv
    original_values = list(sys.argv)
    if code in (None, 0):
        assert generate_stubs([], generator=generator) is None
    else:
        with pytest.raises(AshibaError) as failure:
            generate_stubs([], generator=generator)
        assert "generate stubs" == failure.value.operation
        assert str(code) in failure.value.reason
        assert failure.value.next_action
        assert isinstance(failure.value.__cause__, SystemExit)
    assert sys.argv is original_argv and sys.argv == original_values


@pytest.mark.req("SP-ASHIBA-006")
@pytest.mark.parametrize("stage", ["registration", "validation", "generator"])
def test_failures_close_registered_directories_and_restore_arguments(
    tmp_path, monkeypatch, stage
):
    """A failed registration, product check or tool leaves no active DLL handle."""
    active = []
    directories = [tmp_path / "first", tmp_path / "second"]

    @contextmanager
    def register(directory):
        if stage == "registration" and directory == str(directories[1]):
            raise OSError("cannot register DLL directory")
        active.append(directory)
        try:
            yield
        finally:
            active.remove(directory)

    output = tmp_path / "generated.pyi"
    generator = write_generator(
        tmp_path,
        monkeypatch,
        "from pathlib import Path\nimport sys\n"
        + (
            "raise RuntimeError('generator failed')\n"
            if stage == "generator"
            else "Path(sys.argv[1]).touch()\n"
        ),
    )

    def validate():
        if stage == "validation":
            raise ValueError("native library mismatch")

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "add_dll_directory", register, raising=False)
    original_argv = sys.argv
    original_values = list(sys.argv)
    with pytest.raises(AshibaError) as failure:
        generate_stubs(
            [str(output)],
            generator=generator,
            dll_directories=directories,
            before_generate=validate,
        )
    assert failure.value.operation == "generate stubs"
    assert failure.value.next_action
    assert failure.value.__cause__ is not None
    assert active == []
    assert not output.exists()
    assert sys.argv is original_argv and sys.argv == original_values


@pytest.mark.req("SP-ASHIBA-006")
def test_missing_generator_has_an_actionable_failure():
    """The consumer can correct an unavailable build-time generator."""
    with pytest.raises(AshibaError) as failure:
        generate_stubs([], generator="absent_consumer_generator")
    assert failure.value.operation == "generate stubs"
    assert "absent_consumer_generator" in failure.value.reason
    assert failure.value.next_action


@pytest.mark.req("SP-ASHIBA-006")
def test_default_generator_comes_from_the_consumer_build_environment(
    tmp_path, monkeypatch
):
    """The default runs nanobind.stubgen supplied by the caller's environment."""
    package = tmp_path / "nanobind"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "stubgen.py").write_text(
        "from pathlib import Path\nimport sys\nPath(sys.argv[1]).write_text('stub')\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "nanobind", raising=False)
    output = tmp_path / "default.pyi"
    try:
        generate_stubs([str(output)])
        assert output.read_text() == "stub"
    finally:
        sys.modules.pop("nanobind", None)
