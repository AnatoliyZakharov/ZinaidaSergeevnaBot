#!/usr/bin/env python3
"""Prepare the folder of a synthetic Neuroday Web stand.

Usage: staging/prepare.py [folder]; the default is staging/runtime.

Creates the data, certificate and mail folders, the settings for Compose, and the Docker build
context: the files of the current commit. Uncommitted files never reach Docker.

Everything is checked before the first change. Files are opened relative to already checked
folders and without following links, so another file cannot be put in their place.
"""
import grp
import hashlib
import os
import pwd
import shutil
import stat
import subprocess
import sys
import tempfile

REPO = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
MARK = "# Neuroday Web synthetic stand"
FOLDERS = ("data", "tls", "mail")
PAIR = ("dev.key", "dev.crt")
CERTIFICATE_DAYS = "30"
O_FOLDER = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
O_PARENT = O_FOLDER | getattr(os, "O_PATH", 0)  # Linux: a parent may be closed for reading
O_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
O_NEW = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC


class Refused(Exception):
    pass


def check_path(path):
    if not path.startswith("/"):
        raise Refused("Pass an absolute path.")
    if path != os.path.normpath(path) or path == "/" or path.startswith("//"):
        raise Refused("Pass the path without a trailing slash, '.' or '..'.")
    # Compose reads the path from .env and from "source:target": these characters change its meaning.
    if path != path.strip() or any(char in "\"'$#:\\`" or not char.isprintable() for char in path):
        raise Refused("Unsupported character in the path.")


def private_group(group):
    """Many Linux systems give a user a group of their own and make folders writable for it."""
    user = pwd.getpwuid(os.getuid())
    try:
        entry = grp.getgrgid(group)
    except KeyError:
        return False
    members = {*entry.gr_mem, *(other.pw_name for other in pwd.getpwall() if other.pw_gid == group)}
    return group == user.pw_gid and entry.gr_name == user.pw_name and members <= {user.pw_name}


def open_parent(path):
    """Walk from / to the parent folder. A link on the way is refused, not followed."""
    parent = os.open("/", O_PARENT)
    for name in path.split("/")[1:-1]:
        try:
            child = os.open(name, O_PARENT, dir_fd=parent)
        except OSError as error:
            raise Refused(f"Not a real folder in the path: {name} ({error.strerror}).") from None
        finally:
            os.close(parent)
        parent = child
        # Compose opens the path again later: nobody else may be able to put another folder in its place.
        info = os.fstat(parent)
        others = info.st_mode & stat.S_IWOTH or info.st_mode & stat.S_IWGRP and not private_group(info.st_gid)
        if info.st_uid not in (0, os.getuid()) or others and not info.st_mode & stat.S_ISVTX:
            raise Refused(f"Other users can replace files in this part of the path: {name}")
    return parent


def lookup(name, folder):
    try:
        return os.stat(name, dir_fd=folder, follow_symlinks=False)
    except FileNotFoundError:
        return None


def open_own(name, folder, *, directory):
    """Open an existing entry only if it is ours, of the expected type and has no second name."""
    try:
        opened = os.open(name, O_FOLDER if directory else O_FILE, dir_fd=folder)
    except OSError as error:
        raise Refused(f"Unexpected entry: {name} ({error.strerror}).") from None
    info = os.fstat(opened)
    expected = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if not expected or info.st_uid != os.getuid():
        os.close(opened)
        raise Refused(f"Not an ordinary file or folder of this user, or it has a hard link: {name}")
    return opened


def check_stand(root):
    """Refuse before any change unless the folder is empty or was prepared by this script."""
    try:
        content = os.listdir(root)
    except OSError as error:  # an unreadable folder is not an empty one
        raise Refused(f"The folder cannot be read ({error.strerror}).") from None
    if not content:
        return
    if ".env" not in content:
        raise Refused("Not a stand folder, it will not be changed.")
    with os.fdopen(open_own(".env", root, directory=False), encoding="utf-8", errors="replace") as file:
        if file.readline().rstrip("\n") != MARK:
            raise Refused("Not a stand folder, it will not be changed.")
    for name in (*FOLDERS, "context"):
        if lookup(name, root) is None:
            continue
        folder = open_own(name, root, directory=True)
        try:
            if name == "tls":
                present = [file for file in PAIR if lookup(file, folder) is not None]
                for file in present:
                    os.close(open_own(file, folder, directory=False))
                if len(present) == 1:
                    raise Refused("Incomplete certificate pair. Move it aside before a new one is made.")
        finally:
            os.close(folder)


def write_new(name, content, folder):
    with os.fdopen(os.open(name, O_NEW, 0o600, dir_fd=folder), "wb") as file:
        file.write(content)
        file.flush()
        os.fsync(file.fileno())


def write_settings(path, root):
    """A new file takes the place of .env at once: the old one is never written to."""
    text = f"{MARK}\nZINA_UID={os.getuid()}\nZINA_GID={os.getgid()}\nZINA_RUNTIME={path}\n"
    temporary = f".env.{os.urandom(8).hex()}"
    write_new(temporary, text.encode(), root)
    try:
        os.replace(temporary, ".env", src_dir_fd=root, dst_dir_fd=root)
    except OSError:
        os.unlink(temporary, dir_fd=root)
        raise


def prepare_folders(root):
    os.fchmod(root, 0o700)
    for name in FOLDERS:
        if lookup(name, root) is None:
            os.mkdir(name, 0o700, dir_fd=root)
        folder = open_own(name, root, directory=True)
        try:
            os.fchmod(folder, 0o700)
            if name == "tls":
                prepare_certificate(folder)
        finally:
            os.close(folder)


def prepare_certificate(folder):
    if lookup(PAIR[0], folder) is None and lookup(PAIR[1], folder) is None:
        with tempfile.TemporaryDirectory() as temporary:
            key, certificate = (os.path.join(temporary, name) for name in PAIR)
            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", CERTIFICATE_DAYS,
                            "-keyout", key, "-out", certificate, "-subj", "/CN=127.0.0.1",
                            "-addext", "subjectAltName=IP:127.0.0.1"],
                           check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            for name, path in zip(PAIR, (key, certificate)):
                with open(path, "rb") as file:
                    write_new(name, file.read(), folder)
    for name in PAIR:
        opened = open_own(name, folder, directory=False)
        try:
            os.fchmod(opened, 0o600)
        finally:
            os.close(opened)


def git(*arguments, **options):
    environment = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    return subprocess.run(["git", "-C", REPO, "-c", "core.quotePath=false", *arguments],
                          check=True, env=environment, stdout=subprocess.PIPE, **options).stdout


def committed_files():
    if os.path.realpath(git("rev-parse", "--show-toplevel").decode().strip()) != REPO:
        raise Refused("staging/prepare.py is not in its own repository.")
    rows = (row.split("\t", 1) for row in git("ls-tree", "-r", "-z", "HEAD").decode().split("\0") if row)
    return {name: description.split()[2] for description, name in rows}


def blob_id(path, like):
    """The id git gives to this content: it proves that the file is the committed one."""
    if os.path.islink(path):
        content = os.fsencode(os.readlink(path))
    else:
        with open(path, "rb") as file:
            content = file.read()
    return hashlib.new("sha1" if len(like) == 40 else "sha256", b"blob %d\0" % len(content) + content).hexdigest()


def prepare_context(root):
    """Replace the build context with the files of the current commit and compare the result."""
    os.fchdir(root)
    if os.path.lexists("context"):  # first: after a failure there must be nothing to build from
        shutil.rmtree("context")
    expected = committed_files()
    archive = git("archive", "--format=tar", "HEAD")
    temporary = f"context.{os.urandom(8).hex()}"
    os.mkdir(temporary, 0o700)
    try:
        # The files of the image must be readable for the user of the container.
        subprocess.run(["tar", "-xf", "-", "-C", temporary], input=archive, check=True, umask=0o022)
        names = {os.path.relpath(os.path.join(folder, name), temporary)
                 for folder, folders, files in os.walk(temporary)
                 for name in files + [item for item in folders if os.path.islink(os.path.join(folder, item))]}
        different = names ^ expected.keys() or {
            name for name in names if blob_id(os.path.join(temporary, name), expected[name]) != expected[name]}
        if different:
            raise Refused(f"The build context differs from the commit: {sorted(different)[:5]}")
        os.chmod(temporary, 0o755)
        os.rename(temporary, "context")
    finally:
        if os.path.lexists(temporary):
            shutil.rmtree(temporary)


def main(arguments):
    if os.getuid() == 0:
        raise Refused("Run without sudo, as an ordinary user.")
    if len(arguments) > 1:
        raise Refused("Pass one folder at most.")
    path = arguments[0] if arguments else os.path.join(REPO, "staging", "runtime")
    check_path(path)
    os.umask(0o077)
    parent = open_parent(path)
    name = os.path.basename(path)
    if lookup(name, parent) is None:
        os.mkdir(name, 0o700, dir_fd=parent)
    root = open_own(name, parent, directory=True)
    check_stand(root)
    write_settings(path, root)  # first: an interrupted run leaves a folder that can be prepared again
    prepare_folders(root)
    prepare_context(root)
    print(f"Prepared: {path}")


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except Refused as error:
        sys.exit(f"Refused: {error}")
    except subprocess.CalledProcessError as error:
        sys.exit(f"Failed: {error.cmd[0]}")
