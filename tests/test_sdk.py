"""SDK archives use consumer-selected files and reproducible metadata."""

import gzip
import hashlib
import json
import tarfile

import pytest

from ashiba.errors import AshibaError
from ashiba.sdk import build_archive


@pytest.mark.req("SP-ASHIBA-006")
@pytest.mark.req("SP-ASHIBA-003")
def test_archive_preserves_consumer_files_and_metadata_with_fixed_headers(tmp_path):
    """Selected SDK files and consumer metadata survive with stable permissions."""
    metadata = {"url": "https://example.invalid/sdk.tar.gz", "abi": {"major": 7}}
    files = {
        "sdk.json": json.dumps(metadata).encode(),
        "include/widget.h": b"int widget(void);\n",
        "lib/library.so": b"\x7fELFconsumer-library",
        "bin/helper": b"#!/bin/sh\nexit 0\n",
        "licenses/LICENSE": b"Consumer license\n",
    }
    output = tmp_path / "first" / "sdk.tar.gz"
    assert build_archive(output, files, executable=("bin/helper",)) == output
    with tarfile.open(output) as archive:
        members = archive.getmembers()
        assert [member.name for member in members] == sorted(files)
        for member in members:
            assert member.isfile()
            assert member.size == len(files[member.name])
            assert archive.extractfile(member).read() == files[member.name]
            assert (member.mtime, member.uid, member.gid) == (0, 0, 0)
            assert (member.uname, member.gname) == ("", "")
            assert member.mode == (0o755 if member.name == "bin/helper" else 0o644)
    header = output.read_bytes()[:10]
    assert header[:4] == b"\x1f\x8b\x08\x00"  # No gzip filename or extra fields.
    assert header[4:8] == b"\x00" * 4
    assert header[8:] == b"\x02\xff"  # Fixed compression level and OS field.


@pytest.mark.req("SP-ASHIBA-006")
def test_archive_bytes_do_not_depend_on_mapping_order_or_output_name(tmp_path):
    """Repeated builds of the same members have identical bytes and checksums."""
    # A long Unicode name exercises deterministic PAX extended headers too.
    files = {"include/" + "長" * 60 + ".h": b"header", "a": b"", "z": b"last"}
    first = build_archive(tmp_path / "one.tar.gz", files)
    second = build_archive(
        tmp_path / "elsewhere" / "two.tar.gz", dict(reversed(files.items()))
    )
    assert first.read_bytes() == second.read_bytes()
    assert (
        hashlib.sha256(first.read_bytes()).digest()
        == hashlib.sha256(second.read_bytes()).digest()
    )
    assert gzip.decompress(first.read_bytes()).startswith(b"a\0")


@pytest.mark.req("SP-ASHIBA-006")
@pytest.mark.parametrize(
    "name",
    [
        "/absolute.h",
        "../outside.h",
        "include/../outside.h",
        "C:/sdk.h",
        "C:sdk.h",
        "a\\b.h",
        "",
        ".",
        "nul\0.h",
    ],
)
def test_unsafe_member_names_fail_before_touching_the_output(tmp_path, name):
    """An invalid member path cannot create or truncate a release archive."""
    output = tmp_path / "sdk.tar.gz"
    output.write_bytes(b"previous archive")
    with pytest.raises(AshibaError) as failure:
        build_archive(output, {"include/good.h": b"good", name: b"bad"})
    assert output.read_bytes() == b"previous archive"
    assert "archive" in failure.value.operation.lower()
    assert "relative" in failure.value.next_action.lower()


@pytest.mark.req("SP-ASHIBA-006")
def test_archive_write_failure_explains_the_operation_and_next_action(tmp_path):
    """An unusable destination produces an actionable ashiba failure."""
    blocked = tmp_path / "file"
    blocked.write_bytes(b"not a directory")
    with pytest.raises(AshibaError) as failure:
        build_archive(blocked / "sdk.tar.gz", {"include/api.h": b"header"})
    assert failure.value.operation == "build SDK archive"
    assert failure.value.next_action
    assert isinstance(failure.value.__cause__, OSError)


@pytest.mark.req("SP-ASHIBA-006")
@pytest.mark.parametrize("contents", ["not bytes", None])
def test_invalid_member_contents_do_not_truncate_the_archive(tmp_path, contents):
    """Consumer files must contain bytes before an output is opened."""
    output = tmp_path / "sdk.tar.gz"
    output.write_bytes(b"previous archive")
    with pytest.raises(AshibaError) as failure:
        build_archive(output, {"include/api.h": contents})
    assert output.read_bytes() == b"previous archive"
    assert "bytes" in failure.value.next_action
