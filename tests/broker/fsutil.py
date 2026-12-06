"""File-system helpers for the broker tests: special files and permission checks."""

import contextlib
import logging
import os
import socket
import stat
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
            with os.scandir(here) as scan:
                entries = [entry.name for entry in scan]
            if not entries:
                break
            current = entries[0]
        for each in reversed(names):  # up: step to the parent, then remove the child by name
            above = os.open("..", os.O_RDONLY | os.O_DIRECTORY, dir_fd=here)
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


def fail_listing(monkeypatch: pytest.MonkeyPatch, suffix: str, code: int) -> None:
    """Make listing a directory whose path ends in `suffix` fail with `code`."""
    real = os.scandir

    def broken(path: str) -> object:
        if str(path).endswith(suffix):
            raise OSError(code, os.strerror(code))
        return real(path)

    monkeypatch.setattr(os, "scandir", broken)


def owned_by_someone_else(monkeypatch: pytest.MonkeyPatch, *places: Path) -> None:
    """Make `os.stat` report another uid for each of `places`, and for a link to one **when it
    follows the link**: a root-owned directory, which a test cannot create. What `lstat` says
    about a link stays the user's."""
    targets = {os.path.realpath(place) for place in places}
    real = os.stat

    def fake(path: str, *args: object, **kwargs: object) -> os.stat_result:
        found = real(path, *args, **kwargs)  # type: ignore[arg-type]  # pass-through of the call
        follows = kwargs.get("follow_symlinks", True)
        if os.path.realpath(str(path)) in targets and (
            follows or not stat.S_ISLNK(os.lstat(path).st_mode)
        ):
            fields = list(found)
            fields[4] = os.getuid() + 1  # st_uid
            return os.stat_result(fields)
        return found

    monkeypatch.setattr(os, "stat", fake)
