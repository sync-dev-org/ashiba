"""Write SDK archives from files selected and verified by the consumer."""

import gzip
import io
import tarfile
from collections.abc import Collection, Mapping
from pathlib import Path, PurePosixPath, PureWindowsPath

from ashiba.errors import AshibaError

__all__ = ["build_archive"]


def build_archive(
    output: Path,
    files: Mapping[str, bytes],
    *,
    executable: Collection[str] = (),
) -> Path:
    """Write a reproducible tar.gz and return its path.

    ``files`` maps relative POSIX member names to their verified contents. The
    consumer selects files, supplies metadata such as sdk.json, and checks any
    product-specific requirements before calling. Names in ``executable`` get
    mode 0755; other files get 0644, regardless of their contents. File order,
    timestamps, ownership and gzip headers are fixed. The output is overwritten.
    """
    members = dict(files)
    for name, data in members.items():
        if (
            not isinstance(name, str)
            or not name
            or "\0" in name
            or "\\" in name
            or PurePosixPath(name).is_absolute()
            or PureWindowsPath(name).drive
            or any(part in ("", ".", "..") for part in name.split("/"))
        ):
            raise AshibaError(
                "build SDK archive",
                f"unsafe archive member name {name!r}",
                "supply relative POSIX file names without drive prefixes or traversal",
            )
        if not isinstance(data, bytes):
            raise AshibaError(
                "build SDK archive",
                f"archive member {name!r} does not contain bytes",
                "read the selected files as bytes before building the archive",
            )

    output = Path(output)
    executable_names = set(executable)
    try:
        output.parent.mkdir(parents=True, exist_ok=True)
        with (
            output.open("wb") as stream,
            gzip.GzipFile(
                filename="", mode="wb", fileobj=stream, mtime=0, compresslevel=9
            ) as compressed,
            tarfile.open(
                fileobj=compressed, mode="w", format=tarfile.PAX_FORMAT
            ) as archive,
        ):
            for name, data in sorted(members.items()):
                member = tarfile.TarInfo(name)
                member.size = len(data)
                member.mode = 0o755 if name in executable_names else 0o644
                archive.addfile(member, io.BytesIO(data))
    except (OSError, tarfile.TarError) as error:
        raise AshibaError(
            "build SDK archive",
            f"cannot write {output}: {error}",
            "check the output path, write permissions and free space, then retry",
        ) from error
    return output
