"""Stage a signed archive in a private spool without running any archive code."""

import argparse
import os
from pathlib import Path, PurePosixPath
import shutil
import stat
import tarfile
import tempfile

from staging.verify_ui_release import MAX_ARCHIVE, verify_release

MAX_FILES = 4000
MAX_EXPANDED = 128 * 1024 * 1024
REQUIRED = {"staging/Dockerfile", "staging/compose.yml", "demo_web/neuroday.html"}


def _copy_archive(source, target):
    with Path(source).open("rb") as incoming, target.open("xb") as private:
        remaining = MAX_ARCHIVE
        while remaining:
            block = incoming.read(min(remaining, 1024 * 1024))
            if not block:
                return
            private.write(block)
            remaining -= len(block)
        if incoming.read(1):
            raise ValueError("Archive exceeds intake capacity.")


def _unpack(archive, destination):
    destination.mkdir(mode=0o700)
    files = set()
    seen = set()
    expanded = 0
    with tarfile.open(archive, mode="r|gz") as source:
        for index, member in enumerate(source, 1):
            name = PurePosixPath(member.name)
            if (index > MAX_FILES or name.is_absolute() or not name.parts
                    or ".." in name.parts or name in seen or "\\" in member.name
                    or any(ord(char) < 32 or ord(char) == 127 for char in member.name)):
                raise ValueError("Invalid archive layout.")
            seen.add(name)
            target = destination.joinpath(*name.parts)
            if member.isdir():
                if member.size:
                    raise ValueError("Unexpected directory payload.")
                target.mkdir(mode=0o700, parents=True, exist_ok=True)
                continue
            expanded += member.size
            if not member.isfile() or member.issparse() or member.size < 0 or expanded > MAX_EXPANDED:
                raise ValueError("Unsupported archive entry.")
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with source.extractfile(member) as content, target.open("xb") as output:
                shutil.copyfileobj(content, output, length=1024 * 1024)
            target.chmod(0o700 if member.mode & 0o100 else 0o600)
            files.add(name.as_posix())
    if not REQUIRED <= files:
        raise ValueError("Archive lacks required Web release files.")


def stage_release(spool, manifest, signature, archive, public_key, *, last_sequence):
    spool = Path(spool).absolute()
    info = spool.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError("Release spool must be private and owned by the intake service.")
    with tempfile.TemporaryDirectory(prefix=".intake-", dir=spool) as work:
        work = Path(work)
        pinned_archive = work / "candidate.tar.gz"
        _copy_archive(archive, pinned_archive)
        receipt = verify_release(manifest, signature, pinned_archive, public_key, last_sequence=last_sequence)
        unpacked = work / "source"
        _unpack(pinned_archive, unpacked)
        destination = spool / f'{receipt["sequence"]}-{receipt["commit"]}'
        # Claim the name atomically. An existing sealed stage is never replaced.
        destination.mkdir(mode=0o700)
        try:
            unpacked.rename(destination / "source")
        except OSError:
            destination.rmdir()
            raise
    return destination


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("spool", "manifest", "signature", "archive", "public-key"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--last-sequence", required=True, type=int)
    args = parser.parse_args()
    try:
        stage = stage_release(args.spool, args.manifest, args.signature, args.archive,
                              args.public_key, last_sequence=args.last_sequence)
    except (OSError, ValueError, tarfile.TarError):
        parser.exit(1, "Release intake rejected.\n")
    print(stage)


if __name__ == "__main__":
    main()
