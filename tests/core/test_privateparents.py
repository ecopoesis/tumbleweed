"""`create_private_parents`: missing ancestors are 0700, existing ones untouched, links refused."""

import errno
import os
import stat
from collections.abc import Iterator
from pathlib import Path

import pytest

from tumbleweed.broker.errors import PrivateFsError
from tumbleweed.broker.privatefs import open_private_directory as broker_open
from tumbleweed.core.privateparents import create_private_parents
from tumbleweed.history.errors import HistoryRefusedError
from tumbleweed.history.files import open_private_directory as history_open


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.lstat().st_mode)


@pytest.fixture(params=[0o002, 0o022])
def umask(request: pytest.FixtureRequest) -> Iterator[int]:
    value: int = request.param
    before = os.umask(value)
    try:
        yield value
    finally:
        os.umask(before)


def test_missing_parents_are_0700_whatever_the_umask(tmp_path: Path, umask: int) -> None:
    # Kills: Path.mkdir(parents=True), or mkdir without mode 0o700 (0775 under umask 002).
    create_private_parents(tmp_path / "a" / "b" / "c" / "leaf")

    assert [_mode(tmp_path / n) for n in ("a", "a/b", "a/b/c")] == [0o700] * 3
    assert not (tmp_path / "a/b/c/leaf").exists()


def test_a_restrictive_umask_does_not_strip_bits_we_need(tmp_path: Path) -> None:
    # Kills: dropping the fchmod after mkdir (umask 0277 would leave 0500).
    before = os.umask(0o277)
    try:
        create_private_parents(tmp_path / "a" / "b" / "leaf")
    finally:
        os.umask(before)

    assert _mode(tmp_path / "a") == 0o700
    assert _mode(tmp_path / "a/b") == 0o700


def test_an_existing_parent_keeps_its_mode(tmp_path: Path, umask: int) -> None:
    # Kills: a chmod of every ancestor, existing ones included.
    existing = tmp_path / "share"
    existing.mkdir()
    existing.chmod(0o755)

    create_private_parents(existing / "new" / "leaf")

    assert _mode(existing) == 0o755
    assert _mode(existing / "new") == 0o700


def test_nothing_missing_changes_nothing(tmp_path: Path) -> None:
    existing = tmp_path / "share"
    existing.mkdir()
    existing.chmod(0o750)

    create_private_parents(existing / "leaf")

    assert _mode(existing) == 0o750
    assert not (existing / "leaf").exists()


def test_a_directory_raced_in_by_someone_else_is_entered_not_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Kills: fchmod of a directory we did not create (the `created` flag).
    real_mkdir = os.mkdir

    def racing(name: str, mode: int = 0o777, *, dir_fd: int | None = None) -> None:
        if name == "a":
            real_mkdir(name, 0o755, dir_fd=dir_fd)
            os.chmod(name, 0o755, dir_fd=dir_fd)  # noqa: S103 - the mode under test
        real_mkdir(name, mode, dir_fd=dir_fd)  # now FileExistsError

    monkeypatch.setattr(os, "mkdir", racing)

    create_private_parents(tmp_path / "a" / "leaf")

    assert _mode(tmp_path / "a") == 0o755


def test_a_link_planted_where_a_parent_is_made_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Kills: opening the new level without O_NOFOLLOW (or by path).
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    elsewhere.chmod(0o755)
    real_mkdir = os.mkdir

    def racing(name: str, mode: int = 0o777, *, dir_fd: int | None = None) -> None:
        if name == "a":
            os.symlink(elsewhere, name, dir_fd=dir_fd)
        real_mkdir(name, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "mkdir", racing)

    with pytest.raises(OSError) as raised:  # noqa: PT011 - the errno is asserted next
        create_private_parents(tmp_path / "a" / "b" / "leaf")

    assert raised.value.errno in {errno.ELOOP, errno.ENOTDIR}  # which one depends on the kernel
    assert list(elsewhere.iterdir()) == []
    assert _mode(elsewhere) == 0o755


def test_a_file_where_a_parent_must_be_is_refused(tmp_path: Path) -> None:
    (tmp_path / "a").write_text("x")

    with pytest.raises(OSError) as raised:  # noqa: PT011 - the errno is asserted next
        create_private_parents(tmp_path / "a" / "b" / "leaf")

    assert raised.value.errno == errno.ENOTDIR


@pytest.mark.parametrize("opener", ["broker", "history"])
def test_the_openers_make_missing_parents_0700(tmp_path: Path, umask: int, opener: str) -> None:
    # Kills: either caller going back to Path.mkdir(parents=True).
    base = tmp_path / "x" / "y" / "data"
    target = base / "tumbleweed" / "shell"
    descriptor = history_open(target) if opener == "history" else broker_open(target)
    os.close(descriptor)

    for directory in (tmp_path / "x", tmp_path / "x/y", base, base / "tumbleweed", target):
        assert _mode(directory) == 0o700, directory


def test_the_broker_opener_leaves_an_existing_parent_and_refuses_a_linked_leaf(
    tmp_path: Path, umask: int
) -> None:
    # Kills: chmod of existing parents; the leaf's O_NOFOLLOW refusal being lost.
    share = tmp_path / "share"
    share.mkdir()
    share.chmod(0o755)
    os.close(broker_open(share / "broker"))
    assert _mode(share) == 0o755
    assert _mode(share / "broker") == 0o700

    (share / "link").symlink_to(share / "broker")
    with pytest.raises(PrivateFsError):
        broker_open(share / "link")


def test_the_broker_opener_refuses_a_link_raced_in_as_a_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    real_mkdir = os.mkdir

    def racing(name: str, mode: int = 0o777, *, dir_fd: int | None = None) -> None:
        if name == "a":
            os.symlink(elsewhere, name, dir_fd=dir_fd)
        real_mkdir(name, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "mkdir", racing)

    with pytest.raises(PrivateFsError):
        broker_open(tmp_path / "a" / "broker")
    assert list(elsewhere.iterdir()) == []


def test_the_history_opener_refuses_a_linked_tumbleweed(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    (tmp_path / "tumbleweed").symlink_to(real)

    with pytest.raises(HistoryRefusedError):
        history_open(tmp_path / "tumbleweed" / "shell")


def test_a_level_swapped_for_a_link_after_it_is_made_is_not_entered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Kills: opening each level by its full path instead of relative to the descriptor above.
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    real_mkdir = os.mkdir

    def swapping(name: str, mode: int = 0o777, *, dir_fd: int | None = None) -> None:
        real_mkdir(name, mode, dir_fd=dir_fd)
        if name == "a":
            os.rename(name, "a.gone", src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            os.symlink(elsewhere, name, dir_fd=dir_fd)

    monkeypatch.setattr(os, "mkdir", swapping)

    with pytest.raises(OSError) as raised:  # noqa: PT011 - the errno is asserted next
        create_private_parents(tmp_path / "a" / "b" / "leaf")

    assert raised.value.errno in {errno.ELOOP, errno.ENOTDIR}
    assert list(elsewhere.iterdir()) == []


def test_a_linked_deepest_existing_ancestor_is_followed(tmp_path: Path, umask: int) -> None:
    # Pins the documented choice (a user's own link such as ~/.local is followed). Kills: opening
    # the deepest existing ancestor with O_NOFOLLOW.
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "link").symlink_to(real)

    create_private_parents(tmp_path / "link" / "a" / "leaf")

    assert _mode(real / "a") == 0o700


@pytest.mark.skipif(not Path("/proc/self/fd").is_dir(), reason="needs /proc/self/fd")
class TestNoDescriptorLeaks:
    @staticmethod
    def _open_descriptors() -> int:
        return len(list(Path("/proc/self/fd").iterdir()))

    def test_a_successful_call_leaks_none(self, tmp_path: Path) -> None:
        # Kills: dropping the close of each level's descriptor.
        before = self._open_descriptors()
        create_private_parents(tmp_path / "a" / "b" / "c" / "leaf")
        assert self._open_descriptors() == before

    def test_refused_calls_leak_none(self, tmp_path: Path) -> None:
        (tmp_path / "file").write_text("x")
        before = self._open_descriptors()
        with pytest.raises(OSError):  # noqa: PT011 - any refusal
            create_private_parents(tmp_path / "file" / "a" / "leaf")
        (tmp_path / "x").mkdir()
        (tmp_path / "x" / "real").mkdir()
        (tmp_path / "x" / "link").symlink_to(tmp_path / "x" / "real")
        create_private_parents(tmp_path / "x" / "link" / "a" / "leaf")  # followed, then closed
        assert self._open_descriptors() == before


def test_an_earlier_level_swapped_for_a_link_does_not_redirect_later_levels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Kills: opening a level by its full path (which walks the swapped link) instead of relative
    # to the descriptor of the level above: `c` would be made in `elsewhere/b`.
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "b").mkdir(parents=True)
    real_mkdir = os.mkdir

    def swapping(name: str, mode: int = 0o777, *, dir_fd: int | None = None) -> None:
        if name == "b":
            os.rename("a", "a.gone", src_dir_fd=dir_fd2, dst_dir_fd=dir_fd2)
            os.symlink(elsewhere, "a", dir_fd=dir_fd2)
        real_mkdir(name, mode, dir_fd=dir_fd)

    dir_fd2 = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    monkeypatch.setattr(os, "mkdir", swapping)
    try:
        create_private_parents(tmp_path / "a" / "b" / "c" / "leaf")
    finally:
        os.close(dir_fd2)

    assert list((elsewhere / "b").iterdir()) == []
    assert _mode(tmp_path / "a.gone" / "b" / "c") == 0o700
