"""File-system helpers for the broker tests: special files and permission checks."""

import contextlib
import logging
import os
import socket
from pathlib import Path

import pytest

LOG = logging.getLogger(__name__)


def make_fifo(path: Path) -> Path:
    os.mkfifo(path)
    return path


def make_socket(path: Path) -> Path:
    """A unix socket file at `path`. It is bound by its bare name from its own directory, as
    `sun_path` is too short (104 bytes on macOS) for the temporary directories of a test run."""
    with contextlib.chdir(path.parent), socket.socket(socket.AF_UNIX) as sock:
        sock.bind(path.name)
    return path


def can_search_denied_directories() -> bool:
    """False for root, which ignores permission bits: tests that rely on EACCES skip then."""
    return os.geteuid() != 0


def remove_chain(parent: Path, name: str) -> None:
    """Remove a chain of directories of any depth (what a test left that `shutil.rmtree` cannot
    take: it recurses). Independent of the code under test, so a failing test leaves nothing.
    Holds one descriptor at a time, whatever the depth (a soft limit of 1024 is common)."""
    try:
        here = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return
    names: list[str] = []
    current = name
    try:
        while True:  # down: open the child, then close the parent; remember only the names
            try:
                child = os.open(current, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=here)
            except OSError:
                break
            os.close(here)
            here = child
            names.append(current)
            try:
                with os.scandir(here) as scan:
                    entries = [entry.name for entry in scan]
            except OSError:  # a level that cannot be listed ends the descent: remove what is open
                LOG.warning(
                    "could not list %s in the chain under %s", current, parent, exc_info=True
                )
                break
            if not entries:
                break
            current = entries[0]
        for each in reversed(names):  # up: step to the parent, then remove the child by name
            try:
                above = os.open("..", os.O_RDONLY | os.O_DIRECTORY, dir_fd=here)
            except OSError:  # cannot climb: the rest of the chain stays, and is named
                LOG.warning(
                    "could not step above %s in the chain under %s", each, parent, exc_info=True
                )
                break
            os.close(here)
            here = above
            try:
                os.rmdir(each, dir_fd=here)
            except OSError:  # cleanup must not mask the failure of the test that called it
                LOG.warning(
                    "could not remove %s from the chain under %s", each, parent, exc_info=True
                )
    finally:
        os.close(here)


def _identity(place: Path | int) -> tuple[int, int]:
    found = os.fstat(place) if isinstance(place, int) else place.stat()
    return found.st_dev, found.st_ino


def fail_listing(monkeypatch: pytest.MonkeyPatch, place: Path, code: int) -> None:
    """Make listing the directory `place` (any way it is reached) fail with `code`. The scan
    lists an open descriptor, so the directory is told by its identity."""
    target = _identity(place)
    real = os.scandir

    def broken(path: int | str) -> object:
        if isinstance(path, int) and _identity(path) == target:
            raise OSError(code, os.strerror(code))
        return real(path)

    monkeypatch.setattr(os, "scandir", broken)


def owned_by_someone_else(monkeypatch: pytest.MonkeyPatch, *places: Path) -> None:
    """Make `os.fstat` and `os.lstat` report another uid for each of `places`: a root-owned
    directory, which a test cannot create. The scan examines the directory it opened, by
    descriptor, and by `lstat` of its name where the open failed or there is no `O_PATH`."""
    targets = {_identity(place) for place in places}
    real_fstat, real_lstat = os.fstat, os.lstat

    def foreign(found: os.stat_result) -> os.stat_result:
        if (found.st_dev, found.st_ino) in targets:
            fields = list(found)
            fields[4] = os.getuid() + 1  # st_uid
            return os.stat_result(fields)
        return found

    def fstat(fd: int) -> os.stat_result:
        return foreign(real_fstat(fd))

    def lstat(path: str, *args: object, **kwargs: object) -> os.stat_result:
        return foreign(real_lstat(path, *args, **kwargs))  # type: ignore[arg-type]  # pass-through

    monkeypatch.setattr(os, "fstat", fstat)
    monkeypatch.setattr(os, "lstat", lstat)


def fail_opening(monkeypatch: pytest.MonkeyPatch, place: Path, code: int) -> None:
    """Make opening the directory `place` (by its name in its parent, or by its path) fail with
    `code`: a FUSE mount that fails at `opendir`, before there is a descriptor to list."""
    target = _identity(place)
    real = os.open

    def broken(path: str, flags: int, *args: int, dir_fd: int | None = None) -> int:
        opened = real(path, flags, *args, dir_fd=dir_fd)
        if flags & os.O_DIRECTORY and _identity(opened) == target:
            os.close(opened)
            raise OSError(code, os.strerror(code))
        return opened

    monkeypatch.setattr(os, "open", broken)
