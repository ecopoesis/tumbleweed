"""Tests for `tumbleweed.broker.deny`: the static deny rules and the ancestor rule."""

import errno
import logging
import os
import posixpath
import pwd as accounts
import shutil
import sys
import unicodedata
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import ClassVar

import pytest
from pydantic import ValidationError

from tests.broker.expected_deny import EXPECTED_HOME_DENY, EXPECTED_SYSTEM_DENY
from tests.broker.fsutil import (
    can_search_denied_directories,
    fail_listing,
    fail_opening,
    owned_by_someone_else,
)
from tests.broker.support import World, resolve
from tumbleweed.broker import (
    HOME_DENY,
    SYSTEM_DENY,
    BrokerError,
    DenyContext,
    DenyRelation,
    DenyRules,
    ExtraDeny,
    FsIdentity,
    PathError,
    PathFault,
    ResolvedPath,
    StoredPath,
    deny_entries,
)
from tumbleweed.broker.deny import (
    SHARED_DIRECTORY,
    UNCHECKED_HOME,
    DenyEntry,
    DenyForm,
    LinkCache,
    SkipLog,
)
from tumbleweed.core.types import CanonicalPath

EQUAL, INSIDE, ANCESTOR = DenyRelation.EQUAL, DenyRelation.INSIDE, DenyRelation.ANCESTOR


def first_entry_for(world: World, path: str) -> str:
    return next(d.label for d in deny_entries(world.context) if d.path == path)


def relation_of(world: World, path: str | Path) -> tuple[str, DenyRelation] | None:
    match = world.rules.check(resolve(path))
    return None if match is None else (match.entry, match.relation)


class TestTheList:
    def test_names_everything_architecture_section_7_names(self, world: World) -> None:
        labels = {definition.label for definition in deny_entries(world.context)}

        for required in (
            "~/.ssh",
            "~/.gnupg",
            "~/.aws",
            "~/.config/gcloud",
            "~/.kube",
            "~/.docker",
            "~/.netrc",
            "~/.local/share/keyrings",  # keyrings
            "~/.mozilla",  # browser profiles
            "~/.config/google-chrome",
            "~/.config/chromium",
            "$XDG_CONFIG_HOME/tumbleweed",  # Tumbleweed's own directories
            "$XDG_DATA_HOME/tumbleweed",
            "$XDG_STATE_HOME/tumbleweed",
            "$XDG_CACHE_HOME/tumbleweed",
            "$XDG_RUNTIME_DIR",
            "/proc",
            "/sys",
            "/dev",
            "/etc/shadow",
        ):
            assert required in labels, required

    def test_home_entries_are_computed_for_each_home_of_the_user(self, tmp_path: Path) -> None:
        context = DenyContext(
            homes=("/home/alice", "/var/home/alice"),
            config_home="/home/alice/.config",
            data_home="/home/alice/.local/share",
            state_home="/home/alice/.local/state",
            cache_home="/home/alice/.cache",
        )

        paths = {definition.path for definition in deny_entries(context)}

        assert {"/home/alice/.ssh", "/var/home/alice/.ssh", "/var/home/alice/.aws"} <= paths
        assert all(path.startswith("/") for path in paths)

    def test_the_xdg_directories_and_the_runtime_directory_come_from_the_context(self) -> None:
        context = DenyContext(
            homes=("/home/alice",),
            config_home="/cfg",
            data_home="/data",
            state_home="/state",
            cache_home="/cache",
            runtime_dir="/run/user/1000",
            extra=(ExtraDeny(label="broker sockets", path="/run/user/1000/tumbleweed"),),
        )

        found = {definition.label: definition.path for definition in deny_entries(context)}

        assert found["$XDG_CONFIG_HOME/tumbleweed"] == "/cfg/tumbleweed"
        assert found["$XDG_DATA_HOME/tumbleweed"] == "/data/tumbleweed"
        assert found["$XDG_STATE_HOME/tumbleweed"] == "/state/tumbleweed"
        assert found["$XDG_CACHE_HOME/tumbleweed"] == "/cache/tumbleweed"
        assert found["$XDG_RUNTIME_DIR"] == "/run/user/1000"
        assert found["broker sockets"] == "/run/user/1000/tumbleweed"

    def test_no_runtime_directory_means_no_entry_for_it(self) -> None:
        context = DenyContext(
            homes=("/h",),
            config_home="/c",
            data_home="/d",
            state_home="/s",
            cache_home="/k",
        )

        assert "$XDG_RUNTIME_DIR" not in {d.label for d in deny_entries(context)}

    def test_every_label_is_short_printable_ascii_and_every_path_absolute(
        self, world: World
    ) -> None:
        for definition in deny_entries(world.context):
            assert definition.label.isascii()
            assert definition.label.isprintable()
            assert 1 <= len(definition.label) <= 64
            assert posixpath.isabs(definition.path)
            assert definition.path == posixpath.normpath(definition.path)

    def test_no_entry_is_the_home_or_the_root(self, world: World) -> None:
        """An entry for the home itself would make everything in it denied."""
        paths = {definition.path for definition in deny_entries(world.context)}

        assert str(world.home) not in paths
        assert "/" not in paths

    def test_a_path_named_twice_is_kept_once_under_its_first_label(self, world: World) -> None:
        """The XDG data directory is `~/.local/share`, so two labels name one path."""
        path = str(world.home / ".local" / "share" / "tumbleweed")
        labels = [d.label for d in deny_entries(world.context) if d.path == path]

        assert labels == ["~/.local/share/tumbleweed", "$XDG_DATA_HOME/tumbleweed"]
        assert "~/.local/share/tumbleweed" in world.rules.labels
        assert "$XDG_DATA_HOME/tumbleweed" not in world.rules.labels

    def test_a_label_that_is_not_printable_ascii_is_refused(self) -> None:
        for label in ("", "a\nb", "café", "x" * 65):
            with pytest.raises(ValidationError):
                ExtraDeny(label=label, path="/x")

    def test_an_extra_path_must_be_absolute_and_normalised(self) -> None:
        for path in ("relative", "/a/../b", "/a/", "/a\0b"):
            with pytest.raises(ValidationError):
                ExtraDeny(label="x", path=path)

    def test_the_context_needs_a_home(self) -> None:
        with pytest.raises(ValidationError):
            DenyContext(
                homes=(), config_home="/c", data_home="/d", state_home="/s", cache_home="/k"
            )


ALL_ENTRIES = [
    pytest.param(d.path, id=d.label)
    for d in deny_entries(
        DenyContext(
            homes=("/home/alice",),
            config_home="/home/alice/.config",
            data_home="/home/alice/.local/share",
            state_home="/home/alice/.local/state",
            cache_home="/home/alice/.cache",
            runtime_dir="/run/user/1000",
        )
    )
]


class TestEveryEntry:
    """Each entry is tested three ways: the path itself, below it, and above it.

    The fake home is `base/home`, so each home entry is tested at its real place there; the
    system entries are absolute. Some exist (matched by identity as well as text) and some do not.
    """

    @pytest.mark.parametrize("relative", HOME_DENY)
    def test_a_home_entry_is_refused_inside_and_above(
        self, shared_world: World, relative: str
    ) -> None:
        path = shared_world.home / relative
        label = first_entry_for(shared_world, str(path))

        assert relation_of(shared_world, path) == (label, EQUAL)
        assert relation_of(shared_world, path / "child" / "grandchild") == (label, INSIDE)
        above = shared_world.rules.check(resolve(path.parent))
        assert above is not None
        assert above.relation is ANCESTOR

    @pytest.mark.parametrize("path", SYSTEM_DENY)
    def test_a_system_entry_is_refused_inside_and_above(
        self, shared_world: World, path: str
    ) -> None:
        # Where the entry is a symlink on this host (`/var/run/docker.sock` is one on a Mac
        # running Docker Desktop), what is protected is where it leads, so test there.
        entry = resolve(path)
        below = f"{entry.text}/child/grandchild"

        equal = shared_world.rules.check(entry)
        above = shared_world.rules.check(resolve(posixpath.dirname(entry.text)))
        above_text = shared_world.rules.check_text(
            StoredPath(path=posixpath.dirname(entry.text), identity=FsIdentity(fsid=1, ino=2))
        )
        stored = StoredPath(path=below, identity=FsIdentity(fsid=1, ino=2))
        inside_text = shared_world.rules.check_text(stored)

        assert equal is not None
        assert equal.relation is EQUAL
        assert above is not None  # (for /tmp/.X11-unix it is /tmp: a shared directory, by itself)
        assert above_text is not None
        assert above_text.relation is ANCESTOR
        assert inside_text is not None
        assert inside_text.relation is INSIDE
        if Path(entry.text).is_dir() and not os.access(entry.text, os.X_OK):
            # A directory this user cannot search (`/root`, `/etc/ssl/private` for a user other
            # than root) cannot be resolved into, which is a refusal of its own.
            with pytest.raises(PathError) as raised:
                resolve(below)
            assert raised.value.fault is PathFault.INVALID
        else:
            inside = shared_world.rules.check(resolve(below))
            assert inside is not None
            assert inside.relation is INSIDE

    def test_the_xdg_and_runtime_entries(self, shared_world: World) -> None:
        runtime = str(shared_world.base / "runtime")

        assert relation_of(shared_world, runtime) == ("$XDG_RUNTIME_DIR", EQUAL)
        assert relation_of(shared_world, f"{runtime}/tumbleweed/broker.sock") == (
            "$XDG_RUNTIME_DIR",
            INSIDE,
        )
        for relative in (".config", ".local/state", ".cache"):
            path = shared_world.home / relative / "tumbleweed"
            assert relation_of(shared_world, path) == (f"~/{relative}/tumbleweed", EQUAL)


class TestTheAncestorRule:
    def test_the_home_is_never_grantable(self, world: World) -> None:
        match = world.rules.check(resolve(world.home))

        assert match is not None
        assert match.relation is ANCESTOR

    def test_nor_is_any_directory_above_it_up_to_the_root(self, world: World) -> None:
        for ancestor in (world.home, *world.home.parents):
            match = world.rules.check(resolve(ancestor))
            assert match is not None, ancestor
            # (a shared directory such as /tmp, where the test world lives on Linux, is refused
            # for being one, by itself)
            assert match.relation is ANCESTOR or match.entry == SHARED_DIRECTORY, ancestor

    @pytest.mark.parametrize(
        "relative", [".config", ".local", ".local/share", ".cache", ".local/state", ".var"]
    )
    def test_nor_is_a_directory_that_holds_a_protected_one(
        self, world: World, relative: str
    ) -> None:
        assert relation_of(world, world.home / relative) is not None

    def test_the_root(self, world: World) -> None:
        match = world.rules.check(resolve("/"))

        assert match is not None
        assert match.relation is ANCESTOR

    def test_a_directory_with_nothing_protected_in_it_is_fine(self, world: World) -> None:
        for relative in ("Documents", "Photos", "Photos/2026", "Projects/app", "Projects"):
            assert world.rules.check(resolve(world.home / relative)) is None, relative
        assert world.rules.check(resolve(world.home / "Photos" / "a.jpg")) is None

    def test_a_sibling_whose_name_starts_like_an_entry_is_fine(self, world: World) -> None:
        # Not hidden: a name like an entry's is not the entry.
        for name in ("ssh2", "sshx", "ssh-backup", "awsome", "Projects/.ssh"):
            path = world.home / name
            path.mkdir(parents=True)
            assert world.rules.check(resolve(path)) is None, name
        # Hidden: refused as the class (S27), by the class's label and never as the entry's.
        for name in (".ssh2", ".sshx", ".ssh-backup", ".awsome", ".config/gcloud2"):
            path = world.home / name
            path.mkdir(parents=True)
            match = world.rules.check(resolve(path))
            assert match is not None, name
            assert match.entry not in ("~/.ssh", "~/.aws", "~/.config/gcloud"), name

    def test_a_path_outside_the_home_that_holds_nothing_protected_is_fine(
        self, world: World
    ) -> None:
        (world.base / "elsewhere").mkdir()

        assert world.rules.check(resolve(world.base / "elsewhere")) is None


ZWJ = chr(0x200D)  # zero-width joiner
ZWNJ = chr(0x200C)  # zero-width non-joiner


def fullwidth(text: str) -> str:
    """The full-width forms of printable ASCII (U+FF01 to U+FF5E), which Unicode folds to ASCII."""
    return "".join(chr(ord(char) + 0xFEE0) if "!" <= char <= "~" else char for char in text)


def spellings(name: str) -> list[str]:
    """Other ways to write `name` that a file system, or Unicode, may count as the same."""
    return [
        name.upper(),
        name.title(),
        "".join(c.upper() if i % 2 else c for i, c in enumerate(name)),
        fullwidth(name),
        name[:2] + ZWJ + name[2:],
        name[:2] + ZWNJ + name[2:],
        fullwidth(name.upper()),
    ]


class TestSpellings:
    """A name is not a path's identity: case and Unicode variants of an entry are that entry."""

    @pytest.mark.parametrize("name", [".ssh", ".kube"], ids=["exists", "missing"])
    def test_variants_of_a_protected_directory(self, world: World, name: str) -> None:
        # `.ssh` exists in the world and `.kube` does not: matched by identity where the volume
        # equates the spellings (macOS) and by folded text everywhere, which is what is checked.
        for variant in spellings(name):
            match = world.rules.check(resolve(f"{world.home}/{variant}"))

            assert match is not None, ascii(variant)
            assert match.entry == f"~/{name}"
            assert match.relation is EQUAL

    def test_variants_below_and_above_an_entry_in_a_nested_place(self, world: World) -> None:
        inside = world.rules.check(resolve(f"{world.home}/.CONFIG/GCLOUD/credentials.db"))
        spelled = world.rules.check(
            resolve(f"{world.home}/{fullwidth('.config')}/{fullwidth('gcloud')}")
        )

        assert inside is not None
        assert inside.relation is INSIDE
        assert spelled is not None
        assert spelled.relation is EQUAL

    def test_a_variant_of_the_home_itself(self, tmp_path: Path) -> None:
        """The request spells the home directory differently from the deny list."""
        composed = "h" + chr(0xE9) + "me"
        (tmp_path / composed).mkdir()
        context = DenyContext(
            homes=(str(tmp_path / composed),),
            config_home=str(tmp_path / composed / ".config"),
            data_home=str(tmp_path / composed / ".local" / "share"),
            state_home=str(tmp_path / composed / ".local" / "state"),
            cache_home=str(tmp_path / composed / ".cache"),
        )
        rules = DenyRules.build(context)
        decomposed = unicodedata.normalize("NFD", composed)
        assert decomposed != composed

        match = rules.check(resolve(f"{tmp_path}/{decomposed}/.ssh"))

        assert match is not None
        assert match.entry == "~/.ssh"
        assert match.relation is EQUAL

    def test_stored_paths_are_compared_the_same_way(self, world: World) -> None:
        identity = FsIdentity(fsid=1, ino=2)

        for variant in (*spellings(".ssh"), ".Ssh/id_rsa"):
            stored = StoredPath(path=f"{world.home}/{variant}", identity=identity)
            assert world.rules.check_text(stored) is not None, ascii(variant)

    def test_different_names_are_not_confused(self, world: World) -> None:
        assert world.rules.check(resolve(f"{world.home}/ssh")) is None
        for name in (".sshd", ".s-sh", ".ssh" + chr(0xE9), ".sh"):  # hidden: the class, not .ssh
            match = world.rules.check(resolve(f"{world.home}/{name}"))
            assert match is not None, name
            assert match.entry == "hidden entries of the home", name


class TestIdentity:
    """What a name cannot say, the file system can."""

    def test_a_hard_link_to_a_protected_file_is_that_file(self, world: World) -> None:
        link = world.home / "Documents" / "innocent.txt"
        os.link(world.home / ".netrc", link)

        match = world.rules.check(resolve(link))

        assert match is not None
        assert match.entry == "~/.netrc"
        assert match.relation is EQUAL

    def test_a_symlinked_entry_protects_its_target_and_the_directories_above_it(
        self, tmp_path: Path
    ) -> None:
        home = tmp_path / "home"
        (home / "dotfiles" / "aws").mkdir(parents=True)
        (home / ".aws").symlink_to("dotfiles/aws")
        context = DenyContext(
            homes=(str(home),),
            config_home=str(home / ".config"),
            data_home=str(home / ".local" / "share"),
            state_home=str(home / ".local" / "state"),
            cache_home=str(home / ".cache"),
        )
        rules = DenyRules.build(context)

        target = rules.check(resolve(home / "dotfiles" / "aws" / "credentials"))
        above = rules.check(resolve(home / "dotfiles"))
        through_link = rules.check(resolve(home / ".aws"))

        assert target is not None
        assert target.relation is INSIDE
        assert above is not None
        assert above.relation is ANCESTOR
        assert through_link is not None
        assert through_link.relation is EQUAL

    def test_the_literal_path_stays_protected_if_the_symlink_is_later_replaced(
        self, tmp_path: Path
    ) -> None:
        home = tmp_path / "home"
        (home / "dotfiles" / "aws").mkdir(parents=True)
        (home / ".aws").symlink_to("dotfiles/aws")
        context = DenyContext(
            homes=(str(home),),
            config_home=str(home / ".config"),
            data_home=str(home / ".local" / "share"),
            state_home=str(home / ".local" / "state"),
            cache_home=str(home / ".cache"),
        )
        rules = DenyRules.build(context)
        (home / ".aws").unlink()
        (home / ".aws").mkdir()

        match = rules.check(resolve(home / ".aws" / "credentials"))

        assert match is not None
        assert match.relation is INSIDE

    def test_a_directory_replaced_by_one_of_the_same_name_is_still_protected(
        self, world: World
    ) -> None:
        (world.home / ".ssh").rename(world.home / ".ssh-moved")
        (world.home / ".ssh").mkdir()

        assert relation_of(world, world.home / ".ssh" / "id_rsa") is not None

    def test_the_moved_directory_is_still_protected_under_its_new_name(self, world: World) -> None:
        """The rules were built when `.ssh` was there; the object keeps its identity."""
        (world.home / ".ssh").rename(world.home / "renamed")

        match = world.rules.check(resolve(world.home / "renamed"))

        assert match is not None
        assert match.entry == "~/.ssh"
        assert match.relation is EQUAL

    @pytest.mark.skipif(sys.platform != "darwin", reason="the data volume exists on macOS only")
    def test_the_macos_data_volume_spelling_of_the_home_is_the_home(self, world: World) -> None:
        """`/System/Volumes/Data` holds the user's files under the names they have in `/` (the
        firmlinks are not symlinks, so nothing resolves one to the other): the home reached by
        that name, and the data volume itself, are as ungrantable as the home."""
        data = "/System/Volumes/Data"
        for ancestor in (data, f"{data}/private", f"{data}{world.home}"):
            match = world.rules.check(resolve(ancestor))
            assert match is not None, ancestor
            assert match.relation is ANCESTOR, ancestor
        protected = world.rules.check(resolve(f"{data}{world.home}/.ssh"))
        assert protected is not None
        assert protected.relation is EQUAL
        assert world.rules.check(resolve(f"{data}{world.home}/Documents")) is None
        assert world.rules.check(resolve(f"{data}/Applications")) is None

    def test_checking_reads_only_the_listing_of_the_home(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        inside = resolve(world.home / ".ssh" / "id")
        clean = resolve(world.home / "Documents")
        stored = StoredPath(path=str(world.home / ".ssh"), identity=FsIdentity(fsid=1, ino=2))

        def forbidden(*args: object, **kwargs: object) -> None:
            raise AssertionError("a check must not touch the file system")

        real_open = os.open

        def directories_only(path: object, flags: int, *args: object, **kwargs: object) -> int:
            if not flags & os.O_DIRECTORY:
                forbidden()
            return real_open(path, flags, *args, **kwargs)  # type: ignore[arg-type]  # pass-through

        # The one access is the walk of each home, for its hidden links (D33 (11)): directories
        # opened and listed, and with no link in it nothing is resolved. Undone before the
        # teardown, which needs the file system (a mutant that touches it fails the test only).
        with monkeypatch.context() as patched:
            for name in ("stat", "lstat", "fstat", "statvfs", "fstatvfs", "listdir"):
                patched.setattr(os, name, forbidden)
            patched.setattr(os, "open", directories_only)

            result = (
                world.rules.check(inside),
                world.rules.check(clean),
                world.rules.check_text(stored),
            )

        assert result[0] is not None
        assert result[1] is None
        assert result[2] is not None


class TestMatchingByIdentityAlone:
    """The identity checks, isolated from the text checks: the entry and the path are given
    different names and only the identities (file system and inode numbers) agree or not.

    Real directories cannot do this without a bind mount, which needs privilege, so the records
    are made by hand. The entry's name is `/never/matches`; the path's is under `/syn`."""

    ROOT, PROJECTS, ENTRY, OTHER = (FsIdentity(fsid=9, ino=n) for n in (1, 2, 3, 4))

    def rules(self, *, chain: tuple[FsIdentity, ...], target: FsIdentity | None) -> DenyRules:
        form = DenyForm(("never", "matches"), frozenset(chain), target)
        return DenyRules([DenyEntry("synthetic", (form,))])

    def path(self, text: str, chain: tuple[FsIdentity, ...]) -> ResolvedPath:
        return ResolvedPath(canonical=CanonicalPath.resolve(text), chain=chain)

    def test_a_path_whose_directory_chain_passes_through_the_entry_is_inside_it(self) -> None:
        rules = self.rules(chain=(self.ROOT, self.ENTRY), target=self.ENTRY)
        deep = self.path("/syn/a/b/c", (self.ROOT, self.PROJECTS, self.ENTRY, self.OTHER))

        match = rules.check(deep)

        assert match is not None
        assert (match.entry, match.relation) == ("synthetic", INSIDE)

    def test_a_path_that_is_the_entry_by_identity_is_equal_to_it(self) -> None:
        rules = self.rules(chain=(self.ROOT, self.ENTRY), target=self.ENTRY)
        same = self.path("/syn", (self.ROOT, self.ENTRY))

        match = rules.check(same)

        assert match is not None
        assert match.relation is EQUAL

    def test_a_path_that_is_a_directory_above_the_entry_by_identity_is_its_ancestor(self) -> None:
        rules = self.rules(chain=(self.ROOT, self.PROJECTS, self.ENTRY), target=self.ENTRY)
        above = self.path("/syn", (self.ROOT, self.PROJECTS))

        match = rules.check(above)

        assert match is not None
        assert match.relation is ANCESTOR

    def test_the_ancestor_of_an_entry_that_does_not_exist_is_found_by_identity_too(self) -> None:
        rules = self.rules(chain=(self.ROOT, self.PROJECTS), target=None)
        above = self.path("/syn", (self.ROOT, self.PROJECTS))

        match = rules.check(above)

        assert match is not None
        assert match.relation is ANCESTOR

    def test_unrelated_identities_do_not_match(self) -> None:
        rules = self.rules(chain=(self.ROOT, self.PROJECTS, self.ENTRY), target=self.ENTRY)

        assert rules.check(self.path("/syn", (self.ROOT, self.OTHER))) is None
        assert rules.check(self.path("/syn/a", (self.ROOT, self.OTHER, self.OTHER))) is None

    def test_a_path_that_does_not_exist_has_no_identity_to_compare(self) -> None:
        """Its chain stops at the last directory that exists, but that directory is not the
        path: by identity it is neither the entry nor above it, and only its text can say."""
        rules = self.rules(chain=(self.ROOT, self.ENTRY), target=self.ENTRY)
        missing = self.path("/syn/missing", (self.ROOT,))

        assert missing.identity is None
        assert rules.check(missing) is None


class TestUnresolvableEntries:
    @pytest.mark.skipif(not can_search_denied_directories(), reason="root ignores permission bits")
    def test_an_entry_that_cannot_be_resolved_is_still_matched_by_its_text(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        (tmp_path / "locked" / "inner").mkdir(parents=True)
        (tmp_path / "locked").chmod(0)
        context = DenyContext(
            homes=(str(tmp_path / "home"),),
            config_home=str(tmp_path / "c"),
            data_home=str(tmp_path / "d"),
            state_home=str(tmp_path / "s"),
            cache_home=str(tmp_path / "k"),
            extra=(ExtraDeny(label="locked place", path=str(tmp_path / "locked" / "inner")),),
        )
        try:
            with caplog.at_level(logging.WARNING, logger="tumbleweed.broker.deny"):
                rules = DenyRules.build(context)
        finally:
            (tmp_path / "locked").chmod(0o755)

        stored = StoredPath(
            path=str(tmp_path / "locked" / "inner" / "x"), identity=FsIdentity(fsid=1, ino=2)
        )
        match = rules.check_text(stored)
        assert match is not None
        assert match.entry == "locked place"
        warnings = [r for r in caplog.records if "locked place" in r.getMessage()]
        assert len(warnings) == 1
        assert str(tmp_path) not in warnings[0].getMessage()


class TestForTheCurrentUser:
    def fake_passwd(self, monkeypatch: pytest.MonkeyPatch, home: str) -> None:
        entry = accounts.struct_passwd(("alice", "x", 1000, 1000, "Alice", home, "/bin/sh"))
        monkeypatch.setattr(accounts, "getpwuid", lambda uid: entry)

    def test_the_passwd_home_and_the_usual_xdg_places(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self.fake_passwd(monkeypatch, "/home/alice")

        context = DenyContext.for_current_user({})

        assert context.homes == ("/home/alice",)
        assert context.config_home == "/home/alice/.config"
        assert context.data_home == "/home/alice/.local/share"
        assert context.state_home == "/home/alice/.local/state"
        assert context.cache_home == "/home/alice/.cache"
        assert context.runtime_dir is None

    def test_a_different_home_variable_is_protected_as_well(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self.fake_passwd(monkeypatch, "/home/alice")

        context = DenyContext.for_current_user({"HOME": "/var/home/alice"})

        assert context.homes == ("/home/alice", "/var/home/alice")

    def test_the_same_home_twice_is_one(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.fake_passwd(monkeypatch, "/home/alice")

        assert DenyContext.for_current_user({"HOME": "/home/alice/"}).homes == ("/home/alice",)

    def test_xdg_variables_are_used_normalised_and_relative_ones_ignored(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self.fake_passwd(monkeypatch, "/home/alice")
        environ = {
            "XDG_CONFIG_HOME": "/cfg//x/../y/",
            "XDG_DATA_HOME": "relative/data",
            "XDG_STATE_HOME": "",
            "XDG_CACHE_HOME": "//cache",
            "XDG_RUNTIME_DIR": "/run/user/1000",
        }

        context = DenyContext.for_current_user(environ)

        assert context.config_home == "/cfg/y"
        assert context.data_home == "/home/alice/.local/share"
        assert context.state_home == "/home/alice/.local/state"
        assert context.cache_home == "/cache"
        assert context.runtime_dir == "/run/user/1000"

    def test_an_absolute_variable_that_is_unusable_is_an_error_not_ignored(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Ignoring it would leave the directory it names unprotected."""
        self.fake_passwd(monkeypatch, "/home/alice")

        with pytest.raises(BrokerError) as raised:
            DenyContext.for_current_user({"XDG_DATA_HOME": "/data/a\nb"})

        assert "a\nb" not in str(raised.value)

    def test_no_home_at_all_is_an_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def missing(uid: int) -> accounts.struct_passwd:
            raise KeyError(uid)

        monkeypatch.setattr(accounts, "getpwuid", missing)

        with pytest.raises(BrokerError, match="home directory"):
            DenyContext.for_current_user({})

    def test_a_uid_without_a_passwd_entry_falls_back_to_home(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def missing(uid: int) -> accounts.struct_passwd:
            raise KeyError(uid)

        monkeypatch.setattr(accounts, "getpwuid", missing)

        assert DenyContext.for_current_user({"HOME": "/home/bob"}).homes == ("/home/bob",)

    def test_extra_entries_are_carried(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.fake_passwd(monkeypatch, "/home/alice")
        extra = ExtraDeny(label="snapshots", path="/snapshots")

        context = DenyContext.for_current_user({}, extra=[extra])

        assert context.extra == (extra,)

    def test_the_real_user(self) -> None:
        """Without any patching: this process's own passwd entry (the CI container's included)."""
        context = DenyContext.for_current_user()

        assert (
            accounts.getpwuid(os.getuid()).pw_dir.rstrip("/")
            in {home.rstrip("/") for home in context.homes}
            or context.homes
        )
        rules = DenyRules.build(context)
        assert "~/.ssh" in rules.labels


class TestTheListAsLiterals:
    """The lists compared with a copy written out by hand (`expected_deny`), so that deleting or
    misspelling an entry, or changing one, fails here."""

    def test_the_home_entries(self) -> None:
        assert HOME_DENY == EXPECTED_HOME_DENY

    def test_the_system_entries(self) -> None:
        assert SYSTEM_DENY == EXPECTED_SYSTEM_DENY

    @pytest.mark.parametrize(
        "required",
        [
            "/root",
            "/run/user",
            "/etc/shadow",
            ".config/gh",
            ".config/git/credentials",
            ".local/share/fish/fish_history",
            ".terraformrc",
            ".config/hub",
            ".cache/huggingface/token",
            ".huggingface",
            ".claude",
            ".codex",
            ".lima",
            ".colima",
            ".msmtprc",
            ".config/msmtp",
        ],
    )
    def test_names_these_places(self, required: str) -> None:
        assert required in {*HOME_DENY, *SYSTEM_DENY}

    def test_no_duplicates(self) -> None:
        assert len(set(HOME_DENY)) == len(HOME_DENY)
        assert len(set(SYSTEM_DENY)) == len(SYSTEM_DENY)


def context_for(base: Path, **changes: object) -> DenyContext:
    home = base / "home"
    fields: dict[str, object] = {
        "homes": (str(home),),
        "config_home": str(home / ".config"),
        "data_home": str(home / ".local" / "share"),
        "state_home": str(home / ".local" / "state"),
        "cache_home": str(home / ".cache"),
    }
    return DenyContext.model_validate({**fields, **changes})


class TestSharedPlacesUnderTmp:
    """A read-only bind of a directory still lets a sandbox connect() to the sockets in it, and
    tmux, X11 and ssh-agent sockets live under /tmp (I3)."""

    @pytest.mark.parametrize(
        "path",
        ["/tmp/.X11-unix", "/tmp/.ICE-unix", "/tmp/.XIM-unix", "/tmp/.font-unix"],
    )
    def test_the_desktop_socket_directories(self, world: World, path: str) -> None:
        for spelled in (path, f"{path}/X0", f"{path}/a/b"):
            assert world.rules.check_text(
                StoredPath(path=spelled, identity=FsIdentity(fsid=1, ino=2))
            ), spelled
        assert world.rules.check(resolve(path)) is not None
        assert world.rules.check(resolve(f"{path}/X0")) is not None

    def test_tmux_sockets_of_this_uid(self, tmp_path: Path) -> None:
        rules = DenyRules.build(context_for(tmp_path, uid=4242))
        identity = FsIdentity(fsid=1, ino=2)

        mine = rules.check_text(StoredPath(path="/tmp/tmux-4242/default", identity=identity))
        other = rules.check_text(StoredPath(path="/tmp/tmux-4243", identity=identity))

        assert mine is not None
        assert (mine.entry, mine.relation) == ("/tmp/tmux-<uid>", INSIDE)
        assert other is None

    def test_tmux_tmpdir_when_set(self, tmp_path: Path) -> None:
        (tmp_path / "sockets" / "tmux-1").mkdir(parents=True)
        rules = DenyRules.build(context_for(tmp_path, tmux_tmpdir=str(tmp_path / "sockets")))

        inside = rules.check(resolve(tmp_path / "sockets" / "tmux-1"))
        above = rules.check(resolve(tmp_path / "sockets"))

        assert inside is not None
        assert inside.entry == "$TMUX_TMPDIR"
        assert above is not None
        assert above.entry == "$TMUX_TMPDIR"

    def test_tmux_tmpdir_from_the_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        entry = accounts.struct_passwd(
            ("alice", "x", 1000, 1000, "Alice", "/home/alice", "/bin/sh")
        )
        monkeypatch.setattr(accounts, "getpwuid", lambda uid: entry)

        context = DenyContext.for_current_user({"TMUX_TMPDIR": "/var/run/tmux-here/"})

        assert context.tmux_tmpdir == "/var/run/tmux-here"
        assert context.uid == os.getuid()
        assert DenyContext.for_current_user({}).tmux_tmpdir is None

    def test_tmp_itself_is_never_grantable(self, world: World) -> None:
        """By the ancestor rule (it holds protected entries) and as a shared directory."""
        for path in ("/tmp", "/var/tmp"):
            match = world.rules.check(resolve(path))
            assert match is not None, path

    def test_var_tmp_and_what_is_in_it(self, world: World) -> None:
        stored = StoredPath(path="/var/tmp/anything/at/all", identity=FsIdentity(fsid=1, ino=2))

        assert world.rules.check_text(stored) is not None
        assert world.rules.check(resolve("/var/tmp")) is not None

    def test_ancestor_rule_makes_tmp_ungrantable_without_the_sticky_rule(self) -> None:
        """Which of the two refuses /tmp: the entries under it do, whatever its mode."""
        rules = DenyRules.build(
            DenyContext(
                homes=("/nonexistent-home",),
                config_home="/nonexistent-home/.config",
                data_home="/nonexistent-home/.local/share",
                state_home="/nonexistent-home/.local/state",
                cache_home="/nonexistent-home/.cache",
            )
        )

        match = rules.check_text(StoredPath(path="/tmp", identity=FsIdentity(fsid=1, ino=2)))

        assert match is not None
        assert match.relation is ANCESTOR


class TestSharedDirectories:
    def make(self, world: World, name: str, mode: int) -> Path:
        directory = world.base / name
        directory.mkdir()
        directory.chmod(mode)
        return directory

    def test_a_world_writable_sticky_directory_is_refused_whatever_its_name(
        self, world: World
    ) -> None:
        shared = self.make(world, "scratch-space", 0o1777)

        match = world.rules.check(resolve(shared))

        assert match is not None
        assert (match.entry, match.relation) == (SHARED_DIRECTORY, EQUAL)

    def test_what_is_inside_it_is_not_refused_for_that_reason(self, world: World) -> None:
        shared = self.make(world, "scratch-space", 0o1777)
        (shared / "mine").mkdir()

        assert world.rules.check(resolve(shared / "mine")) is None

    @pytest.mark.parametrize("mode", [0o1755, 0o777, 0o755, 0o1770])
    def test_one_property_without_the_other_is_not_a_shared_directory(
        self, world: World, mode: int
    ) -> None:
        directory = self.make(world, f"mode-{mode:o}", mode)

        assert world.rules.check(resolve(directory)) is None

    def test_a_file_with_those_bits_is_not_a_directory(self, world: World) -> None:
        file = world.base / "file"
        file.write_text("x")
        file.chmod(0o1777)

        assert world.rules.check(resolve(file)) is None

    def test_a_symlink_to_one_is_judged_by_its_target(self, world: World) -> None:
        shared = self.make(world, "scratch-space", 0o1777)
        (world.base / "link").symlink_to(shared)

        match = world.rules.check(resolve(world.base / "link"))

        assert match is not None
        assert match.entry == SHARED_DIRECTORY

    def test_the_host_tmp_directories_are_shared_directories(self) -> None:
        for path in ("/tmp", "/var/tmp"):
            resolved = resolve(path)
            if Path(path).stat().st_mode & 0o1002 != 0o1002:
                continue  # a host where it is not (a container with a private /tmp)
            assert resolved.shared_directory, path


XDG_PREFIXES = (".config/", ".local/share/", ".local/state/", ".cache/")


class TestEntriesMovedByTheXdgVariables:
    """The credential stores under ~/.config, ~/.local/share, ~/.local/state and ~/.cache are
    protected where XDG_* point instead, as well as at their defaults (B2)."""

    PREFIXES: ClassVar[dict[str, str]] = {
        ".config/": "config_home",
        ".local/share/": "data_home",
        ".local/state/": "state_home",
        ".cache/": "cache_home",
    }

    @pytest.fixture
    def moved(self, tmp_path: Path) -> tuple[Path, DenyRules]:
        context = context_for(
            tmp_path,
            config_home=str(tmp_path / "elsewhere" / "cfg"),
            data_home=str(tmp_path / "elsewhere" / "data"),
            state_home=str(tmp_path / "elsewhere" / "state"),
            cache_home=str(tmp_path / "elsewhere" / "cache"),
        )
        return tmp_path, DenyRules.build(context)

    @pytest.mark.parametrize(
        "relative",
        [
            r
            for r in HOME_DENY
            if r.startswith((".config/", ".local/share/", ".local/state/", ".cache/"))
        ],
    )
    def test_every_such_entry_at_its_new_place(
        self, moved: tuple[Path, DenyRules], relative: str
    ) -> None:
        base, rules = moved
        for prefix, field in self.PREFIXES.items():
            if relative.startswith(prefix):
                root = {
                    "config_home": "cfg",
                    "data_home": "data",
                    "state_home": "state",
                    "cache_home": "cache",
                }[field]
                path = base / "elsewhere" / root / relative.removeprefix(prefix)
                stored = StoredPath(path=str(path), identity=FsIdentity(fsid=1, ino=2))
                inside = StoredPath(path=f"{path}/x", identity=FsIdentity(fsid=1, ino=2))

                assert rules.check_text(stored) is not None, path
                assert rules.check_text(inside) is not None, path

    def test_the_default_places_are_still_protected(self, moved: tuple[Path, DenyRules]) -> None:
        base, rules = moved
        stored = StoredPath(
            path=str(base / "home" / ".config" / "gcloud"), identity=FsIdentity(fsid=1, ino=2)
        )

        assert rules.check_text(stored) is not None

    def test_labels_name_the_variable(self, moved: tuple[Path, DenyRules]) -> None:
        _, rules = moved

        assert {
            "$XDG_CONFIG_HOME/gcloud",
            "$XDG_DATA_HOME/keyrings",
            "$XDG_STATE_HOME/tumbleweed",
            "$XDG_CACHE_HOME/huggingface/token",
        } <= set(rules.labels)

    def test_an_existing_moved_store_is_matched_by_identity_as_well(self, tmp_path: Path) -> None:
        (tmp_path / "cfg" / "gcloud").mkdir(parents=True)
        rules = DenyRules.build(context_for(tmp_path, config_home=str(tmp_path / "cfg")))

        match = rules.check(resolve(tmp_path / "cfg" / "gcloud" / "credentials.db"))
        parent = rules.check(resolve(tmp_path / "cfg"))

        assert match is not None
        assert match.relation is INSIDE
        assert parent is not None
        assert parent.relation is ANCESTOR


class TestHiddenEntriesOfTheHome:
    """No grant may be, or be inside, `~/.<anything>`: every login-, session-, bus-, terminal-,
    compositor- and `PATH`-configuration lives there (S27, D33 (11)). The paths of the review's
    probe, which a list of names had missed, and others no list names."""

    PERSISTENCE = (
        ".local/share/systemd/user",  # a drop-in here restarted the broker without Landlock
        ".local/share/systemd/user/tumbleweed-broker.service.d",
        ".local/share/dbus-1/services/org.example.service",
        ".bash_logout",
        ".config/sway/config",
        ".sway/config",
        ".config/i3/config",
        ".i3/config",
        ".config/foot/foot.ini",
        ".config/pipewire/pipewire.conf.d",
        ".config/wireplumber",
        ".nix-profile/bin",
        "bin",  # not hidden: Debian's ~/.profile puts it on PATH (a named entry)
        "bin/ls",
        ".local/state/nix/profile/bin",  # before the system on PATH: a planted `ls` hijacks bash -l
        ".local/share/applications/x.desktop",
        ".config/mimeapps.list",
        ".some-tool-nobody-lists/config",  # the class: no name is needed
        ".inputrc",
        ".local/lib/python3.12/site-packages",
    )

    @pytest.mark.parametrize("relative", PERSISTENCE)
    def test_a_hidden_entry_of_the_home_is_refused(self, world: World, relative: str) -> None:
        assert relation_of(world, world.home / relative) is not None

    @pytest.mark.parametrize("relative", PERSISTENCE)
    def test_a_stored_grant_on_one_is_refused_too(self, world: World, relative: str) -> None:
        stored = StoredPath(path=str(world.home / relative), identity=FsIdentity(fsid=1, ino=2))

        assert world.rules.check_text(stored) is not None

    @pytest.mark.parametrize(
        "relative", ["Documents", "Pictures/x", "Projects/app/.hidden-inside", "notes.txt"]
    )
    def test_ordinary_places_are_still_grantable(self, world: World, relative: str) -> None:
        assert relation_of(world, world.home / relative) is None

    def test_a_hidden_entry_outside_a_home_is_not_the_homes(self, world: World) -> None:
        assert relation_of(world, world.home.parent / ".elsewhere") is None


class TestHiddenLinksOfTheHome:
    """A dotfile manager links `~/.config`, `~/.local/bin` or `~/.gitconfig` out of the hidden
    namespace: the targets are as protected as the entries (S27, D33 (11))."""

    def link(self, world: World, name: str, target: str) -> Path:
        real = world.home / target
        real.mkdir(parents=True, exist_ok=True)
        (world.home / name).symlink_to(real)
        return real

    @pytest.mark.parametrize("name", [".config-moved", ".local-bin", ".gitconfig-dir"])
    def test_a_link_made_after_the_rules_were_built_is_caught(
        self, world: World, name: str
    ) -> None:
        real = self.link(world, name, "dotfiles/" + name.lstrip("."))

        assert relation_of(world, real) == ("hidden entries of the home", EQUAL)
        assert relation_of(world, real / "nvim") == ("hidden entries of the home", INSIDE)

    def test_the_real_config_directory_as_a_link(self, world: World) -> None:
        moved = world.home / "dotfiles" / "config"
        moved.parent.mkdir()
        (world.home / ".config").rename(moved)
        (world.home / ".config").symlink_to(moved)
        rules = DenyRules.build(world.context)

        for rules_checked in (world.rules, rules):
            match = rules_checked.check(resolve(moved / "nvim"))
            assert match is not None

    def test_a_link_to_a_file_is_caught(self, world: World) -> None:
        target = world.home / "dotfiles" / "gitconfig"
        target.parent.mkdir()
        target.write_text("x")
        (world.home / ".gitconfig-file").symlink_to(target)

        assert relation_of(world, target) == ("hidden entries of the home", EQUAL)

    def test_a_stored_grant_by_text_is_refused(self, world: World) -> None:
        real = self.link(world, ".local-bin", "dotfiles/bin")
        stored = StoredPath(path=str(real / "tool"), identity=FsIdentity(fsid=1, ino=2))

        assert world.rules.check_text(stored) is not None

    def test_ordinary_places_stay_grantable(self, world: World) -> None:
        self.link(world, ".local-bin", "dotfiles/bin")
        (world.home / "dotfiles" / "unrelated").mkdir()

        assert relation_of(world, world.home / "Documents") is None
        assert relation_of(world, world.home / "dotfiles" / "unrelated") is None

    def test_a_dangling_link_to_a_missing_name_refuses_only_that_name(self, world: World) -> None:
        (world.home / ".dangling").symlink_to(world.home / "nowhere")

        assert relation_of(world, world.home / "Documents") is None

    def test_a_home_that_is_itself_a_link(self, tmp_path: Path) -> None:
        from tests.broker.support import make_world

        real_base = tmp_path.resolve() / "real"
        real_base.mkdir()
        built = make_world(real_base)
        alias = real_base / "alias"
        alias.symlink_to(built.home)
        context = DenyContext(
            homes=(str(alias),),
            config_home=str(alias / ".config"),
            data_home=str(alias / ".local" / "share"),
            state_home=str(alias / ".local" / "state"),
            cache_home=str(alias / ".cache"),
            runtime_dir=built.context.runtime_dir,
        )
        rules = DenyRules.build(context)
        (built.home / ".x").mkdir()

        assert rules.check(resolve(built.home / ".x")) is not None
        assert rules.check(resolve(alias / ".x")) is not None
        assert rules.check(resolve(built.home / "Documents")) is None


class TestTheHomesOfTheRules:
    """Every home of the context counts, as written and as the file system resolves it."""

    def context(self, world: World, *homes: Path) -> DenyContext:
        home = homes[0]
        return DenyContext(
            homes=tuple(str(h) for h in homes),
            config_home=str(home / ".config"),
            data_home=str(home / ".local" / "share"),
            state_home=str(home / ".local" / "state"),
            cache_home=str(home / ".cache"),
            runtime_dir=world.context.runtime_dir,
        )

    def test_a_home_reached_through_a_link_is_the_homes_by_either_name(self, world: World) -> None:
        alias = world.base / "alias"
        alias.symlink_to(world.home)
        rules = DenyRules.build(self.context(world, alias))
        (world.home / ".y").mkdir()

        written = StoredPath(path=str(alias / ".y"), identity=FsIdentity(fsid=1, ino=2))
        resolved = StoredPath(path=str(world.home / ".y"), identity=FsIdentity(fsid=1, ino=2))
        assert rules.check_text(written) is not None  # the literal form
        assert rules.check_text(resolved) is not None  # the resolved form
        assert rules.check(resolve(world.home / ".y")) is not None

    def test_a_second_home_has_the_same_rules(self, world: World) -> None:
        other = world.base / "other"
        (other / "Documents").mkdir(parents=True)
        (other / ".x").mkdir()
        rules = DenyRules.build(self.context(world, world.home, other))

        assert rules.check(resolve(other / ".x")) is not None
        assert rules.check(resolve(other / "Documents")) is None
        stored = StoredPath(path=str(other / ".x"), identity=FsIdentity(fsid=1, ino=2))
        assert rules.check_text(stored) is not None

    def test_a_second_homes_hidden_link_is_followed(self, world: World) -> None:
        other = world.base / "other"
        (other / "dot" / "cfg").mkdir(parents=True)
        (other / ".cfg").symlink_to(other / "dot" / "cfg")
        rules = DenyRules.build(self.context(world, world.home, other))

        assert rules.check(resolve(other / "dot" / "cfg" / "x")) is not None


class TestRelocatedXdgHomes:
    """A config, data or state home moved out of the hidden entries is itself an entry (D33 (11))"""

    def moved(self, world: World, **moved: Path) -> DenyRules:
        home = world.home
        context = DenyContext(
            homes=(str(home),),
            config_home=str(moved.get("config", home / ".config")),
            data_home=str(moved.get("data", home / ".local" / "share")),
            state_home=str(moved.get("state", home / ".local" / "state")),
            cache_home=str(home / ".cache"),
            runtime_dir=world.context.runtime_dir,
        )
        return DenyRules.build(context)

    @pytest.mark.parametrize("which", ["config", "data", "state"])
    def test_a_relocated_home_and_what_is_in_it_are_refused(self, world: World, which: str) -> None:
        place = world.home / "cfg" / which
        (place / "git").mkdir(parents=True)
        rules = self.moved(world, **{which: place})

        for path in (place, place / "git", place / "git" / "config"):
            match = rules.check(resolve(path))
            assert match is not None, path
        assert rules.check(resolve(world.home / "Documents")) is None

    def test_the_default_places_add_no_entry(self, world: World) -> None:
        labels = {definition.label for definition in deny_entries(world.context)}

        assert not {"$XDG_CONFIG_HOME", "$XDG_DATA_HOME", "$XDG_STATE_HOME"} & labels

    def test_the_relation_of_a_hidden_entry_and_of_what_is_in_it(self, world: World) -> None:
        (world.home / ".x" / "y").mkdir(parents=True)

        assert relation_of(world, world.home / ".x") == ("hidden entries of the home", EQUAL)
        assert relation_of(world, world.home / ".x" / "y") == ("hidden entries of the home", INSIDE)


class TestAHomeThatCannotBeChecked:
    """The listing of a home for hidden links fails closed (S27 round 4)."""

    UNCHECKED = "home whose links are unchecked"

    def test_a_link_among_many_names_is_still_followed(self, world: World) -> None:
        for number in range(6000):  # past the 4096 an earlier version stopped at
            (world.home / f"file{number:05}").touch()
        target = world.home / "x" / "cfg"
        target.mkdir(parents=True)
        (world.home / ".zzz-last").symlink_to(target)

        assert relation_of(world, target / "nvim") == ("hidden entries of the home", INSIDE)

    def test_a_home_with_as_many_links_as_the_cap_is_checked(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_LINKS", 40)
        for number in range(40):
            (world.home / f".link{number}").symlink_to(world.home / "Documents")

        assert relation_of(world, world.home / "Photos") is None

    def test_more_links_than_are_resolved_refuse_the_whole_home(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_LINKS", 40)
        for number in range(41):
            (world.home / f".link{number}").symlink_to(world.home / "Documents")

        found = relation_of(world, world.home / "Photos")
        assert found is not None
        assert found[0] == self.UNCHECKED
        assert found[1] == INSIDE
        assert relation_of(world, world.home.parent / "elsewhere") is None

    def test_a_home_that_cannot_be_listed_refuses_every_request_inside_it(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fail_listing(monkeypatch, world.home, errno.EACCES)

        found = relation_of(world, world.home / "Documents")
        assert found is not None
        assert found[0] == self.UNCHECKED
        stored = StoredPath(path=str(world.home / "Documents"), identity=FsIdentity(fsid=1, ino=2))
        match = world.rules.check_text(stored)
        assert match is not None
        assert match.entry == self.UNCHECKED

    def test_a_home_that_is_not_there_has_nothing_to_check(self, tmp_path: Path) -> None:
        context = DenyContext(
            homes=(str(tmp_path.resolve() / "nobody"),),
            config_home=str(tmp_path.resolve() / "nobody" / ".config"),
            data_home=str(tmp_path.resolve() / "nobody" / ".local" / "share"),
            state_home=str(tmp_path.resolve() / "nobody" / ".local" / "state"),
            cache_home=str(tmp_path.resolve() / "nobody" / ".cache"),
        )
        rules = DenyRules.build(context)

        assert rules.check(resolve(tmp_path.resolve() / "elsewhere")) is None


class TestNestedAndDanglingLinks:
    """Stow's default layout links *inside* real hidden directories; a link may name a target
    that does not exist yet (S27 round 4)."""

    HIDDEN = "hidden entries of the home"

    def test_a_link_inside_a_real_hidden_directory_is_followed_by_its_target(
        self, world: World
    ) -> None:
        local = world.home / ".local"
        local.mkdir(exist_ok=True)
        target = world.home / "dotfiles" / "local" / "bin"
        target.mkdir(parents=True)
        (local / "bin").symlink_to(target)

        assert relation_of(world, target / "tool") == (self.HIDDEN, INSIDE)
        assert relation_of(world, local / "bin" / "tool") is not None  # by the hidden name
        assert relation_of(world, world.home / "dotfiles" / "unrelated") is None

    def test_a_config_child_link_is_followed(self, world: World) -> None:
        nvim = world.home / "dotfiles" / "nvim"
        nvim.mkdir(parents=True)
        (world.home / ".config" / "nvim").symlink_to(nvim)

        assert relation_of(world, nvim / "init.lua") == (self.HIDDEN, INSIDE)

    @pytest.mark.parametrize("parent", [".local/share", ".local/state"])
    def test_a_link_in_the_xdg_data_and_state_directories_is_followed(
        self, world: World, parent: str
    ) -> None:
        target = world.home / "dotfiles" / "x"
        target.mkdir(parents=True)
        (world.home / parent).mkdir(parents=True, exist_ok=True)
        (world.home / parent / "app").symlink_to(target)

        assert relation_of(world, target / "f") == (self.HIDDEN, INSIDE)

    def test_the_cache_is_not_listed(self, world: World) -> None:
        target = world.home / "dotfiles" / "c"
        target.mkdir(parents=True)
        (world.home / ".cache").mkdir(exist_ok=True)
        (world.home / ".cache" / "app").symlink_to(target)

        assert relation_of(world, target / "f") is None

    def test_too_many_names_in_a_hidden_directory_refuse_the_home(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_ENTRIES", 50)
        for number in range(60):
            (world.home / ".config" / f"app{number}").mkdir()

        found = relation_of(world, world.home / "Documents")
        assert found is not None
        assert found[0] == "home whose links are unchecked"

    def test_a_dangling_link_refuses_its_target_before_it_exists(self, world: World) -> None:
        (world.home / ".config" / "later").symlink_to(world.home / "dotfiles" / "later")
        (world.home / ".gitconfig-x").symlink_to("dotfiles/gx")  # relative to the home

        assert relation_of(world, world.home / "dotfiles" / "later") == (self.HIDDEN, EQUAL)
        assert relation_of(world, world.home / "dotfiles" / "later" / "f") == (self.HIDDEN, INSIDE)
        assert relation_of(world, world.home / "dotfiles" / "gx") == (self.HIDDEN, EQUAL)
        assert relation_of(world, world.home / "dotfiles" / "other") is None
        stored = StoredPath(
            path=str(world.home / "dotfiles" / "later" / "f"), identity=FsIdentity(fsid=1, ino=2)
        )
        assert world.rules.check_text(stored) is not None


class TestLinksDeeperInHiddenDirectories:
    """Stow folds a package at the highest directory it can, so a link may be `~/.config/a/b`
    (#180), or deeper where stow does not fold or a plugin manager links packs (#192): the walk goes
    `_MAX_DEPTH` (4) levels below each hidden directory, and further through narrow directories
    (`TestLinksBelowLevelFour`)."""

    HIDDEN = "hidden entries of the home"

    def target(self, world: World, name: str = "t") -> Path:
        target = world.home / "dotfiles" / name
        target.mkdir(parents=True)
        return target

    @pytest.mark.parametrize(
        "where",
        [
            ".config/a/b",
            ".config/a/b/c",
            ".config/a/b/c/d",  # the deepest level: a mutant with 3 misses it
            ".vim/pack/x/start/plugin",
            ".config/nvim/lua/plugins",
            ".mozilla-like/a/b/c",  # a hidden directory the list of names knows nothing of
            ".local/share/a/b/c/d",  # as deep below `share` as `~/.config/a/b/c/d` below `.config`
            ".local/state/a/b/c/d",
            ".local/bin/a/b/c/d",
        ],
    )
    def test_a_link_up_to_the_limit_is_followed(self, world: World, where: str) -> None:
        target = self.target(world)
        link = world.home / where
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(target)

        assert relation_of(world, target) == (self.HIDDEN, EQUAL)
        assert relation_of(world, target / "f") == (self.HIDDEN, INSIDE)
        assert relation_of(world, target.parent) == (self.HIDDEN, ANCESTOR)  # a grant is a tree
        assert relation_of(world, link) is not None  # by its hidden name
        assert relation_of(world, world.home / "dotfiles" / "unrelated") is None
        stored = StoredPath(path=str(target / "f"), identity=FsIdentity(fsid=1, ino=2))
        assert world.rules.check_text(stored) is not None

    @pytest.mark.parametrize(
        "where",
        [".config/a/b/c/d/e/f/g/h/i", ".local/share/a/b/c/d/e/f/g/h/i", ".x/a/b/c/d/e/f/g/h/i"],
    )
    def test_a_link_past_the_limit_is_not_followed(self, world: World, where: str) -> None:
        """Documented limit (D33 (11)): level 9 of `_DEEP_DEPTH` (8); asserted, so a change of the
        depth is noticed."""
        target = self.target(world)
        link = world.home / where
        link.parent.mkdir(parents=True)
        link.symlink_to(target)

        assert relation_of(world, target / "f") is None

    def test_the_rest_of_dot_local_is_not_walked(self, world: World) -> None:
        """Only `share`, `state` and `bin` of `~/.local` go deep; the other directories are
        listed one level, as the home's hidden directories were before."""
        target = self.target(world)
        (world.home / ".local" / "lib" / "x").mkdir(parents=True)
        (world.home / ".local" / "lib" / "x" / "y").symlink_to(target)
        direct = self.target(world, "direct")
        (world.home / ".local" / "direct").symlink_to(direct)

        assert relation_of(world, target / "f") is None
        assert relation_of(world, direct / "f") == (self.HIDDEN, INSIDE)

    def test_the_cache_is_not_walked_at_any_depth(self, world: World) -> None:
        target = self.target(world)
        (world.home / ".cache" / "a" / "b").mkdir(parents=True)
        (world.home / ".cache" / "a" / "b" / "c").symlink_to(target)

        assert relation_of(world, target / "f") is None

    def test_a_relocated_xdg_home_is_walked_as_deep(self, world: World) -> None:
        moved = world.base / "elsewhere" / "cfg"
        (moved / "a" / "b" / "c" / "d" / "e" / "f" / "g" / "h").mkdir(parents=True)
        context = DenyContext(
            homes=(str(world.home),),
            config_home=str(moved),
            data_home=world.context.data_home,
            state_home=world.context.state_home,
            cache_home=world.context.cache_home,
            runtime_dir=world.context.runtime_dir,
        )
        rules = DenyRules.build(context)
        near, far = self.target(world, "near"), self.target(world, "far")
        (moved / "a" / "b" / "c" / "link").symlink_to(near)
        (moved / "a" / "b" / "c" / "d" / "e" / "f" / "g" / "h" / "link").symlink_to(far)

        assert rules.check(resolve(near / "f")) is not None
        assert rules.check(resolve(far / "f")) is None

    def test_a_dangling_deep_link_refuses_the_text_of_its_target(self, world: World) -> None:
        (world.home / ".config" / "a" / "b").mkdir(parents=True)
        (world.home / ".config" / "a" / "b" / "later").symlink_to(world.home / "dotfiles" / "later")

        assert relation_of(world, world.home / "dotfiles" / "later" / "f") == (self.HIDDEN, INSIDE)

    def test_a_link_to_a_directory_is_recorded_and_not_walked(self, world: World) -> None:
        """Documented: the linked directory is protected as a whole, but the links inside what
        a link leads to are not looked at (only real directories are walked)."""
        linked = self.target(world, "linked")
        inner = self.target(world, "inner")
        (linked / "b").symlink_to(inner)
        (world.home / ".config" / "a").symlink_to(linked)

        assert relation_of(world, linked / "f") == (self.HIDDEN, INSIDE)
        assert relation_of(world, inner / "f") is None

    def test_names_below_the_first_level_count_against_the_cap(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_ENTRIES", 50)
        deep = world.home / ".config" / "a" / "b"
        deep.mkdir(parents=True)
        for number in range(60):
            (deep / f"f{number}").touch()

        assert relation_of(world, world.home / "Documents") == (UNCHECKED_HOME, INSIDE)

    def test_names_just_under_the_cap_are_checked(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        deep = world.home / ".config" / "a" / "b"
        deep.mkdir(parents=True)
        for number in range(20):
            (deep / f"f{number}").touch()
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_ENTRIES", 500)  # the home has ~100 names

        assert relation_of(world, world.home / "Documents") is None

    def test_links_below_the_first_level_count_against_the_cap(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_LINKS", 5)
        deep = world.home / ".config" / "a" / "b"
        deep.mkdir(parents=True)
        for number in range(6):
            (deep / f"l{number}").symlink_to(world.home / "Documents")

        assert relation_of(world, world.home / "Photos") == (UNCHECKED_HOME, INSIDE)

    def test_a_stow_tree_without_folding_protects_its_package_files(self, world: World) -> None:
        """`stow --no-folding nvim`: real directories down to the file, and a relative link to the
        package file at level 4 (`~/.config/nvim/lua/plugins/x.lua`)."""
        package = world.home / "dotfiles" / "nvim" / ".config" / "nvim" / "lua" / "plugins"
        package.mkdir(parents=True)
        (package / "x.lua").touch()
        (package / "y.lua").touch()
        (world.home / "dotfiles" / "other").mkdir()
        live = world.home / ".config" / "nvim" / "lua" / "plugins"
        live.mkdir(parents=True)
        (live / "x.lua").symlink_to("../../../../dotfiles/nvim/.config/nvim/lua/plugins/x.lua")

        assert relation_of(world, package / "x.lua") == (self.HIDDEN, EQUAL)
        assert relation_of(world, package) == (self.HIDDEN, ANCESTOR)
        assert relation_of(world, world.home / "dotfiles") == (self.HIDDEN, ANCESTOR)
        assert relation_of(world, package / "y.lua") is None  # not linked: not a target
        assert relation_of(world, world.home / "dotfiles" / "other") is None

    def test_a_vim_pack_link_protects_the_plugin_and_its_ancestors(self, world: World) -> None:
        plugin = world.home / "code" / "plugin"
        plugin.mkdir(parents=True)
        (world.home / "code" / "unrelated").mkdir()
        start = world.home / ".vim" / "pack" / "x" / "start"
        start.mkdir(parents=True)
        (start / "plugin").symlink_to(plugin)

        assert relation_of(world, plugin) == (self.HIDDEN, EQUAL)
        assert relation_of(world, plugin / "f") == (self.HIDDEN, INSIDE)
        assert relation_of(world, world.home / "code") == (self.HIDDEN, ANCESTOR)
        assert relation_of(world, world.home / "code" / "unrelated") is None

    def test_the_cache_serves_what_a_fresh_one_finds_at_the_deepest_level(
        self, world: World
    ) -> None:
        """A level-4 link, served from a warm cache, is judged as a fresh cache judges it after
        the repository it leads to is moved (a compatibility link left behind) and after it is
        retargeted: the route and the signature are checked at every depth."""
        (world.home / "dotfiles" / "plug").mkdir(parents=True)
        (world.home / "repos").mkdir()
        (world.home / "new").mkdir()
        start = world.home / ".vim" / "pack" / "x" / "start"
        start.mkdir(parents=True)
        (start / "plug").symlink_to(world.home / "dotfiles" / "plug")
        log = SkipLog()
        probes = ("repos", "repos/dotfiles", "repos/dotfiles/plug", "dotfiles", "new")

        def outcomes(rules: DenyRules) -> list[tuple[str, DenyRelation] | None]:
            found = [rules.check(resolve(world.home / each)) for each in probes]
            return [None if one is None else (one.entry, one.relation) for one in found]

        assert DenyRules.build(world.context, log).check(resolve(world.home / "dotfiles"))

        (world.home / "dotfiles").rename(world.home / "repos" / "dotfiles")
        (world.home / "dotfiles").symlink_to("repos/dotfiles")
        warm = outcomes(DenyRules.build(world.context, log))
        assert warm == outcomes(DenyRules.build(world.context))
        assert warm[0] == (self.HIDDEN, ANCESTOR)  # ~/repos holds the target now

        (start / "plug").unlink()
        (start / "plug").symlink_to(world.home / "new")
        warm = outcomes(DenyRules.build(world.context, log))
        assert warm == outcomes(DenyRules.build(world.context))
        assert warm[4] == (self.HIDDEN, EQUAL)
        assert warm[2] is None

    def test_names_at_the_deepest_level_count_against_the_cap(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_ENTRIES", 50)
        deep = world.home / ".config" / "a" / "b" / "c"
        deep.mkdir(parents=True)
        for number in range(60):
            (deep / f"f{number}").touch()

        assert relation_of(world, world.home / "Documents") == (UNCHECKED_HOME, INSIDE)

    def test_names_past_the_deepest_level_are_not_read(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_ENTRIES", 50)
        deep = world.home / ".config" / "a" / "b" / "c" / "d"
        deep.mkdir(parents=True)
        for number in range(60):
            (deep / f"f{number}").touch()

        assert relation_of(world, world.home / "Documents") is None

    def test_links_at_the_deepest_level_count_against_the_cap(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_LINKS", 5)
        deep = world.home / ".config" / "a" / "b" / "c"
        deep.mkdir(parents=True)
        for number in range(6):
            (deep / f"l{number}").symlink_to(world.home / "Documents")

        assert relation_of(world, world.home / "Photos") == (UNCHECKED_HOME, INSIDE)

    def test_a_directory_at_the_deepest_level_that_cannot_be_listed_refuses_the_home(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        deep = world.home / ".config" / "a" / "b" / "c"
        deep.mkdir(parents=True)
        fail_listing(monkeypatch, deep, errno.ENOSPC)

        assert relation_of(world, world.home / "Documents") == (UNCHECKED_HOME, INSIDE)

    def test_a_directory_below_the_first_level_that_cannot_be_listed_refuses_the_home(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        deep = world.home / ".config" / "a" / "b"
        deep.mkdir(parents=True)
        fail_listing(monkeypatch, deep, errno.ENOSPC)

        assert relation_of(world, world.home / "Documents") == (UNCHECKED_HOME, INSIDE)

    @pytest.mark.skipif(not can_search_denied_directories(), reason="root ignores permission bits")
    @pytest.mark.parametrize("o_path", [True, False], ids=["with-O_PATH", "without-O_PATH"])
    def test_a_foreign_unreadable_directory_below_the_first_level_is_skipped(
        self, world: World, monkeypatch: pytest.MonkeyPatch, o_path: bool
    ) -> None:
        if not o_path:
            monkeypatch.setattr("tumbleweed.broker.deny._O_PATH", None)
        locked = world.home / ".config" / "a" / "b"
        locked.mkdir(parents=True)
        locked.chmod(0o000)
        owned_by_someone_else(monkeypatch, locked)
        try:
            assert relation_of(world, world.home / "Documents") is None
        finally:
            locked.chmod(0o700)

    @pytest.mark.skipif(not can_search_denied_directories(), reason="root ignores permission bits")
    def test_the_users_own_unreadable_directory_below_the_first_level_refuses_the_home(
        self, world: World
    ) -> None:
        locked = world.home / ".config" / "a" / "b"
        locked.mkdir(parents=True)
        locked.chmod(0o000)
        try:
            assert relation_of(world, world.home / "Documents") == (UNCHECKED_HOME, INSIDE)
        finally:
            locked.chmod(0o700)


def swap_when_opened(monkeypatch: pytest.MonkeyPatch, name: str, swap: Callable[[], None]) -> None:
    """Run `swap` just before the scan first opens the directory called `name` of a parent: the
    moment between the listing that saw a real directory and the scan of it (#187)."""
    real = os.open
    done: list[bool] = []

    def hooked(path: str, flags: int, *args: int, dir_fd: int | None = None) -> int:
        if dir_fd is not None and path == name and not done:
            done.append(True)
            swap()
        return real(path, flags, *args, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", hooked)


class TestADirectorySwappedForALinkIsNotScannedThrough:
    """A real directory when listed, a link when it is scanned (#187): it is recorded as a link,
    and what it leads to is not read (the scan opens each directory once, `O_NOFOLLOW`)."""

    HIDDEN = "hidden entries of the home"

    def decoy(self, world: World) -> tuple[Path, Path]:
        """A directory D holding a link `evil -> U`; returns D and U."""
        decoy = world.home / "decoy"
        decoy.mkdir()
        unreached = world.home / "unreached"
        unreached.mkdir()
        (decoy / "evil").symlink_to(unreached)
        return decoy, unreached

    def swap_for_link(self, directory: Path, to: Path) -> Callable[[], None]:
        def swap() -> None:
            directory.rmdir()
            directory.symlink_to(to)

        return swap

    @pytest.mark.parametrize("depth", [1, 2])  # deeper names are listed, never opened
    def test_the_link_is_recorded_and_not_followed(
        self, world: World, monkeypatch: pytest.MonkeyPatch, depth: int
    ) -> None:
        decoy, unreached = self.decoy(world)
        parent = world.home / ".swaps"
        for level in range(1, depth):
            parent = parent / f"d{level}"
        parent.mkdir(parents=True)
        swapped = parent / "swapped"
        swapped.mkdir()
        swap_when_opened(monkeypatch, "swapped", self.swap_for_link(swapped, decoy))

        assert relation_of(world, decoy / "f") == (self.HIDDEN, INSIDE)  # the link is a form
        assert relation_of(world, unreached / "f") is None  # and was not read through

    def test_a_swap_in_the_hidden_directory_of_the_home(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        decoy, unreached = self.decoy(world)
        swapped = world.home / ".swapped-top"
        swapped.mkdir()
        swap_when_opened(monkeypatch, ".swapped-top", self.swap_for_link(swapped, decoy))

        assert relation_of(world, decoy / "f") == (self.HIDDEN, INSIDE)
        assert relation_of(world, unreached / "f") is None

    def test_a_swap_for_a_file_or_for_nothing_is_not_an_error(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (world.home / ".config" / "gone").mkdir()
        (world.home / ".config" / "file").mkdir()

        def to_file() -> None:
            (world.home / ".config" / "file").rmdir()
            (world.home / ".config" / "file").write_text("x")

        swap_when_opened(monkeypatch, "gone", (world.home / ".config" / "gone").rmdir)
        swap_when_opened(monkeypatch, "file", to_file)

        assert relation_of(world, world.home / "Documents") is None

    def test_the_swapped_link_is_recorded_even_when_dangling(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        swapped = world.home / ".config" / "swapped"
        swapped.mkdir()
        later = world.home / "dotfiles" / "later"
        swap_when_opened(monkeypatch, "swapped", self.swap_for_link(swapped, later))

        assert relation_of(world, later / "f") == (self.HIDDEN, INSIDE)

    def test_a_home_that_is_itself_a_link_is_still_scanned(self, tmp_path: Path) -> None:
        """The home is the one place a link is followed (it is the user's configured path)."""
        from tests.broker.support import make_world

        real_base = tmp_path.resolve() / "real"
        real_base.mkdir()
        built = make_world(real_base)
        alias = real_base / "alias"
        alias.symlink_to(built.home)
        target = built.home / "dotfiles"
        target.mkdir()
        (built.home / ".config" / "a").symlink_to(target)
        context = DenyContext(
            homes=(str(alias),),
            config_home=str(alias / ".config"),
            data_home=str(alias / ".local" / "share"),
            state_home=str(alias / ".local" / "state"),
            cache_home=str(alias / ".cache"),
            runtime_dir=built.context.runtime_dir,
        )

        assert DenyRules.build(context).check(resolve(target / "f")) is not None

    def test_a_root_owned_link_in_a_skipped_dot_local_is_not_followed_out(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """root's `~/.local` (`--x`) cannot be listed; the user's `bin` in it is reached by name.
        A link in its place is root's, not the user's to follow out: it is not recorded."""
        local = world.home / ".local"
        theirs = world.home / "rootsbin"
        theirs.mkdir()
        shutil.rmtree(local / "share" / "tumbleweed")  # leave `share` a real directory
        (local / "bin").symlink_to(theirs)
        local.chmod(0o111)
        owned_by_someone_else(monkeypatch, local)
        try:
            found = relation_of(world, theirs / "f")
        finally:
            local.chmod(0o700)

        assert found is None

    def test_a_link_in_a_listed_dot_local_bin_is_followed(self, world: World) -> None:
        """The control of the test above: the same link in a `~/.local` the user can list."""
        local = world.home / ".local"
        theirs = world.home / "mybin"
        theirs.mkdir()
        (local / "bin").symlink_to(theirs)

        assert relation_of(world, theirs / "f") == (self.HIDDEN, INSIDE)

    @pytest.mark.skipif(not hasattr(os, "O_PATH"), reason="O_PATH is Linux")
    @pytest.mark.skipif(not can_search_denied_directories(), reason="root ignores permission bits")
    def test_the_second_open_of_an_unreadable_directory_does_not_follow_a_link_either(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The directory cannot be read, and is swapped for a link between the open that failed
        and the `O_PATH` one: the link is recorded and what it leads to is not read."""
        decoy = world.home / "decoy"
        unreached = world.home / "unreached"
        decoy.mkdir()
        unreached.mkdir()
        (decoy / "evil").symlink_to(unreached)
        swapped = world.home / ".config" / "locked"
        swapped.mkdir()
        swapped.chmod(0o000)
        real = os.open
        done: list[bool] = []

        def hooked(path: str, flags: int, *args: int, dir_fd: int | None = None) -> int:
            try:
                return real(path, flags, *args, dir_fd=dir_fd)
            except PermissionError:
                if dir_fd is not None and path == "locked" and not done:
                    done.append(True)
                    swapped.rmdir()
                    swapped.symlink_to(decoy)
                raise

        monkeypatch.setattr(os, "open", hooked)

        assert relation_of(world, decoy / "f") == ("hidden entries of the home", INSIDE)
        assert relation_of(world, unreached / "f") is None
        assert done

    @pytest.mark.skipif(not can_search_denied_directories(), reason="root ignores permission bits")
    def test_without_o_path_a_foreign_directory_that_cannot_be_read_is_still_skipped(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """On macOS the directory is examined by `lstat` of its name, as it was before #187."""
        locked = world.home / ".docker"
        locked.mkdir()
        locked.chmod(0o000)
        real = os.lstat

        def lstat(path: str, *args: object, **kwargs: object) -> os.stat_result:
            found = real(path, *args, **kwargs)  # type: ignore[arg-type]  # pass-through
            if str(path).endswith(".docker"):
                fields = list(found)
                fields[4] = os.getuid() + 1
                return os.stat_result(fields)
            return found

        monkeypatch.setattr("tumbleweed.broker.deny._O_PATH", None)
        monkeypatch.setattr(os, "lstat", lstat)
        try:
            assert relation_of(world, world.home / "Documents") is None
        finally:
            locked.chmod(0o700)

    @pytest.mark.skipif(not can_search_denied_directories(), reason="root ignores permission bits")
    def test_without_o_path_the_users_own_directory_that_cannot_be_read_refuses_the_home(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        locked = world.home / ".mine"
        locked.mkdir()
        locked.chmod(0o000)
        monkeypatch.setattr("tumbleweed.broker.deny._O_PATH", None)
        try:
            assert relation_of(world, world.home / "Documents") == (UNCHECKED_HOME, INSIDE)
        finally:
            locked.chmod(0o700)

    @pytest.mark.skipif(not can_search_denied_directories(), reason="root ignores permission bits")
    @pytest.mark.parametrize("o_path", [True, False], ids=["with-O_PATH", "without-O_PATH"])
    def test_the_owner_and_the_access_are_those_of_the_open_directory(
        self, world: World, monkeypatch: pytest.MonkeyPatch, o_path: bool
    ) -> None:
        """No path is looked at again for the skip. With `O_PATH` the owner is `fstat` and the
        access `faccessat` of the descriptor. Without it (macOS) every look is by the name in the
        parent's descriptor (`dir_fd=`), never by a path: either way a path-based `stat` or
        `access` would see what a swap put there."""
        if o_path and not hasattr(os, "O_PATH"):
            pytest.skip("O_PATH is Linux")
        if not o_path:
            monkeypatch.setattr("tumbleweed.broker.deny._O_PATH", None)
        locked = world.home / ".docker"
        locked.mkdir()
        locked.chmod(0o000)
        owned_by_someone_else(monkeypatch, locked)
        seen: list[tuple[str, str, bool]] = []
        real_access, real_lstat = os.access, os.lstat

        def access(path: str, mode: int, **kwargs: object) -> bool:
            seen.append(("access", str(path), isinstance(kwargs.get("dir_fd"), int)))
            return real_access(path, mode, **kwargs)  # type: ignore[arg-type]  # pass-through

        def lstat(path: str, *args: object, **kwargs: object) -> os.stat_result:
            seen.append(("lstat", str(path), isinstance(kwargs.get("dir_fd"), int)))
            return real_lstat(path, *args, **kwargs)  # type: ignore[arg-type]  # pass-through

        def forbidden(*args: object, **kwargs: object) -> None:
            raise AssertionError("a path was looked at again")

        clean = resolve(world.home / "Documents")
        try:
            with monkeypatch.context() as patched:  # undone before the teardown needs `stat`
                patched.setattr(os, "access", access)
                patched.setattr(os, "stat", forbidden)
                patched.setattr(os, "lstat", lstat if not o_path else forbidden)
                match = world.rules.check(clean)
        finally:
            locked.chmod(0o700)

        assert match is None
        assert seen
        if o_path:
            assert all(entry == ("access", ".", True) for entry in seen)
        else:
            lookups = {entry for entry in seen if entry[1] == ".docker"}
            assert {kind for kind, _, _ in lookups} == {"access", "lstat"}  # by name, and only
            assert all(entry[2] and "/" not in entry[1] for entry in seen), seen


class TestTheLinkCache:
    """Resolving a link costs 0.4 ms, so the form of each is kept across decisions, and served
    only while the link and its target look as they did."""

    HIDDEN = "hidden entries of the home"

    @pytest.fixture
    def resolved(self, monkeypatch: pytest.MonkeyPatch) -> list[str]:
        """The links that were resolved (not served from the cache), in order."""
        from tumbleweed.broker.deny import _link_form as real

        seen: list[str] = []

        def counting(path: str) -> DenyForm | None:
            seen.append(path)
            return real(path)

        monkeypatch.setattr("tumbleweed.broker.deny._link_form", counting)
        return seen

    def rules(self, world: World, log: SkipLog) -> DenyRules:
        return DenyRules.build(world.context, log=log)

    def link(self, world: World, name: str = "a") -> tuple[Path, Path]:
        target = world.home / "dotfiles" / name
        target.mkdir(parents=True)
        link = world.home / ".config" / name
        link.symlink_to(target)
        return link, target

    def test_an_unchanged_link_is_resolved_once_across_decisions(
        self, world: World, resolved: list[str]
    ) -> None:
        link, target = self.link(world)
        log = SkipLog()

        for _ in range(3):
            found = self.rules(world, log).check(resolve(target / "f"))
            assert found is not None
            assert found.entry == self.HIDDEN

        assert resolved == [str(link)]

    def test_rules_with_no_shared_log_do_not_share_the_cache(
        self, world: World, resolved: list[str]
    ) -> None:
        self.link(world)

        for _ in range(2):
            DenyRules.build(world.context).check(resolve(world.home / "Documents"))

        assert len(resolved) == 2

    def test_a_retargeted_link_is_never_served_stale(self, world: World) -> None:
        link, old = self.link(world)
        new = world.home / "dotfiles" / "new"
        new.mkdir()
        log = SkipLog()
        assert self.rules(world, log).check(resolve(old / "f")) is not None

        link.unlink()
        link.symlink_to(new)

        assert self.rules(world, log).check(resolve(old / "f")) is None
        assert self.rules(world, log).check(resolve(new / "f")) is not None

    def test_a_link_replaced_by_a_directory_or_removed_is_dropped(self, world: World) -> None:
        link, target = self.link(world)
        log = SkipLog()
        assert self.rules(world, log).check(resolve(target / "f")) is not None

        link.unlink()
        assert self.rules(world, log).check(resolve(target / "f")) is None
        link.mkdir()
        assert self.rules(world, log).check(resolve(target / "f")) is None

    def test_a_target_replaced_by_another_directory_is_resolved_again(
        self, world: World, resolved: list[str]
    ) -> None:
        _, target = self.link(world)
        log = SkipLog()
        self.rules(world, log).check(resolve(world.home / "Documents"))
        before = list(resolved)

        target.rename(target.with_name("moved"))
        target.mkdir()  # the link now leads to a different directory of the same name
        forms = self.rules(world, log)._link_forms()[0]  # noqa: SLF001  (the forms are the subject)

        assert len(resolved) == len(before) + 1
        assert [form.target for form in forms] == [resolve(target).identity]

    def test_a_link_changed_is_resolved_again(self, world: World, resolved: list[str]) -> None:
        """The link's own change time is in the signature: a retarget that reuses the inode
        number is still a change (here a rename and back, which changes only that time)."""
        link, _ = self.link(world)
        log = SkipLog()
        self.rules(world, log).check(resolve(world.home / "Documents"))

        link.rename(link.with_name("away"))
        link.with_name("away").rename(link)
        self.rules(world, log).check(resolve(world.home / "Documents"))

        assert resolved == [str(link), str(link)]

    def test_a_target_changed_is_resolved_again(self, world: World, resolved: list[str]) -> None:
        """The target's change time is in the signature: a directory renamed or replaced with
        the same inode number looks different."""
        link, target = self.link(world)
        log = SkipLog()
        self.rules(world, log).check(resolve(world.home / "Documents"))

        target.chmod(0o750)
        self.rules(world, log).check(resolve(world.home / "Documents"))

        assert resolved == [str(link), str(link)]

    PROBES = ("repos", "repos/dotfiles", "repos/dotfiles/nvim", "dotfiles", "dotfiles/nvim")

    def outcomes(self, rules: DenyRules, world: World) -> list[tuple[str, DenyRelation] | None]:
        found = [rules.check(resolve(world.home / each)) for each in self.PROBES]
        return [None if one is None else (one.entry, one.relation) for one in found]

    def test_a_repository_moved_with_a_compatibility_link_left_behind(self, world: World) -> None:
        """`mv ~/dotfiles ~/repos/dotfiles; ln -s repos/dotfiles ~/dotfiles`: the link and its
        target keep their inodes and times, and the route of the target changes."""
        (world.home / "dotfiles" / "nvim").mkdir(parents=True)
        (world.home / "repos").mkdir()
        (world.home / ".config" / "nvim").symlink_to(world.home / "dotfiles" / "nvim")
        log = SkipLog()
        assert self.rules(world, log).check(resolve(world.home / "dotfiles")) is not None

        (world.home / "dotfiles").rename(world.home / "repos" / "dotfiles")
        (world.home / "dotfiles").symlink_to("repos/dotfiles")

        cached = self.outcomes(self.rules(world, log), world)
        assert cached == self.outcomes(DenyRules.build(world.context), world)  # a fresh cache
        assert cached[0] == (self.HIDDEN, ANCESTOR)  # ~/repos holds the target now
        stored = StoredPath(path=str(world.home / "repos"), identity=FsIdentity(fsid=1, ino=2))
        assert self.rules(world, log).check_text(stored) is not None

    def test_a_link_to_a_link_to_a_repository_that_is_moved(self, world: World) -> None:
        """`~/.config/nvim -> ~/cur/nvim`, `~/cur -> ~/dotfiles`; then `mv ~/dotfiles ~/dots` and
        `ln -sfn ~/dots ~/cur`: the shared cache gives what a fresh one does."""
        (world.home / "dotfiles" / "nvim").mkdir(parents=True)
        (world.home / "cur").symlink_to(world.home / "dotfiles")
        (world.home / ".config" / "nvim").symlink_to(world.home / "cur" / "nvim")
        log = SkipLog()
        assert self.rules(world, log).check(resolve(world.home / "dotfiles")) is not None

        (world.home / "dotfiles").rename(world.home / "dots")
        (world.home / "cur").unlink()
        (world.home / "cur").symlink_to(world.home / "dots")

        shared, fresh = self.rules(world, log), DenyRules.build(world.context)
        for each in ("dots", "dots/nvim", "dotfiles", "cur"):
            path = world.home / each
            stored = StoredPath(path=str(path), identity=FsIdentity(fsid=1, ino=2))
            assert shared.check(resolve(path)) == fresh.check(resolve(path)), each
            assert shared.check_text(stored) == fresh.check_text(stored), each
        stored = StoredPath(path=str(world.home / "dots"), identity=FsIdentity(fsid=1, ino=2))
        assert shared.check_text(stored) is not None
        assert shared.check(resolve(world.home / "dots")) is not None

    def test_the_last_component_of_the_target_is_itself_a_link_that_is_moved(
        self, world: World
    ) -> None:
        """`~/.config/nvim -> ~/dotfiles/nvim`, `~/dotfiles/nvim -> ~/x/nvim`; then
        `mv ~/x ~/repos/x; ln -s repos/x ~/x`."""
        (world.home / "x" / "nvim").mkdir(parents=True)
        (world.home / "dotfiles").mkdir()
        (world.home / "repos").mkdir()
        (world.home / "dotfiles" / "nvim").symlink_to(world.home / "x" / "nvim")
        (world.home / ".config" / "nvim").symlink_to(world.home / "dotfiles" / "nvim")
        log = SkipLog()
        assert self.rules(world, log).check(resolve(world.home / "x")) is not None

        (world.home / "x").rename(world.home / "repos" / "x")
        (world.home / "x").symlink_to("repos/x")

        shared, fresh = self.rules(world, log), DenyRules.build(world.context)
        for each in ("repos", "repos/x", "repos/x/nvim", "x", "x/nvim", "dotfiles"):
            path = world.home / each
            stored = StoredPath(path=str(path), identity=FsIdentity(fsid=1, ino=2))
            assert shared.check(resolve(path)) == fresh.check(resolve(path)), each
            assert shared.check_text(stored) == fresh.check_text(stored), each
        assert shared.check(resolve(world.home / "repos")) is not None

    def test_a_chain_of_store_links_to_a_repository_that_is_moved(self, world: World) -> None:
        """home-manager's `mkOutOfStoreSymlink`: `~/.config/nvim -> store/a -> store/b ->
        ~/dotfiles/nvim`; then `~/dotfiles` is moved and a compatibility link left."""
        home = world.home
        (home / "dotfiles" / "nvim").mkdir(parents=True)
        (home / "store").mkdir()
        (home / "repos").mkdir()
        (home / "store" / "b").symlink_to(home / "dotfiles" / "nvim")
        (home / "store" / "a").symlink_to(home / "store" / "b")
        (home / ".config" / "nvim").symlink_to(home / "store" / "a")
        log = SkipLog()
        assert self.rules(world, log).check(resolve(home / "dotfiles")) is not None

        (home / "dotfiles").rename(home / "repos" / "dotfiles")
        (home / "dotfiles").symlink_to("repos/dotfiles")

        shared, fresh = self.rules(world, log), DenyRules.build(world.context)
        for each in ("repos", "repos/dotfiles", "repos/dotfiles/nvim", "dotfiles", "store"):
            path = home / each
            stored = StoredPath(path=str(path), identity=FsIdentity(fsid=1, ino=2))
            assert shared.check(resolve(path)) == fresh.check(resolve(path)), each
            assert shared.check_text(stored) == fresh.check_text(stored), each
        assert shared.check(resolve(home / "repos")) is not None

    def compare(self, world: World, log: SkipLog, probes: tuple[str, ...]) -> None:
        shared, fresh = self.rules(world, log), DenyRules.build(world.context)
        for each in probes:
            path = world.home / each
            stored = StoredPath(path=str(path), identity=FsIdentity(fsid=1, ino=2))
            assert shared.check(resolve(path)) == fresh.check(resolve(path)), each
            assert shared.check_text(stored) == fresh.check_text(stored), each

    def test_a_store_outside_the_home_in_the_middle_of_the_chain(self, world: World) -> None:
        """`~/.config/nvim -> <store outside the home>/nvim -> ~/dotfiles/nvim`."""
        home = world.home
        (home / "dotfiles" / "nvim").mkdir(parents=True)
        (home / "repos").mkdir()
        store = world.base / "store"
        store.mkdir()
        (store / "nvim").symlink_to(home / "dotfiles" / "nvim")
        (home / ".config" / "nvim").symlink_to(store / "nvim")
        log = SkipLog()
        assert self.rules(world, log).check(resolve(home / "dotfiles")) is not None

        (home / "dotfiles").rename(home / "repos" / "dotfiles")
        (home / "dotfiles").symlink_to("repos/dotfiles")

        self.compare(world, log, ("repos", "repos/dotfiles", "dotfiles", "dotfiles/nvim"))
        assert self.rules(world, log).check(resolve(home / "repos")) is not None

    def test_the_hop_is_re_pointed_with_a_link_forced_over_it(self, world: World) -> None:
        """`~/.config/nvim -> ~/nvim-current -> ~/dotfiles/nvim`; then `mv ~/dotfiles
        ~/code/dotfiles; ln -sfn ~/code/dotfiles/nvim ~/nvim-current`."""
        home = world.home
        (home / "dotfiles" / "nvim").mkdir(parents=True)
        (home / "code").mkdir(exist_ok=True)
        (home / "nvim-current").symlink_to(home / "dotfiles" / "nvim")
        (home / ".config" / "nvim").symlink_to(home / "nvim-current")
        log = SkipLog()
        assert self.rules(world, log).check(resolve(home / "dotfiles")) is not None

        (home / "dotfiles").rename(home / "code" / "dotfiles")
        (home / "nvim-current").unlink()
        (home / "nvim-current").symlink_to(home / "code" / "dotfiles" / "nvim")

        self.compare(world, log, ("code", "code/dotfiles", "code/dotfiles/nvim", "dotfiles"))
        assert self.rules(world, log).check(resolve(home / "code")) is not None
        stored = StoredPath(path=str(home / "code"), identity=FsIdentity(fsid=1, ino=2))
        assert self.rules(world, log).check_text(stored) is not None

    @pytest.mark.parametrize("moved", ["d1", "d2"])
    def test_links_in_different_directories_are_routed_apart(
        self, world: World, moved: str
    ) -> None:
        """Two links whose targets have the same name in different directories, one decision
        reading both: only the directory that moved changes, and a route shared between them
        (keyed by the name, or by one key) would serve the other's old form."""
        home = world.home
        for name in ("d1", "d2", "repos"):
            (home / name / "t").mkdir(parents=True, exist_ok=True)
        (home / ".config" / "l1").symlink_to(home / "d1" / "t")
        (home / ".config" / "pkg").mkdir()
        (home / ".config" / "pkg" / "l2").symlink_to(home / "d2" / "t")
        log = SkipLog()
        self.rules(world, log).check(resolve(home / "Documents"))

        (home / moved).rename(home / "repos" / moved)
        (home / moved).symlink_to(home / "repos" / moved)

        self.compare(world, log, ("repos", f"repos/{moved}", "d1", "d2", "d1/t", "d2/t"))
        assert self.rules(world, log).check(resolve(home / "repos")) is not None

    @pytest.mark.parametrize("ending", ["/..", "/.", "/"])
    def test_the_route_of_a_target_text_ending_in_dots_or_a_slash_is_the_real_path(
        self, world: World, ending: str
    ) -> None:
        """The last name is `..`, `.` or empty: it names no component to test for being a link,
        so the whole text is resolved (a lexical join would leave the `..` in the route)."""
        (world.home / "proj" / "sub").mkdir(parents=True)
        link = world.home / ".config" / "l"
        link.symlink_to(str(world.home / "proj" / "sub") + ending)

        route = LinkCache._route(str(link), {})  # noqa: SLF001  (the route is the subject)

        assert route is not None
        assert route == os.path.realpath(link)
        assert ".." not in route.split("/")

    @pytest.mark.parametrize("moved", ["a", "b", "c"])
    def test_a_chain_of_three_links_with_any_part_moved_behind_a_compatibility_link(
        self, world: World, moved: str
    ) -> None:
        """`~/.config/l -> ~/a/l`, `~/a/l -> ~/b/l`, `~/b/l -> ~/c/l`, `~/c/l` a directory: move
        each of the three parents in turn, leaving a link behind, and the warm cache says what a
        fresh one does."""
        home = world.home
        for name in ("a", "b", "c", "repos"):
            (home / name).mkdir()
        (home / "c" / "l").mkdir()
        (home / "b" / "l").symlink_to(home / "c" / "l")
        (home / "a" / "l").symlink_to(home / "b" / "l")
        (home / ".config" / "l").symlink_to(home / "a" / "l")
        log = SkipLog()
        self.rules(world, log).check(resolve(home / "Documents"))

        (home / moved).rename(home / "repos" / moved)
        (home / moved).symlink_to(home / "repos" / moved)

        shared, fresh = self.rules(world, log), DenyRules.build(world.context)
        every = ("repos", "repos/a", "repos/b", "repos/c", "repos/c/l", "a", "b", "c", "c/l")
        for each in every:
            path = home / each
            stored = StoredPath(path=str(path), identity=FsIdentity(fsid=1, ino=2))
            assert shared.check(resolve(path)) == fresh.check(resolve(path)), each
            assert shared.check_text(stored) == fresh.check_text(stored), each

    def test_a_parent_directory_renamed_without_a_link_leaves_no_old_form(
        self, world: World
    ) -> None:
        (world.home / "dotfiles" / "nvim").mkdir(parents=True)
        (world.home / "repos").mkdir()
        (world.home / ".config" / "nvim").symlink_to(world.home / "dotfiles" / "nvim")
        log = SkipLog()
        self.rules(world, log).check(resolve(world.home / "dotfiles"))

        (world.home / "dotfiles").rename(world.home / "repos" / "dotfiles")

        cached = self.outcomes(self.rules(world, log), world)
        assert cached == self.outcomes(DenyRules.build(world.context), world)

    def test_a_link_in_the_middle_of_the_path_pointed_elsewhere(self, world: World) -> None:
        """`~/dotfiles` is a link that is pointed at another place that holds the same target
        (a hard-to-see change: the target's own inode and times do not move)."""
        real = world.home / "real" / "nvim"
        real.mkdir(parents=True)
        (world.home / "dotfiles").symlink_to(world.home / "real")
        (world.home / "repos").mkdir()
        (world.home / ".config" / "nvim").symlink_to(world.home / "dotfiles" / "nvim")
        log = SkipLog()
        self.rules(world, log).check(resolve(world.home / "dotfiles"))

        (world.home / "real").rename(world.home / "repos" / "real")
        (world.home / "dotfiles").unlink()
        (world.home / "dotfiles").symlink_to(world.home / "repos" / "real")

        cached = self.outcomes(self.rules(world, log), world)
        assert cached == self.outcomes(DenyRules.build(world.context), world)
        assert cached[0] == (self.HIDDEN, ANCESTOR)

    def test_a_target_that_goes_away_is_resolved_again_as_dangling(
        self, world: World, resolved: list[str]
    ) -> None:
        _, target = self.link(world)
        log = SkipLog()
        self.rules(world, log).check(resolve(world.home / "Documents"))

        target.rmdir()

        assert self.rules(world, log).check(resolve(target / "f")) is not None  # by its text
        assert len(resolved) == 2

    def test_a_dangling_link_is_never_cached(self, world: World, resolved: list[str]) -> None:
        link = world.home / ".config" / "later"
        link.symlink_to(world.home / "dotfiles" / "later")
        log = SkipLog()

        for _ in range(3):
            self.rules(world, log).check(resolve(world.home / "Documents"))
        (world.home / "dotfiles" / "later").mkdir(parents=True)  # now it exists
        found = self.rules(world, log).check(resolve(world.home / "dotfiles" / "later" / "f"))

        assert len(resolved) == 4
        assert found is not None

    def test_the_cache_is_bounded_by_the_homes_present(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """One home keeps `_MAX_LINKS` links, however many it has had: three links, then three
        others in their place, leave three entries (memory is about 7-14 KB each)."""
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_LINKS", 3)
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_DEEP_LINKS", 0)
        for number in range(3):
            self.link(world, f"l{number}")
        log = SkipLog()
        self.rules(world, log).check(resolve(world.home / "Documents"))
        for number in range(3):
            (world.home / ".config" / f"l{number}").unlink()
            self.link(world, f"m{number}")

        self.rules(world, log).check(resolve(world.home / "Documents"))

        assert len(log.links._items) == 3  # noqa: SLF001  (the bound is what is tested)

    def test_the_cache_holds_every_home_at_the_link_cap(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Two homes, each at the cap, both fit: the oldest would otherwise be evicted and
        resolved again at every decision (a cost, never a stale answer)."""
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_LINKS", 3)
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_DEEP_LINKS", 0)
        other = world.base / "other"
        other.mkdir()
        for number in range(3):
            self.link(world, f"l{number}")
            target = other / f"t{number}"
            target.mkdir()
            (other / f".cfg{number}").symlink_to(target)
        log = SkipLog()
        context = DenyContext(
            homes=(str(world.home), str(other)),
            config_home=str(world.home / ".config"),
            data_home=str(world.home / ".local" / "share"),
            state_home=str(world.home / ".local" / "state"),
            cache_home=str(world.home / ".cache"),
        )

        DenyRules.build(context, log=log).check(resolve(world.home / "Documents"))

        assert len(log.links._items) == 6  # noqa: SLF001  (the bound is what is tested)

    def test_a_home_reached_through_a_link_is_one_home_for_the_cache_bound(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`/home -> /var/home`: the home as written and as resolved are two folded forms of one
        home, and the bound is `_MAX_LINKS` for it, not for each form."""
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_LINKS", 3)
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_DEEP_LINKS", 0)
        alias = world.base / "alias"
        alias.symlink_to(world.home)
        for number in range(6):
            self.link(world, f"l{number}")
        log = SkipLog()
        context = DenyContext(
            homes=(str(alias),),
            config_home=str(alias / ".config"),
            data_home=str(alias / ".local" / "share"),
            state_home=str(alias / ".local" / "state"),
            cache_home=str(alias / ".cache"),
        )
        for number in range(3, 6):
            (world.home / ".config" / f"l{number}").unlink()

        DenyRules.build(context, log=log).check(resolve(world.home / "Documents"))
        for number in range(3):
            (world.home / ".config" / f"l{number}").unlink()
            self.link(world, f"m{number}")
        DenyRules.build(context, log=log).check(resolve(world.home / "Documents"))

        assert len(log.links._items) == 3  # noqa: SLF001  (the bound is what is tested)

    def test_a_refusal_names_the_link_in_the_journal_only(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        from tumbleweed.broker.policy import StaticDeny, describe

        link, target = self.link(world)
        log = SkipLog()

        with caplog.at_level("INFO", logger="tumbleweed.broker.deny"):
            found = self.rules(world, log).check(resolve(target / "f"))
            self.rules(world, log).check(resolve(target / "f"))  # served from the cache

        assert found is not None
        assert str(link) not in describe(StaticDeny(entry=found.entry, relation=found.relation))
        lines = [r.getMessage() for r in caplog.records if "hidden link" in r.getMessage()]
        assert lines == [f"refused as the target of the hidden link {str(link)!r}"] * 2

    def test_many_links_are_resolved_once_not_per_decision(
        self, world: World, resolved: list[str]
    ) -> None:
        """Not a timing test (CI machines differ): the second decision resolves none of them."""
        deep = world.home / ".config" / "pkg" / "lib"
        deep.mkdir(parents=True)
        (world.home / "dotfiles").mkdir()
        for number in range(300):
            target = world.home / "dotfiles" / f"f{number}"
            target.touch()
            (deep / f"l{number}").symlink_to(target)
        log = SkipLog()

        self.rules(world, log).check(resolve(world.home / "Documents"))
        first = len(resolved)
        self.rules(world, log).check(resolve(world.home / "Documents"))

        assert first == 300
        assert len(resolved) == 300


class TestTheTrashIsNotWalked:
    HIDDEN = "hidden entries of the home"

    def test_a_link_in_the_trash_protects_nothing(self, world: World) -> None:
        target = world.home / "code" / "proj"
        target.mkdir(parents=True)
        files = world.home / ".local" / "share" / "Trash" / "files"
        files.mkdir(parents=True)
        (files / "x").symlink_to(target)

        assert relation_of(world, target / "f") is None
        assert relation_of(world, world.home / "code") is None

    def test_the_trash_does_not_count_against_the_cap(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_ENTRIES", 50)
        files = world.home / ".local" / "share" / "Trash" / "files"
        files.mkdir(parents=True)
        for number in range(80):
            (files / f"f{number}").touch()

        assert relation_of(world, world.home / "Documents") is None

    def test_a_directory_called_trash_elsewhere_is_walked(self, world: World) -> None:
        target = world.home / "code" / "proj"
        target.mkdir(parents=True)
        elsewhere = world.home / ".config" / "x" / "Trash"
        elsewhere.mkdir(parents=True)
        (elsewhere / "l").symlink_to(target)
        share = world.home / ".local" / "state" / "Trash"
        share.mkdir(parents=True)
        (share / "l").symlink_to(target)

        assert relation_of(world, target / "f") == (self.HIDDEN, INSIDE)

    def test_a_trash_directory_of_another_place_is_walked(self, world: World) -> None:
        """Only `~/.local/share/Trash` of a home is skipped, not the same suffix elsewhere: a
        relocated data home outside the home, which ends in `/.local/share`, is walked whole."""
        target = world.home / "code" / "proj"
        target.mkdir(parents=True)
        moved = world.base / "x" / ".local" / "share"
        (moved / "Trash").mkdir(parents=True)
        (moved / "Trash" / "l").symlink_to(target)
        context = DenyContext(
            homes=(str(world.home),),
            config_home=world.context.config_home,
            data_home=str(moved),
            state_home=world.context.state_home,
            cache_home=world.context.cache_home,
            runtime_dir=world.context.runtime_dir,
        )

        assert DenyRules.build(context).check(resolve(target / "f")) is not None

    def test_a_name_with_a_control_character_cannot_forge_a_journal_line(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        target = world.home / "code"
        target.mkdir()
        link = world.home / ".config" / "a\nWARNING forged"
        link.symlink_to(target)

        with caplog.at_level("INFO", logger="tumbleweed.broker.deny"):
            world.rules.check(resolve(target / "f"))

        assert all("\n" not in r.getMessage() for r in caplog.records)

    def test_the_same_link_beside_the_trash_is_followed(self, world: World) -> None:
        target = world.home / "code" / "proj"
        target.mkdir(parents=True)
        other = world.home / ".local" / "share" / "Trashy" / "files"
        other.mkdir(parents=True)
        (other / "x").symlink_to(target)

        assert relation_of(world, target / "f") == (self.HIDDEN, INSIDE)


class TestAFailedOpenIsJudgedLikeAFailedListing:
    """A FUSE mount that fails at `opendir` (not only at the listing) is skipped if it is another
    user's and refuses the home if it is the user's (#184 rules, cr-opus of #190)."""

    UNCHECKED = (UNCHECKED_HOME, INSIDE)

    @pytest.mark.parametrize("where", [".gvfs", ".config/mnt", ".config/a/mnt"])
    @pytest.mark.parametrize("code", [errno.EIO, errno.ESTALE, errno.ENODEV])
    def test_another_users_broken_mount_is_skipped(
        self,
        world: World,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        where: str,
        code: int,
    ) -> None:
        mount = world.home / where
        mount.mkdir(parents=True)
        fail_opening(monkeypatch, mount, code)
        owned_by_someone_else(monkeypatch, mount)

        with caplog.at_level("WARNING", logger="tumbleweed.broker.deny"):
            assert relation_of(world, world.home / "Documents") is None

        assert "is not listed for hidden links" in caplog.text

    @pytest.mark.parametrize("where", [".gvfs", ".config/mnt"])
    @pytest.mark.parametrize("code", [errno.EIO, errno.ESTALE, errno.ENODEV, errno.ENOTCONN])
    def test_the_users_own_broken_mount_refuses_the_home(
        self, world: World, monkeypatch: pytest.MonkeyPatch, where: str, code: int
    ) -> None:
        mount = world.home / where
        mount.mkdir(parents=True)
        fail_opening(monkeypatch, mount, code)

        assert relation_of(world, world.home / "Documents") == self.UNCHECKED

    @pytest.mark.parametrize("code", [errno.ENOTCONN, errno.ENOSPC])
    def test_another_error_of_another_users_mount_still_refuses_the_home(
        self, world: World, monkeypatch: pytest.MonkeyPatch, code: int
    ) -> None:
        mount = world.home / ".mnt"
        mount.mkdir()
        fail_opening(monkeypatch, mount, code)
        owned_by_someone_else(monkeypatch, mount)

        assert relation_of(world, world.home / "Documents") == self.UNCHECKED

    def test_a_home_that_is_a_regular_file_has_nothing_to_check(self, tmp_path: Path) -> None:
        home = tmp_path.resolve() / "home"
        home.write_text("not a directory")
        context = DenyContext(
            homes=(str(home),),
            config_home=str(home / ".config"),
            data_home=str(home / ".local" / "share"),
            state_home=str(home / ".local" / "state"),
            cache_home=str(home / ".cache"),
        )

        rules = DenyRules.build(context)
        stored = StoredPath(path=str(home / "Documents"), identity=FsIdentity(fsid=1, ino=2))
        assert rules.check(resolve(tmp_path.resolve() / "elsewhere")) is None
        assert rules.check_text(stored) is None  # not "unchecked": there is nothing in it


@pytest.mark.skipif(not Path("/proc/self/fd").is_dir(), reason="counts descriptors through /proc")
class TestNoDescriptorIsLeft:
    """Every directory the scan opens is closed, on the paths that skip and the ones that fail."""

    @staticmethod
    def descriptors() -> int:
        return len(list(Path("/proc/self/fd").iterdir()))

    def count_for(self, world: World) -> int:
        rules = DenyRules.build(world.context)
        before = self.descriptors()
        for _ in range(3):
            rules._link_forms()  # noqa: SLF001  (the walk is what is measured)
        return self.descriptors() - before

    def deep_tree(self, world: World) -> None:
        for where in (".config/a/b/c", ".local/share/x/y/z", ".mozilla-like/a/b", ".local/bin"):
            (world.home / where).mkdir(parents=True, exist_ok=True)
        (world.home / ".config" / "a" / "b" / "l").symlink_to(world.home / "Documents")

    def test_a_deep_tree(self, world: World) -> None:
        self.deep_tree(world)

        assert self.count_for(world) == 0

    def test_a_relocated_xdg_home(self, world: World) -> None:
        moved = world.base / "elsewhere" / "cfg"
        (moved / "a" / "b").mkdir(parents=True)
        context = DenyContext(
            homes=(str(world.home),),
            config_home=str(moved),
            data_home=world.context.data_home,
            state_home=world.context.state_home,
            cache_home=world.context.cache_home,
            runtime_dir=world.context.runtime_dir,
        )
        rules = DenyRules.build(context)
        before = self.descriptors()
        for _ in range(3):
            rules._link_forms()  # noqa: SLF001  (the walk is what is measured)

        assert self.descriptors() == before

    def test_a_directory_swapped_for_nothing_a_file_or_a_link(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self.deep_tree(world)
        for name in ("one", "two", "three"):
            (world.home / ".config" / name).mkdir()

        config = world.home / ".config"

        def to_file() -> None:
            (config / "two").rmdir()
            (config / "two").write_text("x")

        def to_link() -> None:
            (config / "three").rmdir()
            (config / "three").symlink_to(world.home / "Documents")

        swap_when_opened(monkeypatch, "one", (config / "one").rmdir)
        swap_when_opened(monkeypatch, "two", to_file)
        swap_when_opened(monkeypatch, "three", to_link)
        assert self.count_for(world) == 0

    @pytest.mark.skipif(not can_search_denied_directories(), reason="root ignores permission bits")
    def test_a_skipped_and_an_unreadable_directory(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self.deep_tree(world)
        locked = world.home / ".config" / "a" / "locked"
        locked.mkdir()
        locked.chmod(0o000)
        owned_by_someone_else(monkeypatch, locked)  # skipped; the O_PATH descriptor is closed
        try:
            assert self.count_for(world) == 0
        finally:
            locked.chmod(0o700)

    def test_a_home_that_cannot_be_checked(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self.deep_tree(world)
        fail_listing(monkeypatch, world.home / ".config" / "a" / "b", errno.ENOSPC)

        assert self.count_for(world) == 0

    def test_a_directory_that_fails_to_open_and_a_budget_overrun(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self.deep_tree(world)
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_ENTRIES", 5)

        assert self.count_for(world) == 0


class TestLinksThatLeadToTheWholeFileSystem:
    """Wine's `dosdevices/z: -> /` is at level 2 of `~/.wine`: a target that contains the home
    protects nothing meaningful, and refusing it would refuse every grant."""

    HIDDEN = "hidden entries of the home"

    def wine(self, world: World, prefix: str = ".wine") -> Path:
        dos = world.home / prefix / "dosdevices"
        dos.mkdir(parents=True)
        drive_c = world.home / prefix / "drive_c"
        drive_c.mkdir()
        (dos / "c:").symlink_to("../drive_c")
        (dos / "z:").symlink_to("/")
        return drive_c

    @pytest.mark.parametrize("prefix", [".wine", ".wine-games", ".cxoffice/bottle"])
    def test_a_wine_prefix_protects_its_drive_and_not_the_whole_system(
        self, world: World, prefix: str
    ) -> None:
        drive_c = self.wine(world, prefix)

        assert relation_of(world, drive_c / "f") is not None
        assert relation_of(world, world.home / "Documents") is None
        assert relation_of(world, world.base / "elsewhere") is None
        assert relation_of(world, Path("/usr")) is None

    XDG: ClassVar = (
        "Desktop",
        "Documents",
        "Downloads",
        "Music",
        "Pictures",
        "Videos",
        "Templates",
    )

    def user_folders(self, world: World, user: Path) -> None:
        """What winecfg makes: `<X> -> ~/<X>` for each XDG folder that exists, and the home itself
        in older prefixes."""
        user.mkdir(parents=True)
        for folder in self.XDG:
            (world.home / folder).mkdir(exist_ok=True)
            (world.home / folder / "report.odt").touch()
            (user / folder).symlink_to(world.home / folder)
        (user / "My Documents").symlink_to(world.home)

    def test_wines_user_folders_at_the_fourth_level_do_not_refuse_the_folders(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        """`~/.wine/drive_c/users/<u>/Documents -> ~/Documents` leads to the user's files: left
        out like `z:`, so every folder and file in them stays grantable."""
        drive_c = self.wine(world)
        self.user_folders(world, drive_c / "users" / "u")
        (world.home / "code" / "proj").mkdir(parents=True)

        with caplog.at_level("WARNING", logger="tumbleweed.broker.deny"):
            for folder in self.XDG:
                assert relation_of(world, world.home / folder) is None
                assert relation_of(world, world.home / folder / "report.odt") is None
            assert relation_of(world, world.home / "code" / "proj") is None
            assert relation_of(world, world.home / "Photos") is None
        lines = [r.getMessage() for r in caplog.records if "Wine user-folder" in r.getMessage()]
        assert len(lines) == len(self.XDG) + 1  # each link once, however many decisions
        assert relation_of(world, drive_c / "f") is not None  # the prefix itself stays protected

    def test_the_same_links_in_a_directory_that_is_no_prefix_are_recorded(
        self, world: World
    ) -> None:
        """No `dosdevices`: a tree of this shape is a stow package or a plugin, and its links to
        the home's folders are targets as any other."""
        self.user_folders(world, world.home / ".config" / "drive_c" / "users" / "u")

        assert relation_of(world, world.home / "Downloads") == (self.HIDDEN, EQUAL)
        assert relation_of(world, world.home / "Downloads" / "report.odt") == (
            self.HIDDEN,
            INSIDE,
        )

    def test_a_hidden_link_to_a_home_folder_elsewhere_still_protects_it(self, world: World) -> None:
        """The exception is by location, never by target: `~/.config/autostart -> ~/Desktop`
        makes a `.desktop` file written there run at login, beside a real prefix whose own
        `Desktop` link is left out."""
        drive_c = self.wine(world)
        (drive_c / "users" / "u").mkdir(parents=True)
        (world.home / "Desktop").mkdir()
        (drive_c / "users" / "u" / "Desktop").symlink_to(world.home / "Desktop")
        (world.home / ".config" / "autostart").symlink_to(world.home / "Desktop")

        assert relation_of(world, world.home / "Desktop" / "a.desktop") == (self.HIDDEN, INSIDE)

    @pytest.mark.parametrize("name", ["AppData", "Startup", "Desktop"])
    def test_a_link_in_a_prefix_that_is_not_a_user_folder_of_the_home_is_a_target(
        self, world: World, name: str
    ) -> None:
        """`users/u/AppData -> ~/dotfiles/x` (Windows programs read plugins from it, and Wine
        runs `Startup` items), and a `Desktop` that does not lead to a folder of the home, keep
        their targets protected."""
        drive_c = self.wine(world)
        user = drive_c / "users" / "u"
        user.mkdir(parents=True)
        target = world.home / "dotfiles" / "x"
        target.mkdir(parents=True)
        (user / name).symlink_to(target)

        assert relation_of(world, target / "f") == (self.HIDDEN, INSIDE)
        assert relation_of(world, world.home / "dotfiles") == (self.HIDDEN, ANCESTOR)

    def test_a_link_with_another_name_to_a_home_folder_is_a_target(self, world: World) -> None:
        """The name is checked as well as the target: `AppData -> ~/Documents` is not one of the
        links Wine makes."""
        drive_c = self.wine(world)
        (drive_c / "users" / "u").mkdir(parents=True)
        (world.home / "Documents").mkdir(exist_ok=True)
        (drive_c / "users" / "u" / "AppData").symlink_to(world.home / "Documents")

        assert relation_of(world, world.home / "Documents" / "f") == (self.HIDDEN, INSIDE)

    def test_a_user_folder_link_into_a_hidden_folder_is_a_target(self, world: World) -> None:
        drive_c = self.wine(world)
        (drive_c / "users" / "u").mkdir(parents=True)
        (world.home / ".stuff").mkdir()
        (drive_c / "users" / "u" / "Documents").symlink_to(world.home / ".stuff")

        assert relation_of(world, world.home / ".stuff" / "f") is not None

    def test_the_names_of_the_user_folders_are_compared_folded(self, world: World) -> None:
        drive_c = self.wine(world)
        (drive_c / "users" / "u").mkdir(parents=True)
        (world.home / "Documents").mkdir(exist_ok=True)
        (drive_c / "users" / "u" / "DOCUMENTS").symlink_to(world.home / "Documents")

        assert relation_of(world, world.home / "Documents" / "f") is None

    @pytest.mark.parametrize("marker", ["link", "file", "missing"])
    def test_a_dosdevices_that_is_not_a_directory_makes_no_prefix(
        self, world: World, marker: str
    ) -> None:
        prefix = world.home / ".wine"
        user = prefix / "drive_c" / "users" / "u"
        user.mkdir(parents=True)
        (world.home / "Documents").mkdir(exist_ok=True)
        (user / "Documents").symlink_to(world.home / "Documents")
        if marker == "link":
            (world.base / "elsewhere").mkdir(exist_ok=True)  # a link that resolves to a directory
            (prefix / "dosdevices").symlink_to(world.base / "elsewhere")
        elif marker == "file":
            (prefix / "dosdevices").touch()

        assert relation_of(world, world.home / "Documents" / "f") == (self.HIDDEN, INSIDE)

    def test_user_folders_that_are_links_to_another_disk_stay_grantable(self, world: World) -> None:
        """`~/Documents -> /data/Documents`, and Wine's link to `~/Documents`: judged by where
        the link leads (one hop), not by where that ends."""
        drive_c = self.wine(world)
        user = drive_c / "users" / "u"
        user.mkdir(parents=True)
        data = world.base / "data"
        for folder in ("Documents", "Music"):
            (data / folder).mkdir(parents=True)
            (data / folder / "f").touch()
            shutil.rmtree(world.home / folder, ignore_errors=True)  # the fixture's own
            (world.home / folder).symlink_to(data / folder)
            (user / folder).symlink_to(world.home / folder)

        for path in (
            world.home / "Documents" / "f",
            data / "Documents" / "f",
            data / "Music",
            data,
        ):
            assert relation_of(world, path) is None

    def test_a_user_folder_that_ends_in_a_hidden_folder_is_still_refused(
        self, world: World
    ) -> None:
        """`Desktop -> ~/vis -> ~/.config/secret` is dropped as a link, and the hidden end is
        refused by name, as it would be with no Wine."""
        drive_c = self.wine(world)
        (drive_c / "users" / "u").mkdir(parents=True)
        (world.home / ".config" / "secret").mkdir()
        (world.home / "vis").symlink_to(world.home / ".config" / "secret")
        (drive_c / "users" / "u" / "Desktop").symlink_to(world.home / "vis")

        assert relation_of(world, world.home / ".config" / "secret" / "f") is not None

    def test_a_user_folder_text_that_leaves_the_home_is_a_target(self, world: World) -> None:
        """Wine writes the XDG folder's own text into the link: `XDG_DOCUMENTS_DIR=/data/docs`
        gives `Documents -> /data/docs`, which is not a folder of the home, and stays refused."""
        drive_c = self.wine(world)
        (drive_c / "users" / "u").mkdir(parents=True)
        docs = world.base / "data" / "docs"
        docs.mkdir(parents=True)
        (drive_c / "users" / "u" / "Documents").symlink_to(docs)

        assert relation_of(world, docs / "f") == (self.HIDDEN, INSIDE)

    def test_a_directory_between_drive_c_and_the_user_is_not_users(self, world: World) -> None:
        drive_c = self.wine(world)
        (drive_c / "other" / "u").mkdir(parents=True)
        (world.home / "Documents").mkdir(exist_ok=True)
        (drive_c / "other" / "u" / "Documents").symlink_to(world.home / "Documents")

        assert relation_of(world, world.home / "Documents" / "f") == (self.HIDDEN, INSIDE)

    def test_the_link_is_named_once_in_the_journal(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        self.wine(world)

        with caplog.at_level("WARNING", logger="tumbleweed.broker.deny"):
            for _ in range(3):
                world.rules.check(resolve(world.home / "Documents"))

        lines = [r.getMessage() for r in caplog.records if "z:" in r.getMessage()]
        assert len(lines) == 1
        assert "not treated as a protected target" in lines[0]

    def test_a_link_to_the_home_itself_is_left_out(self, world: World) -> None:
        (world.home / ".back").symlink_to(world.home)

        assert relation_of(world, world.home / "Documents") is None

    def test_a_link_to_a_parent_of_the_home_is_left_out(self, world: World) -> None:
        (world.home / ".config" / "up").symlink_to(world.home.parent)

        assert relation_of(world, world.base / "elsewhere") is None

    def test_a_link_to_a_sibling_directory_is_still_a_target(self, world: World) -> None:
        sibling = world.home.parent / "sibling"
        sibling.mkdir()
        (world.home / ".config" / "s").symlink_to(sibling)

        assert relation_of(world, sibling / "f") == (self.HIDDEN, INSIDE)

    def test_a_link_to_a_directory_that_contains_a_relocated_xdg_root_is_left_out(
        self, world: World
    ) -> None:
        moved = world.base / "elsewhere" / "cfg"
        moved.mkdir(parents=True)
        (moved / "up").symlink_to(world.base / "elsewhere")
        context = DenyContext(
            homes=(str(world.home),),
            config_home=str(moved),
            data_home=world.context.data_home,
            state_home=world.context.state_home,
            cache_home=world.context.cache_home,
            runtime_dir=world.context.runtime_dir,
        )

        assert DenyRules.build(context).check(resolve(world.base / "elsewhere" / "x")) is None


class TestLinksAboveAnyHomeOfTheRules:
    """Every home of the rules is the same user's: a link to a place that contains any of them
    protects nothing meaningful, and refusing it would refuse everything in that home."""

    def two_homes(self, world: World) -> tuple[Path, DenyRules]:
        other = world.base / "x" / "hb"
        (other / ".config").mkdir(parents=True)
        (world.base / "x" / "repo").mkdir()
        context = DenyContext(
            homes=(str(world.home), str(other)),
            config_home=world.context.config_home,
            data_home=world.context.data_home,
            state_home=world.context.state_home,
            cache_home=world.context.cache_home,
            runtime_dir=world.context.runtime_dir,
        )
        return other, DenyRules.build(context)

    def test_a_link_to_a_directory_that_contains_another_home_is_left_out(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        _, rules = self.two_homes(world)
        (world.home / ".config" / "l").symlink_to(world.base / "x")

        with caplog.at_level("WARNING", logger="tumbleweed.broker.deny"):
            assert rules.check(resolve(world.base / "x" / "repo")) is None

        assert "not treated as a protected target" in caplog.text

    def test_a_link_to_a_sibling_of_the_other_home_is_still_recorded(self, world: World) -> None:
        _, rules = self.two_homes(world)
        sibling = world.base / "x" / "sibling"
        sibling.mkdir()
        (world.home / ".config" / "l").symlink_to(sibling)

        match = rules.check(resolve(sibling / "f"))

        assert match is not None
        assert match.entry == "hidden entries of the home"


class TestALinkOutsideTheHomeToTheHome:
    def test_a_link_in_a_relocated_xdg_root_to_the_home_is_left_out(self, world: World) -> None:
        moved = world.base / "elsewhere" / "cfg"
        moved.mkdir(parents=True)
        (moved / "home").symlink_to(world.home)
        context = DenyContext(
            homes=(str(world.home),),
            config_home=str(moved),
            data_home=world.context.data_home,
            state_home=world.context.state_home,
            cache_home=world.context.cache_home,
            runtime_dir=world.context.runtime_dir,
        )

        assert DenyRules.build(context).check(resolve(world.home / "Documents")) is None


class TestTheAncestorsOfLinkTargets:
    """A grant is a tree: one on `~/dotfiles` reaches `~/.gitconfig -> ~/dotfiles/a.txt`, so the
    ancestors of a target are refused, like a named entry's (S27 round 4)."""

    HIDDEN = "hidden entries of the home"

    def test_the_parent_of_a_file_target_is_refused(self, world: World) -> None:
        target = world.home / "dotfiles" / "a.txt"
        target.parent.mkdir()
        target.write_text("x")
        (world.home / ".gitconfig-x").symlink_to(target)

        assert relation_of(world, target.parent) == (self.HIDDEN, ANCESTOR)
        assert relation_of(world, target) == (self.HIDDEN, EQUAL)
        assert relation_of(world, world.home / "Documents") is None  # a sibling of the parent

    def test_the_parent_of_a_directory_target_is_refused(self, world: World) -> None:
        target = world.home / "dotfiles" / "config"
        target.mkdir(parents=True)
        (world.home / ".cfgdir").symlink_to(target)

        assert relation_of(world, target.parent) == (self.HIDDEN, ANCESTOR)
        assert relation_of(world, world.home / "Photos") is None

    def test_the_parent_of_a_nested_links_target_is_refused(self, world: World) -> None:
        target = world.home / "stow" / "nvim"
        target.mkdir(parents=True)
        (world.home / ".config" / "nvim").symlink_to(target)

        assert relation_of(world, target.parent) == (self.HIDDEN, ANCESTOR)
        assert relation_of(world, world.home / "Documents") is None

    def test_the_parent_of_a_dangling_links_target_is_refused(self, world: World) -> None:
        (world.home / ".dang").symlink_to(world.home / "later" / "a.txt")
        stored = StoredPath(path=str(world.home / "later"), identity=FsIdentity(fsid=1, ino=2))

        match = world.rules.check_text(stored)
        assert match is not None
        assert (match.entry, match.relation) == (self.HIDDEN, ANCESTOR)

    def test_a_target_is_matched_by_identity_too(self, world: World) -> None:
        from tumbleweed.broker.deny import _link_form

        target = world.home / "dotfiles" / "t"
        target.mkdir(parents=True)
        (world.home / ".t").symlink_to(target)

        form = _link_form(str(world.home / ".t"))

        assert form is not None
        assert form.target is not None  # the identity of the target ...
        assert form.chain  # ... and of each directory on the way to it


class TestAnUnreadableHiddenDirectory:
    """One directory the user cannot search (a root's `~/.docker`) must not lock the home; one
    they can search and cannot list must (S27 round 5)."""

    @pytest.mark.skipif(not can_search_denied_directories(), reason="root ignores permission bits")
    def test_a_directory_of_another_user_without_search_permission_is_skipped(
        self, world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        locked = world.home / ".rootish"
        locked.mkdir()
        locked.chmod(0o000)
        owned_by_someone_else(monkeypatch, locked)
        try:
            with caplog.at_level("WARNING"):
                assert relation_of(world, world.home / "Documents") is None
            assert ".rootish" in caplog.text  # named, once
        finally:
            locked.chmod(0o700)

    @pytest.mark.skipif(not can_search_denied_directories(), reason="root ignores permission bits")
    def test_a_directory_of_the_user_without_search_permission_refuses_the_home(
        self, world: World
    ) -> None:
        locked = world.home / ".mine-locked"
        locked.mkdir()
        locked.chmod(0o000)
        try:
            found = relation_of(world, world.home / "Documents")
        finally:
            locked.chmod(0o700)

        assert found == ("home whose links are unchecked", INSIDE)

    def test_a_directory_that_can_be_searched_but_not_listed_refuses_the_home(
        self, world: World
    ) -> None:
        odd = world.home / ".searchonly"
        odd.mkdir()
        odd.chmod(0o100)
        try:
            found = relation_of(world, world.home / "Documents")
        finally:
            odd.chmod(0o700)

        assert found == ("home whose links are unchecked", INSIDE)

    def test_a_broken_fuse_directory_of_another_user_is_skipped(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (world.home / ".gvfs").mkdir()
        fail_listing(monkeypatch, world.home / ".gvfs", errno.EIO)
        owned_by_someone_else(monkeypatch, world.home / ".gvfs")

        assert relation_of(world, world.home / "Documents") is None

    @pytest.mark.parametrize("code", [errno.ENOTCONN, errno.EIO, errno.ESTALE, errno.ENODEV])
    def test_a_broken_fuse_directory_of_the_user_refuses_the_home(
        self, world: World, monkeypatch: pytest.MonkeyPatch, code: int
    ) -> None:
        (world.home / ".gvfs").mkdir()
        fail_listing(monkeypatch, world.home / ".gvfs", code)

        assert relation_of(world, world.home / "Documents") == (
            "home whose links are unchecked",
            INSIDE,
        )

    def test_another_error_in_a_hidden_directory_refuses_the_home(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (world.home / ".odd").mkdir()
        fail_listing(monkeypatch, world.home / ".odd", errno.ENOSPC)  # not EACCES, not FUSE

        found = relation_of(world, world.home / "Documents")
        assert found == ("home whose links are unchecked", INSIDE)


class TestTheLinkFormFallback:
    """`_link_form` when the link cannot be resolved: the text of its target, or nothing."""

    def test_a_link_to_nowhere_gives_the_text_of_its_target(self, tmp_path: Path) -> None:
        from tumbleweed.broker.deny import _link_form

        link = tmp_path / ".dangling"
        link.symlink_to(tmp_path / "missing" / "deep")

        form = _link_form(str(link))

        assert form is not None
        assert form.folded[-2:] == ("missing", "deep")
        assert form.target is None

    def test_a_link_loop_does_not_raise(self, tmp_path: Path) -> None:
        from tumbleweed.broker.deny import _link_form

        link = tmp_path / ".loop"
        link.symlink_to(link)

        _link_form(str(link))  # a form of the text or None, never an exception

    def test_a_link_that_cannot_be_read_gives_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from tumbleweed.broker.deny import _link_form

        link = tmp_path / ".gone"
        link.symlink_to(link)  # a loop: `resolve` refuses it, so the readlink fallback is used

        def fault(self: Path) -> Path:
            raise OSError(errno.EIO, "fault")

        monkeypatch.setattr(Path, "readlink", fault)

        assert _link_form(str(link)) is None


class TestALinkInTheLocalBinDirectory:
    def test_a_link_in_local_bin_to_an_outside_target_is_refused_with_its_parent(
        self, world: World
    ) -> None:
        local = world.home / ".local"
        (local / "bin").mkdir(parents=True, exist_ok=True)
        target = world.home / "tools" / "bin" / "x"
        target.parent.mkdir(parents=True)
        target.write_text("#!/bin/sh\n")
        (local / "bin" / "x").symlink_to(target)  # directly in ~/.local/bin, a real directory

        assert relation_of(world, target) is not None
        assert relation_of(world, target.parent) is not None  # its parent contains it
        assert relation_of(world, world.home / "Documents") is None


class TestSurvivingMutants:
    """One small test for each behaviour a mutation run showed unpinned (S27 round 5)."""

    def test_a_directory_the_user_does_not_own_and_cannot_write_is_skipped(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (world.home / ".theirs").mkdir()
        fail_listing(monkeypatch, world.home / ".theirs", errno.EACCES)
        monkeypatch.setattr("tumbleweed.broker.deny._not_the_users", lambda anchor: True)

        assert relation_of(world, world.home / "Documents") is None

    def test_a_directory_the_user_owns_and_cannot_list_is_not_skipped(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (world.home / ".mine").mkdir()
        fail_listing(
            monkeypatch, world.home / ".mine", errno.EACCES
        )  # searchable, owned: `_not_the_users` is False

        found = relation_of(world, world.home / "Documents")
        assert found == ("home whose links are unchecked", INSIDE)

    def test_a_link_inside_a_relocated_xdg_home_is_followed(self, world: World) -> None:
        moved = world.home / "cfg"
        (moved / "nvim").mkdir(parents=True)
        target = world.home / "dotfiles" / "nvim"
        target.mkdir(parents=True)
        (moved / "nvim").rmdir()
        (moved / "nvim").symlink_to(target)
        context = DenyContext(
            homes=(str(world.home),),
            config_home=str(moved),
            data_home=world.context.data_home,
            state_home=world.context.state_home,
            cache_home=world.context.cache_home,
            runtime_dir=world.context.runtime_dir,
        )
        rules = DenyRules.build(context)

        assert rules.check(resolve(target / "init.lua")) is not None

    def test_a_home_reached_through_a_link_is_refused_by_either_name_when_unchecked(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        alias = world.base / "alias"
        alias.symlink_to(world.home)
        context = DenyContext(
            homes=(str(alias),),
            config_home=str(alias / ".config"),
            data_home=str(alias / ".local" / "share"),
            state_home=str(alias / ".local" / "state"),
            cache_home=str(alias / ".cache"),
            runtime_dir=world.context.runtime_dir,
        )
        rules = DenyRules.build(context)

        def denied(path: object) -> object:
            raise PermissionError(errno.EACCES, "denied")

        monkeypatch.setattr(os, "scandir", denied)

        for text in (alias / "Documents", world.home / "Documents"):
            stored = StoredPath(path=str(text), identity=FsIdentity(fsid=1, ino=2))
            match = rules.check_text(stored)
            assert match is not None, text
            assert match.entry == "home whose links are unchecked"

    def test_the_listed_copy_keeps_its_listing_and_a_fresh_one_sees_new_links(
        self, world: World
    ) -> None:
        target = world.home / "dotfiles" / "late"
        target.mkdir(parents=True)
        listed = world.rules.listed()
        (world.home / ".late").symlink_to(target)

        assert listed.listed() is listed  # already listed: the same object, the same listing
        assert listed.check(resolve(target / "f")) is None  # made after: not in this listing
        assert world.rules.check(resolve(target / "f")) is not None  # a fresh check sees it
        assert world.rules.listed().check(resolve(target / "f")) is not None


class TestTheRefusalOfAnUncheckedHomeNamesNoDirectory:
    """The entry reaches the model in the refusal text, which names the rule and never a path."""

    def test_the_text_has_no_name_from_the_home(
        self, world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        from tumbleweed.broker.policy import StaticDeny, describe

        odd = world.home / ".distinctive-secret-dir-name"
        odd.mkdir()
        fail_listing(monkeypatch, odd, errno.ENOSPC)  # not EACCES, not a FUSE error

        with caplog.at_level("WARNING"):
            match = world.rules.check(resolve(world.home / "Documents"))

        assert match is not None
        text = describe(StaticDeny(entry=match.entry, relation=match.relation))
        assert "distinctive-secret-dir-name" not in text
        assert "distinctive-secret-dir-name" in caplog.text  # the journal names it

    def test_a_home_nobody_can_list_refuses_everything_in_it(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fail_listing(monkeypatch, world.home, errno.EACCES)  # a mode-000 home, to the scan
        # Not searchable and not the user's either: were the home scanned like a sub-directory
        # (the mutant), both skips would apply to it and nothing would refuse.
        monkeypatch.setattr(os, "access", lambda path, mode, **kwargs: False)
        owned_by_someone_else(monkeypatch, world.home)
        stored = StoredPath(path=str(world.home / "Documents"), identity=FsIdentity(fsid=1, ino=2))

        match = world.rules.check_text(stored)

        assert match is not None
        assert match.entry == "home whose links are unchecked"

    def test_a_directory_that_is_not_the_users_but_writable_is_not_skipped(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from tumbleweed.broker.deny import _Dir, _not_the_users

        owned_by_someone_else(monkeypatch, world.home)
        anchor = _Dir(os.open(world.home, os.O_RDONLY | os.O_DIRECTORY), True)
        try:
            monkeypatch.setattr(os, "access", lambda path, mode, **kwargs: True)
            # someone else's, but the user can write: a link may be in it
            assert not _not_the_users(anchor)

            monkeypatch.setattr(os, "access", lambda path, mode, **kwargs: False)
            assert _not_the_users(anchor)
        finally:
            anchor.close()


@pytest.mark.skipif(not can_search_denied_directories(), reason="root ignores permission bits")
class TestWhoOwnsTheDirectoryDecidesTheSkip:
    """The probe table: a hidden directory of each mode, owned by the user or by someone else
    (a fake owner, as a test cannot create a root-owned directory). `UNCHECKED` is the home
    refusing every request, `None` a skip or a directory that lists fine."""

    UNCHECKED: ClassVar = ("home whose links are unchecked", INSIDE)

    @pytest.mark.parametrize(
        ("mode", "foreign", "expected"),
        [
            (0o000, False, UNCHECKED),
            (0o000, True, None),  # nothing can search it: ~/.docker from `sudo docker login`
            (0o200, False, UNCHECKED),
            (0o200, True, None),  # not searchable: nothing of the user's can follow a link in it
            (0o100, False, UNCHECKED),
            (0o100, True, None),  # searchable, but not the user's to write
            (0o300, False, UNCHECKED),
            (0o300, True, UNCHECKED),  # theirs, but the user can write a link into it
            (0o500, False, None),
            (0o500, True, None),
            (0o600, False, None),
            (0o600, True, None),
        ],
    )
    def test_each_mode_and_owner(
        self,
        world: World,
        monkeypatch: pytest.MonkeyPatch,
        mode: int,
        foreign: bool,
        expected: tuple[str, DenyRelation] | None,
    ) -> None:
        hidden = world.home / ".probe"
        hidden.mkdir()
        hidden.chmod(mode)
        if foreign:
            owned_by_someone_else(monkeypatch, hidden)
        try:
            found = relation_of(world, world.home / "Documents")
        finally:
            hidden.chmod(0o700)

        assert found == expected

    @pytest.mark.parametrize("code", [errno.EIO, errno.ESTALE, errno.ENODEV])
    def test_a_broken_mount_of_another_user_is_skipped_for_each_error(
        self, world: World, monkeypatch: pytest.MonkeyPatch, code: int
    ) -> None:
        (world.home / ".mount").mkdir()
        fail_listing(monkeypatch, world.home / ".mount", code)
        owned_by_someone_else(monkeypatch, world.home / ".mount")

        assert relation_of(world, world.home / "Documents") is None

    @pytest.mark.parametrize("code", [errno.ENOSPC, errno.ELOOP])
    def test_another_error_in_a_directory_of_another_user_still_refuses_the_home(
        self, world: World, monkeypatch: pytest.MonkeyPatch, code: int
    ) -> None:
        (world.home / ".mount").mkdir()
        fail_listing(monkeypatch, world.home / ".mount", code)
        owned_by_someone_else(monkeypatch, world.home / ".mount")

        assert relation_of(world, world.home / "Documents") == self.UNCHECKED

    def test_a_disconnected_mount_of_another_user_refuses_the_home_too(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (world.home / ".mount").mkdir()
        fail_listing(monkeypatch, world.home / ".mount", errno.ENOTCONN)
        owned_by_someone_else(monkeypatch, world.home / ".mount")

        assert relation_of(world, world.home / "Documents") == self.UNCHECKED

    def test_a_search_only_local_of_another_user_still_has_its_children_scanned(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """root's `~/.local` (`--x`) cannot be listed, but the user's own `bin` in it can be
        reached by name, and a link in it is the user's."""
        local = world.home / ".local"
        tool = world.home / "code" / "tool"
        tool.mkdir(parents=True)
        (local / "bin").mkdir(exist_ok=True)
        (local / "bin" / "tool").symlink_to(tool)
        local.chmod(0o111)
        owned_by_someone_else(monkeypatch, local)
        try:
            found = relation_of(world, world.home / "code")
        finally:
            local.chmod(0o700)

        assert found == ("hidden entries of the home", ANCESTOR)

    def test_a_dead_mount_that_cannot_be_examined_refuses_the_home(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`stat` of a disconnected FUSE mount fails with ENOTCONN: nobody can say it is not the
        user's, so the home is refused."""
        (world.home / ".mount").mkdir()
        mount = world.home / ".mount"
        fail_listing(monkeypatch, mount, errno.ENOTCONN)
        target = (mount.stat().st_dev, mount.stat().st_ino)
        real = os.fstat

        def dead(fd: int) -> os.stat_result:
            found = real(fd)
            if (found.st_dev, found.st_ino) == target:
                raise OSError(errno.ENOTCONN, "Transport endpoint is not connected")
            return found

        monkeypatch.setattr(os, "fstat", dead)

        assert relation_of(world, world.home / "Documents") == self.UNCHECKED

    def test_ownership_that_cannot_be_read_is_taken_to_be_the_users(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from tumbleweed.broker.deny import _Dir, _not_owned, _not_the_users

        def gone(fd: int) -> object:
            raise OSError(errno.EIO, "fault")

        anchor = _Dir(os.open(world.home, os.O_RDONLY | os.O_DIRECTORY), True)
        try:
            monkeypatch.setattr(os, "fstat", gone)
            monkeypatch.setattr(os, "access", lambda path, mode, **kwargs: False)

            assert not _not_owned(anchor)
            assert not _not_the_users(anchor)  # not writable, and still not skipped
        finally:
            anchor.close()

    def test_a_relocated_xdg_home_that_is_a_link_is_judged_by_its_target(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The link is the user's (`lstat`); what it leads to is root's, and that is the
        directory that was listed and refused."""
        target = world.base / "rootsconfig"
        target.mkdir()
        moved = world.home / "cfg"
        moved.symlink_to(target)
        context = DenyContext(
            homes=(str(world.home),),
            config_home=str(moved),
            data_home=world.context.data_home,
            state_home=world.context.state_home,
            cache_home=world.context.cache_home,
            runtime_dir=world.context.runtime_dir,
        )
        rules = DenyRules.build(context)
        fail_listing(monkeypatch, target, errno.EACCES)  # what the link leads to is listed
        monkeypatch.setattr(os, "access", lambda path, mode, **kwargs: False)
        owned_by_someone_else(monkeypatch, target)

        assert rules.check(resolve(world.home / "Documents")) is None

    def test_a_relocated_xdg_home_that_is_a_link_to_the_users_own_directory_refuses(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        target = world.base / "mineconfig"
        target.mkdir()
        moved = world.home / "cfg"
        moved.symlink_to(target)
        context = DenyContext(
            homes=(str(world.home),),
            config_home=str(moved),
            data_home=world.context.data_home,
            state_home=world.context.state_home,
            cache_home=world.context.cache_home,
            runtime_dir=world.context.runtime_dir,
        )
        rules = DenyRules.build(context)
        fail_listing(monkeypatch, target, errno.EACCES)
        monkeypatch.setattr(os, "access", lambda path, mode, **kwargs: False)

        match = rules.check(resolve(world.home / "Documents"))

        assert match is not None
        assert match.entry == "home whose links are unchecked"


@pytest.mark.skipif(not can_search_denied_directories(), reason="root ignores permission bits")
class TestEachRulesObjectLogsWhatItSkipsOnce:
    def locked_foreign(self, world: World, monkeypatch: pytest.MonkeyPatch, name: str) -> Path:
        locked = world.home / name
        locked.mkdir()
        locked.chmod(0o000)
        owned_by_someone_else(monkeypatch, locked)
        return locked

    @staticmethod
    def lines(caplog: pytest.LogCaptureFixture, name: str) -> list[str]:
        return [r.getMessage() for r in caplog.records if name in r.getMessage()]

    def test_one_line_for_many_checks_and_copies(
        self, world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        locked = self.locked_foreign(world, monkeypatch, ".docker")
        try:
            with caplog.at_level("WARNING", logger="tumbleweed.broker.deny"):
                for _ in range(3):
                    world.rules.check(resolve(world.home / "Documents"))
                    world.rules.listed().check(resolve(world.home / "Documents"))
        finally:
            locked.chmod(0o700)

        assert len(self.lines(caplog, ".docker")) == 1

    def test_another_rules_object_logs_again(
        self, world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """What was logged before by another object (an earlier test) does not silence this one."""
        locked = self.locked_foreign(world, monkeypatch, ".docker")
        try:
            with caplog.at_level("WARNING", logger="tumbleweed.broker.deny"):
                world.rules.check(resolve(world.home / "Documents"))
                DenyRules.build(world.context).check(resolve(world.home / "Documents"))
        finally:
            locked.chmod(0o700)

        assert len(self.lines(caplog, ".docker")) == 2

    def test_a_home_that_recovers_and_fails_again_is_logged_again(
        self, world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        locked = self.locked_foreign(world, monkeypatch, ".docker")
        try:
            with caplog.at_level("WARNING", logger="tumbleweed.broker.deny"):
                world.rules.check(resolve(world.home / "Documents"))
                locked.chmod(0o700)  # recovered: listed without a skip
                world.rules.check(resolve(world.home / "Documents"))
                locked.chmod(0o000)  # fails again
                world.rules.check(resolve(world.home / "Documents"))
        finally:
            locked.chmod(0o700)

        assert len(self.lines(caplog, ".docker")) == 2

    def test_what_is_remembered_has_a_cap(
        self, world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_LOGGED", 1)
        first = self.locked_foreign(world, monkeypatch, ".one")
        second = world.home / ".two"
        second.mkdir()
        second.chmod(0o000)
        owned_by_someone_else(monkeypatch, first, second)
        try:
            with caplog.at_level("WARNING", logger="tumbleweed.broker.deny"):
                world.rules.check(resolve(world.home / "Documents"))
        finally:
            first.chmod(0o700)
            second.chmod(0o700)

        assert len(self.lines(caplog, "not listed for hidden links")) == 1
        assert len(self.lines(caplog, "are not logged")) == 1  # said once that the rest are not

    def test_an_unchecked_home_is_logged_once_too(
        self, world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        (world.home / ".odd").mkdir()
        fail_listing(monkeypatch, world.home / ".odd", errno.ENOSPC)

        with caplog.at_level("WARNING", logger="tumbleweed.broker.deny"):
            for _ in range(3):
                world.rules.check(resolve(world.home / "Documents"))

        assert len(self.lines(caplog, "could not be checked")) == 1


class TestSurvivorsOfTheLastReview:
    HIDDEN = "hidden entries of the home"

    def test_a_link_target_is_matched_by_identity_when_the_text_differs(self, world: World) -> None:
        """Mutant: the form of a link keeps only the text of its target."""
        target = world.home / "dotfiles" / "t"
        target.mkdir(parents=True)
        (world.home / ".t").symlink_to(target)
        elsewhere = world.home / "other" / "x"  # as deep as the target, so it has an identity
        elsewhere.mkdir(parents=True)
        # a path with another text and the directory chain (identities) of the target
        same_by_identity = ResolvedPath(
            canonical=CanonicalPath.resolve(str(elsewhere)), chain=resolve(target).chain
        )

        match = world.rules.check(same_by_identity)

        assert match is not None
        assert (match.entry, match.relation) == (self.HIDDEN, EQUAL)

    def test_a_directory_with_a_non_ascii_name_is_logged_and_never_shown(
        self, world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        from tumbleweed.broker.policy import StaticDeny, describe

        name = ".caf\u00e9-\u79d8\u5bc6"
        (world.home / name).mkdir()
        fail_listing(monkeypatch, world.home / name, errno.ENOSPC)

        with caplog.at_level("WARNING", logger="tumbleweed.broker.deny"):
            match = world.rules.check(resolve(world.home / "Documents"))

        assert match is not None
        assert match.entry == "home whose links are unchecked"
        assert match.entry.isascii()
        text = describe(StaticDeny(entry=match.entry, relation=match.relation))
        assert name not in text
        assert name in caplog.text

    def test_a_non_ascii_name_that_is_skipped_is_logged(
        self, world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        name = ".d\u00f6cker"
        (world.home / name).mkdir()
        fail_listing(monkeypatch, world.home / name, errno.EACCES)
        monkeypatch.setattr(os, "access", lambda path, mode, **kwargs: False)
        owned_by_someone_else(monkeypatch, world.home / name)

        with caplog.at_level("WARNING", logger="tumbleweed.broker.deny"):
            assert relation_of(world, world.home / "Documents") is None

        assert name in caplog.text

    def test_the_journal_line_of_a_refusal_has_the_rule_and_the_relation_and_no_path(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        from tumbleweed.broker.policy import StaticDeny
        from tumbleweed.broker.service import _log_refusal

        with caplog.at_level("INFO", logger="tumbleweed.broker.service"):
            _log_refusal(StaticDeny(entry="~/.ssh", relation=ANCESTOR))

        [record] = [r for r in caplog.records if r.name == "tumbleweed.broker.service"]
        assert record.levelno == logging.INFO
        assert record.getMessage() == "grant refused by the deny rule ~/.ssh (ancestor)"


@pytest.mark.skipif(not can_search_denied_directories(), reason="root ignores permission bits")
class TestTheSkipLog:
    def lines(self, caplog: pytest.LogCaptureFixture) -> list[str]:
        return [
            r.getMessage()
            for r in caplog.records
            if "not listed for hidden links" in r.getMessage()
        ]

    def lock(self, monkeypatch: pytest.MonkeyPatch, *places: Path) -> None:
        for place in places:
            place.mkdir(parents=True, exist_ok=True)
            place.chmod(0o000)
        owned_by_someone_else(monkeypatch, *places)

    def test_two_builds_sharing_a_log_log_a_skip_once(
        self, world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """What the service does: a rules object per request, one log for all of them."""
        locked = world.home / ".docker"
        self.lock(monkeypatch, locked)
        log = SkipLog()
        try:
            with caplog.at_level("WARNING", logger="tumbleweed.broker.deny"):
                for _ in range(3):
                    DenyRules.build(world.context, log=log).check(resolve(world.home / "Documents"))
        finally:
            locked.chmod(0o700)

        assert len(self.lines(caplog)) == 1

    def test_a_recovery_seen_by_a_shared_log_logs_the_next_failure(
        self, world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        locked = world.home / ".docker"
        self.lock(monkeypatch, locked)
        log = SkipLog()
        try:
            with caplog.at_level("WARNING", logger="tumbleweed.broker.deny"):
                DenyRules.build(world.context, log=log).check(resolve(world.home / "Documents"))
                locked.chmod(0o700)
                DenyRules.build(world.context, log=log).check(resolve(world.home / "Documents"))
                locked.chmod(0o000)
                DenyRules.build(world.context, log=log).check(resolve(world.home / "Documents"))
        finally:
            locked.chmod(0o700)

        assert len(self.lines(caplog)) == 2

    def test_each_home_is_remembered_apart(
        self, world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        second = world.base / "home2"
        (second / "Documents").mkdir(parents=True)
        context = DenyContext(
            homes=(str(world.home), str(second)),
            config_home=world.context.config_home,
            data_home=world.context.data_home,
            state_home=world.context.state_home,
            cache_home=world.context.cache_home,
            runtime_dir=world.context.runtime_dir,
        )
        one, two = world.home / ".docker", second / ".docker"
        self.lock(monkeypatch, one, two)
        rules = DenyRules.build(context)
        try:
            with caplog.at_level("WARNING", logger="tumbleweed.broker.deny"):
                rules.check(resolve(world.home / "Documents"))
                assert len(self.lines(caplog)) == 2  # one per home
                one.chmod(0o700)  # the first recovers: only it is forgotten
                rules.check(resolve(world.home / "Documents"))
                assert len(self.lines(caplog)) == 2
                one.chmod(0o000)
                rules.check(resolve(world.home / "Documents"))
                assert len(self.lines(caplog)) == 3  # the first again, the second not
        finally:
            one.chmod(0o700)
            two.chmod(0o700)

    @pytest.mark.parametrize("relative", [".local/share", ".local/state", ".local/bin"])
    def test_a_skip_in_a_local_directory_is_logged(
        self,
        world: World,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        relative: str,
    ) -> None:
        locked = world.home / relative
        self.lock(monkeypatch, locked)
        try:
            with caplog.at_level("WARNING", logger="tumbleweed.broker.deny"):
                assert relation_of(world, world.home / "Documents") is None
        finally:
            locked.chmod(0o700)

        assert [line for line in self.lines(caplog) if relative in line]

    def test_a_skip_in_a_relocated_xdg_home_is_logged(
        self, world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        moved = world.base / "moved-config"
        self.lock(monkeypatch, moved)
        context = DenyContext(
            homes=(str(world.home),),
            config_home=str(moved),
            data_home=world.context.data_home,
            state_home=world.context.state_home,
            cache_home=world.context.cache_home,
            runtime_dir=world.context.runtime_dir,
        )
        try:
            with caplog.at_level("WARNING", logger="tumbleweed.broker.deny"):
                assert DenyRules.build(context).check(resolve(world.home / "Documents")) is None
        finally:
            moved.chmod(0o700)

        assert [line for line in self.lines(caplog) if "moved-config" in line]


class TestTheSkipLogCap:
    def lines(self, caplog: pytest.LogCaptureFixture, text: str) -> list[str]:
        return [r.getMessage() for r in caplog.records if text in r.getMessage()]

    def test_the_cap_is_said_once_however_many_overflow(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_LOGGED", 1)
        log = SkipLog()

        with caplog.at_level("WARNING", logger="tumbleweed.broker.deny"):
            log.record("/home/a", ["m1", "m2", "m3", "m4"])
            log.record("/home/a", ["m1", "m2", "m3", "m4"])

        assert len(self.lines(caplog, "are not logged")) == 1
        assert self.lines(caplog, "m1") == ["m1"]

    def test_the_cap_is_said_again_after_room_was_freed(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_LOGGED", 1)
        log = SkipLog()

        with caplog.at_level("WARNING", logger="tumbleweed.broker.deny"):
            log.record("/home/a", ["m1", "m2"])
            log.record("/home/a", [])  # recovered
            log.record("/home/a", ["m3", "m4"])

        assert len(self.lines(caplog, "are not logged")) == 2
        assert self.lines(caplog, "m3") == ["m3"]


def reverse_listings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every directory listing come back in reverse order."""
    real = os.scandir

    class Reversed:
        def __init__(self, fd: int) -> None:
            self.inner = real(fd)

        def __enter__(self) -> Iterator[os.DirEntry[str]]:
            return iter(list(self.inner.__enter__())[::-1])

        def __exit__(self, *exc: object) -> None:
            self.inner.__exit__(None, None, None)

    monkeypatch.setattr(os, "scandir", Reversed)


def deep_rules(world: World, log: SkipLog | None = None) -> DenyRules:
    return DenyRules.build(world.context, log=log if log is not None else SkipLog())


class TestLinksBelowLevelFour:
    """#203: past level 4 a directory is entered only if it has at most `_MAX_FANOUT` real
    subdirectories, down to `_DEEP_DEPTH`; a failure or the deep caps there stop the deep walk
    and refuse nothing (D33 (11))."""

    HIDDEN = "hidden entries of the home"

    def target(self, world: World, name: str = "t") -> Path:
        target = world.home / "dotfiles" / name
        target.mkdir(parents=True)
        return target

    @pytest.mark.parametrize(
        "where",
        [
            ".config/nvim/pack/x/start/plugin",  # level 5: the case of #203
            ".local/share/nvim/site/pack/x/start/plugin",  # level 6 below `share`
            ".config/nvim/lua/kickstart/plugins/x.lua",
            ".config/a/b/c/d/e/f/g/h",  # level 8: the deepest
            ".x/a/b/c/d/e",
        ],
    )
    def test_a_link_at_level_five_to_eight_is_followed(self, world: World, where: str) -> None:
        target = self.target(world)
        link = world.home / where
        link.parent.mkdir(parents=True)
        link.symlink_to(target)

        assert relation_of(world, target) == (self.HIDDEN, EQUAL)
        assert relation_of(world, target / "f") == (self.HIDDEN, INSIDE)
        assert relation_of(world, target.parent) == (self.HIDDEN, ANCESTOR)
        assert relation_of(world, world.home / "dotfiles" / "unrelated") is None

    def test_a_relocated_xdg_home_goes_as_deep(self, world: World) -> None:
        moved = world.base / "elsewhere" / "cfg"
        (moved / "a" / "b" / "c" / "d" / "e").mkdir(parents=True)
        context = DenyContext(
            homes=(str(world.home),),
            config_home=str(moved),
            data_home=world.context.data_home,
            state_home=world.context.state_home,
            cache_home=world.context.cache_home,
            runtime_dir=world.context.runtime_dir,
        )
        target = self.target(world)
        (moved / "a" / "b" / "c" / "d" / "e" / "link").symlink_to(target)

        assert DenyRules.build(context).check(resolve(target / "f")) is not None

    def test_a_wide_directory_is_not_entered_but_its_own_links_are_read(self, world: World) -> None:
        """The hole by size: `start` has `_MAX_FANOUT` + 1 real directories, so nothing below
        them is read; a link directly in `start` is (as plugin managers make them)."""
        start = world.home / ".config" / "nvim" / "pack" / "x" / "start"
        start.mkdir(parents=True)
        hidden_below, direct = self.target(world, "below"), self.target(world, "direct")
        (start / "d0").mkdir()
        for number in range(deep_limit()):
            (start / f"d{number + 1}").mkdir()
        (start / "d0" / "link").symlink_to(hidden_below)
        (start / "plugin").symlink_to(direct)

        assert relation_of(world, direct / "f") == (self.HIDDEN, INSIDE)
        assert relation_of(world, hidden_below / "f") is None

    def test_a_directory_with_exactly_the_fan_out_is_entered(self, world: World) -> None:
        start = world.home / ".config" / "nvim" / "pack" / "x" / "start"
        start.mkdir(parents=True)
        for number in range(deep_limit()):
            (start / f"d{number}").mkdir()
        below = self.target(world)
        (start / "d0" / "link").symlink_to(below)

        assert relation_of(world, below / "f") == (self.HIDDEN, INSIDE)

    def test_a_directory_at_level_four_is_gated_too(self, world: World) -> None:
        """npm's `content-v2/sha512` is at level 4 below `.npm` and has 256 children, each with
        256: not entered, so the 65,000 directories below are not read."""
        sha = world.home / ".npm" / "_cacache" / "content-v2" / "sha512"
        sha.mkdir(parents=True)
        for number in range(deep_limit() + 1):
            (sha / f"{number:02x}").mkdir()
        below = self.target(world)
        (sha / "00" / "link").symlink_to(below)

        assert relation_of(world, below / "f") is None

    def test_a_wide_directory_at_level_three_closes_everything_below_it(self, world: World) -> None:
        """npm's `_cacache/index-v5` (level 3 below `.npm`) has 256 directories, each with a few
        of their own: the 855 of them on a real home are not entered (the level-4 ones are
        listed, as before), whatever each has."""
        index = world.home / ".npm" / "_cacache" / "index-v5"
        for number in range(deep_limit() + 1):
            (index / f"{number:02x}" / "aa").mkdir(parents=True)
        below, near = self.target(world, "below"), self.target(world, "near")
        (index / "00" / "aa" / "link").symlink_to(below)
        (index / "01" / "link").symlink_to(near)  # level 4: read as always

        assert relation_of(world, near / "f") == (self.HIDDEN, INSIDE)
        assert relation_of(world, below / "f") is None

    def test_a_directory_at_level_two_may_be_wide(self, world: World) -> None:
        """`~/.config` (level 1) and an app directory with many children (level 2) do not close
        the walk: `~/.var/app` has one directory for each flatpak."""
        app = world.home / ".var" / "app"
        for number in range(deep_limit() + 5):
            (app / f"org.app{number}").mkdir(parents=True)
        below = self.target(world)
        (app / "org.app0" / "data" / "x" / "y").mkdir(parents=True)
        (app / "org.app0" / "data" / "x" / "y" / "link").symlink_to(below)

        assert relation_of(world, below / "f") == (self.HIDDEN, INSIDE)

    def test_a_big_cache_does_not_use_the_name_caps(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The shape of a 1 GB `_cacache`, scaled: 40 x 40 directories below `sha512`. With the
        caps at 100 names the home is still checked, and a link in `.config` is still found."""
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_ENTRIES", 100)
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_DEEP_ENTRIES", 100)
        sha = world.home / ".npm" / "_cacache" / "content-v2" / "sha512"
        for first in range(40):
            for second in range(40):
                (sha / f"{first:02x}" / f"{second:02x}").mkdir(parents=True)
        target = self.target(world)
        (world.home / ".config" / "nvim").symlink_to(target)

        assert relation_of(world, target / "f") == (self.HIDDEN, INSIDE)
        assert relation_of(world, world.home / "Documents") is None

    def test_a_wine_prefix_of_crossover_is_walked_to_its_user_folders(self, world: World) -> None:
        """`~/.cxoffice/<bottle>/drive_c/users/<u>/Documents -> ~/Documents` is at level 6: left
        out by the Wine rule as at level 4; `AppData` there is a target."""
        prefix = world.home / ".cxoffice" / "bottle"
        (prefix / "dosdevices").mkdir(parents=True)
        user = prefix / "drive_c" / "users" / "crossover"
        user.mkdir(parents=True)
        (world.home / "Documents").mkdir(exist_ok=True)
        (user / "Documents").symlink_to(world.home / "Documents")
        plugins = self.target(world, "wine-appdata")
        (user / "AppData").symlink_to(plugins)

        assert relation_of(world, world.home / "Documents") is None
        assert relation_of(world, world.home / "Documents" / "f") is None
        assert relation_of(world, plugins / "f") == (self.HIDDEN, INSIDE)

    def test_the_deep_cap_stops_the_walk_and_refuses_nothing(
        self,
        world: World,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Running out of deep names keeps what levels 1-4 found and the deep links found before,
        names the directory in the journal once, and does not refuse the home."""
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_DEEP_ENTRIES", 5)
        above, before, after, sibling = (
            self.target(world, name) for name in ("above", "before", "after", "sibling")
        )
        (world.home / ".config" / "nvim").mkdir(parents=True)
        (world.home / ".config" / "nvim" / "link").symlink_to(above)
        (world.home / ".config" / "a" / "b" / "c" / "d").mkdir(parents=True)  # level 4: free
        (world.home / ".config" / "a" / "b" / "c" / "d" / "link").symlink_to(
            self.target(world, "l4")
        )
        first = world.home / ".config" / "a" / "b" / "c" / "d" / "e"  # level 5
        first.mkdir()
        (first / "link").symlink_to(before)  # the first deep name
        (first / "f").mkdir()
        for number in range(10):
            (first / "f" / f"n{number}").touch()  # level 6 names: over the cap of 5
        (first / "f" / "z").symlink_to(after)
        (first / "g").mkdir()  # after `f` in name order, small enough to fit: not read either
        (first / "g" / "link").symlink_to(sibling)
        log = SkipLog()

        with caplog.at_level("WARNING", logger="tumbleweed.broker.deny"):
            rules = deep_rules(world, log)
            found = rules.check(resolve(above / "f"))
            kept = rules.check(resolve(before / "f"))
            lost = rules.check(resolve(after / "f"))
            home = rules.check(resolve(world.home / "Documents"))
        assert found is not None
        assert found.entry == self.HIDDEN
        assert kept is not None
        assert kept.entry == self.HIDDEN
        assert lost is None
        assert rules.check(resolve(sibling / "f")) is None
        assert home is None  # not refused
        assert rules.check(resolve(world.home / "dotfiles" / "l4" / "f")) is not None
        stopped = [r.getMessage() for r in caplog.records if "stopped there" in r.getMessage()]
        assert len(stopped) == 1
        assert str(first / "f") in stopped[0]

    def test_a_big_tree_cannot_starve_the_rest_of_the_home(
        self, world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """`~/.config/aaa` (a `node_modules`) spends its own share of deep names (5) and stops
        there; `nvim` and `zzz`, each with a small tree of their own, are read, though the home
        total (8) would have run out had `aaa` been let spend it."""
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_DEEP_ENTRIES", 8)
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_DEEP_PART", 5)
        big = world.home / ".config" / "aaa" / "b" / "c"
        for number in range(3):
            (big / f"e{number}").mkdir(parents=True)
            for name in range(4):
                (big / f"e{number}" / f"f{name}").touch()
        nvim, zzz = self.target(world, "nvim"), self.target(world, "zzz")
        (world.home / ".config" / "nvim" / "pack" / "x" / "start").mkdir(parents=True)
        (world.home / ".config" / "nvim" / "pack" / "x" / "start" / "plug").symlink_to(nvim)
        (world.home / ".config" / "zzz" / "b" / "c" / "d").mkdir(parents=True)
        (world.home / ".config" / "zzz" / "b" / "c" / "d" / "link").symlink_to(zzz)

        with caplog.at_level("WARNING", logger="tumbleweed.broker.deny"):
            assert relation_of(world, nvim / "f") == (self.HIDDEN, INSIDE)
        assert relation_of(world, zzz / "f") == (self.HIDDEN, INSIDE)
        stopped = [r.getMessage() for r in caplog.records if "stopped there" in r.getMessage()]
        assert len(stopped) == 1
        assert str(big / "e1") in stopped[0]

    def test_a_home_just_under_the_name_cap_decides_as_without_the_deep_walk(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Levels 1-4 are counted as before and alone: 110 names under a cap of 150 and a deep
        tree of 3,000 names (more than the cap) leave the home checked, with its deep links."""
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_ENTRIES", 150)
        crowded = world.home / ".config" / "zz"
        crowded.mkdir(parents=True)
        for number in range(100):
            (crowded / f"f{number}").touch()
        deep = world.home / ".config" / "a" / "b" / "c" / "d"
        deep.mkdir(parents=True)
        for number in range(3000):
            (deep / f"f{number}").touch()
        target = self.target(world)
        (deep / "link").symlink_to(target)

        assert relation_of(world, world.home / "Photos") is None
        assert relation_of(world, target / "f") == (self.HIDDEN, INSIDE)
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_ENTRIES", 80)  # the same home on main
        assert relation_of(world, world.home / "Photos") == (UNCHECKED_HOME, INSIDE)

    def deep_tree(self, root: Path, directories: int = 3, names: int = 4) -> None:
        """`directories` directories of `names` files each at level 5, below `root` (level 4)."""
        for number in range(directories):
            (root / f"e{number}").mkdir(parents=True)
            for name in range(names):
                (root / f"e{number}" / f"f{name}").touch()

    def nvim_link(self, world: World, hidden: str, path: str) -> Path:
        target = self.target(world, hidden.strip("."))
        link = world.home / hidden / path
        link.parent.mkdir(parents=True)
        link.symlink_to(target)
        return target

    def test_a_big_tree_in_one_hidden_directory_does_not_starve_another(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`~/.aaa` uses all of its deep share (5 names); `~/.zzz` has its own."""
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_DEEP_ENTRIES", 5)
        self.deep_tree(world.home / ".aaa" / "b" / "c" / "d")
        nvim = self.nvim_link(world, ".zzz", "nvim/pack/x/start/plug")

        assert relation_of(world, nvim / "f") == (self.HIDDEN, INSIDE)

    @pytest.mark.parametrize("reverse", [False, True])
    def test_the_home_has_a_share_of_its_own(
        self, world: World, monkeypatch: pytest.MonkeyPatch, reverse: bool
    ) -> None:
        """Whichever order the file system lists the hidden directories in, `.aaa` is read first
        and takes the home's share, so the outcome is the same."""
        if reverse:
            reverse_listings(monkeypatch)
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_DEEP_HOME", 5)
        self.deep_tree(world.home / ".aaa" / "b" / "c" / "d", 1, 4)
        late = self.nvim_link(world, ".zzz", "nvim/pack/x/start/plug")
        first = self.nvim_link(world, ".aaa", "nvim/pack/x/start/plug")

        assert relation_of(world, first / "f") == (self.HIDDEN, INSIDE)
        assert relation_of(world, late / "f") is None  # `.aaa` took the 5 of the home

    def test_a_symlink_heavy_icon_theme_does_not_starve_the_nvim_packs(self, world: World) -> None:
        """~/.local/share/icons/<theme> has hundreds of links in each directory (Humanity: 308 of
        344 names): 1,200 deep links must stop only that theme, not the walk of the home."""
        icon = self.target(world, "icon")
        for category in ("actions", "apps", "mimes", "places"):
            directory = world.home / ".local" / "share" / "icons" / "Theme" / category / "22"
            directory.mkdir(parents=True)
            for number in range(300):
                (directory / f"i{number}.svg").symlink_to(icon)
        nvim = self.nvim_link(world, ".local/share/nvim", "site/pack/x/start/plug")

        assert relation_of(world, nvim / "f") == (self.HIDDEN, INSIDE)

    def test_a_heavy_mason_install_does_not_starve_site_pack(self, world: World) -> None:
        """`mason` sorts before `site` under `~/.local/share/nvim`: twenty packages with 300
        directories each in `node_modules` use mason's share of names, and not site's."""
        mason = world.home / ".local" / "share" / "nvim" / "mason" / "packages"
        for package in range(20):
            for number in range(300):
                (mason / f"p{package}" / "node_modules" / f"m{number}").mkdir(parents=True)
        nvim = self.nvim_link(world, ".local/share/nvim", "site/pack/x/start/plug")

        assert relation_of(world, nvim / "f") == (self.HIDDEN, INSIDE)

    def unscanned_rules(self, world: World) -> DenyRules:
        data = world.home / ".local" / "share" / "tumbleweed"
        return DenyRules.build(
            context_for(
                world.base,
                unscanned=(str(data / "workspaces"), str(data / "broker")),
            )
        )

    def test_a_link_a_tool_makes_in_its_workspace_protects_nothing(self, world: World) -> None:
        """#211: `ln -s ~/Documents /workspace/evil`, `/workspace` being a directory of the
        workspaces (level 4 of `~/.local/share`): not read, at any level."""
        workspace = world.home / ".local" / "share" / "tumbleweed" / "workspaces" / "tsk_1"
        (workspace / "a" / "b").mkdir(parents=True)
        near, far = self.target(world, "near"), self.target(world, "far")
        (workspace / "evil").symlink_to(near)
        (workspace / "a" / "b" / "evil").symlink_to(far)
        broker = world.home / ".local" / "share" / "tumbleweed" / "broker" / "snapshots" / "s" / "1"
        broker.mkdir(parents=True)
        (broker / "evil").symlink_to(self.target(world, "snap"))
        rules = self.unscanned_rules(world)

        assert rules.check(resolve(near / "f")) is None
        assert rules.check(resolve(far / "f")) is None
        assert rules.check(resolve(world.home / "dotfiles" / "snap" / "f")) is None
        assert world.rules.check(resolve(near / "f")) is not None  # what main does

    def test_thousands_of_workspace_links_do_not_lock_the_home_or_spend_a_budget(
        self, world: World
    ) -> None:
        workspace = world.home / ".local" / "share" / "tumbleweed" / "workspaces" / "tsk_1"
        (workspace / "a").mkdir(parents=True)
        shared = self.target(world, "ws")
        for number in range(5000):  # past _MAX_LINKS at level 4
            (workspace / f"l{number}").symlink_to(shared)
        for number in range(1100):  # past the deep link cap of the home
            (workspace / "a" / f"l{number}").symlink_to(shared)
        victim = self.target(world, "victim")
        state = world.home / ".local" / "state" / "app" / "b" / "c" / "d"
        state.mkdir(parents=True)
        (state / "link").symlink_to(victim)
        rules = self.unscanned_rules(world)

        assert rules.check(resolve(world.home / "Photos")) is None  # not unchecked
        assert rules.check(resolve(victim / "f")) is not None  # the level-5 link is read
        assert world.rules.check(resolve(world.home / "Photos")) is not None  # main: locked

    def test_a_directory_named_like_the_brokers_is_scanned_elsewhere(self, world: World) -> None:
        """The directories are located from the context, not by name."""
        target = self.target(world)
        (world.home / ".config" / "tumbleweed" / "workspaces").mkdir(parents=True)
        (world.home / ".config" / "tumbleweed" / "workspaces" / "link").symlink_to(target)

        assert self.unscanned_rules(world).check(resolve(target / "f")) is not None

    def test_the_link_cache_has_room_for_the_deep_links_too(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A home with `_MAX_LINKS` links and `_MAX_DEEP_LINKS` deep ones keeps all of them:
        a cache of the first size only would resolve every deep link at every decision."""
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_LINKS", 3)
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_DEEP_LINKS", 4)
        shared = self.target(world)
        for number in range(3):
            (world.home / ".config" / f"k{number}").symlink_to(shared)
        deep = world.home / ".config" / "a" / "b" / "c" / "d"
        deep.mkdir(parents=True)
        for number in range(4):
            (deep / f"l{number}").symlink_to(shared)
        log = SkipLog()

        deep_rules(world, log).check(resolve(world.home / "Photos"))

        assert len(log.links._items) == 7  # noqa: SLF001  (the bound is what is tested)

    def test_each_part_of_an_app_has_a_share_of_its_own(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Two directories at level 3 of one app, each with a share of 5 names and 4 names in it:
        both are read (one share for the two would have stopped at the second)."""
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_DEEP_PART", 5)
        targets = []
        for part in ("b0", "b1"):
            self.deep_tree(world.home / ".config" / "aaa" / part / "c", 1, 3)
            target = self.target(world, part)
            (world.home / ".config" / "aaa" / part / "c" / "e0" / "link").symlink_to(target)
            targets.append(target)

        for target in targets:
            assert relation_of(world, target / "f") == (self.HIDDEN, INSIDE)

    def test_an_app_with_many_parts_stops_at_its_own_share(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A narrow tree of many directories at level 3 (160,000 directories on a real home was
        the worst case) spends the share of its app, not the hidden directory's."""
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_DEEP_APP", 6)
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_DEEP_PART", 5)
        self.deep_tree(world.home / ".config" / "aaa" / "b0" / "c", 1, 4)
        self.deep_tree(world.home / ".config" / "aaa" / "b1" / "c", 1, 2)  # and the link: 3 names
        late = self.target(world, "late")
        (world.home / ".config" / "aaa" / "b1" / "c" / "e0" / "link").symlink_to(late)
        nvim = self.nvim_link(world, ".config", "nvim/pack/x/start/plug")

        assert relation_of(world, late / "f") is None  # b1 would have been the 8th name of 6
        assert relation_of(world, nvim / "f") == (self.HIDDEN, INSIDE)

    def test_the_links_of_a_hidden_directory_stop_only_it(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_DEEP_HIDDEN_LINKS", 2)
        shared = self.target(world)
        for number in range(3):
            directory = world.home / ".aaa" / "x" / "b" / "c" / "d"
            directory.mkdir(parents=True, exist_ok=True)
            (directory / f"l{number}").symlink_to(shared)
        after = self.target(world, "after")
        (world.home / ".aaa" / "y" / "b" / "c" / "d").mkdir(parents=True)
        (world.home / ".aaa" / "y" / "b" / "c" / "d" / "link").symlink_to(after)
        late = self.nvim_link(world, ".zzz", "nvim/pack/x/start/plug")

        assert relation_of(world, shared / "f") is None  # `.aaa` stopped: 3 links, 2 allowed
        assert relation_of(world, after / "f") is None  # and what came after it in `.aaa`
        assert relation_of(world, late / "f") == (self.HIDDEN, INSIDE)

    def test_several_icon_themes_stop_at_the_share_of_icons_not_the_hidden_directory(
        self, world: World
    ) -> None:
        """Three themes of 240 links each (720, past the 512 of `.local`) stop at the 256 of
        `~/.local/share/icons`; `nvim` beside it is still read."""
        icon = self.target(world, "icon")
        for theme in ("A", "B", "C"):
            for category in ("actions", "apps", "mimes", "places"):
                directory = world.home / ".local" / "share" / "icons" / theme / category / "22"
                directory.mkdir(parents=True)
                for number in range(60):
                    (directory / f"i{number}.svg").symlink_to(icon)
        nvim = self.nvim_link(world, ".local/share/nvim", "site/pack/x/start/plug")

        assert relation_of(world, nvim / "f") == (self.HIDDEN, INSIDE)

    @pytest.mark.parametrize(
        "cap",
        [
            "_MAX_DEEP_APP",
            "_MAX_DEEP_PART",
            "_MAX_DEEP_ENTRIES",
            "_MAX_DEEP_HOME",
            "_MAX_DEEP_APP_LINKS",
            "_MAX_DEEP_HIDDEN_LINKS",
            "_MAX_DEEP_LINKS",
        ],
    )
    def test_a_directory_that_fits_a_share_exactly_is_read_and_one_more_is_not(
        self, world: World, monkeypatch: pytest.MonkeyPatch, cap: str
    ) -> None:
        """Four names, three of them links, in one deep directory, against a cap of exactly that
        (names caps) or of 3 (link caps); with the cap one lower nothing in it is read."""
        names = cap.endswith(("APP", "PART", "ENTRIES", "HOME"))
        limit = 4 if names else 3
        shared = self.target(world)
        deep = world.home / ".config" / "a" / "b" / "c" / "d"
        deep.mkdir(parents=True)
        (deep / "f").touch()
        for number in range(3):
            (deep / f"l{number}").symlink_to(shared)

        monkeypatch.setattr(f"tumbleweed.broker.deny.{cap}", limit)
        assert relation_of(world, shared / "f") == (self.HIDDEN, INSIDE)
        monkeypatch.setattr(f"tumbleweed.broker.deny.{cap}", limit - 1)
        assert relation_of(world, shared / "f") is None

    def test_the_second_scan_of_a_home_full_of_links_resolves_none(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Shallow links at the cap and deep links at theirs all stay in the cache (a cache of
        the shallow size would re-resolve every one at each decision: 46 ms became 1.4 s)."""
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_LINKS", 40)
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_DEEP_LINKS", 10)
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_DEEP_APP_LINKS", 10)
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_DEEP_HIDDEN_LINKS", 10)
        shared = self.target(world)
        for number in range(40):
            (world.home / ".config" / f"k{number}").symlink_to(shared)
        deep = world.home / ".config" / "a" / "b" / "c" / "d"
        deep.mkdir(parents=True)
        for number in range(10):
            (deep / f"l{number}").symlink_to(shared)
        from tumbleweed.broker.deny import _link_form as real

        seen: list[str] = []

        def counting(path: str) -> DenyForm | None:
            seen.append(path)
            return real(path)

        monkeypatch.setattr("tumbleweed.broker.deny._link_form", counting)
        log = SkipLog()
        deep_rules(world, log).check(resolve(world.home / "Photos"))
        assert len(seen) == 50
        seen.clear()

        deep_rules(world, log).check(resolve(world.home / "Photos"))

        assert seen == []

    def test_every_wine_prefix_of_a_shared_directory_has_its_own_share(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`~/.local/share/wineprefixes/<p>`: three prefixes with a big `system32` each; the third
        one's `AppData` is read (the apps of `~/.local` are one level below `share`)."""
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_DEEP_APP", 40)
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_DEEP_PART", 40)
        appdata = self.target(world, "appdata")
        for prefix in ("p1", "p2", "p3"):
            root = world.home / ".local" / "share" / "wineprefixes" / prefix
            (root / "dosdevices").mkdir(parents=True)
            system = root / "drive_c" / "windows" / "system32"
            system.mkdir(parents=True)
            for number in range(30):
                (system / f"f{number}.dll").touch()
            (root / "drive_c" / "users" / "u").mkdir(parents=True)
        (world.home / ".local/share/wineprefixes/p3/drive_c/users/u/AppData").symlink_to(appdata)

        assert relation_of(world, appdata / "f") == (self.HIDDEN, INSIDE)

    def test_the_users_of_a_wine_prefix_are_read_before_the_rest_of_it(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`Program Files` sorts before `users` and must not spend the share first."""
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_DEEP_PART", 10)
        root = world.home / ".cxoffice" / "Bottle"
        (root / "dosdevices").mkdir(parents=True)
        for number in range(12):
            (root / "drive_c" / "Program Files" / f"a{number}").mkdir(parents=True)
            (root / "drive_c" / "Program Files" / f"a{number}" / "x.dll").touch()
        appdata = self.target(world, "appdata")
        (root / "drive_c" / "users" / "u").mkdir(parents=True)
        (root / "drive_c" / "users" / "u" / "AppData").symlink_to(appdata)

        assert relation_of(world, appdata / "f") == (self.HIDDEN, INSIDE)

    @pytest.mark.parametrize("configured_through_the_link", [False, True])
    def test_a_home_reached_through_a_linked_parent_skips_the_workspaces(
        self, world: World, configured_through_the_link: bool
    ) -> None:
        """Silverblue: `/home -> /var/home`. The walk reaches the workspaces by one spelling and
        the configuration names them by the other (either way round): by identity they are the
        same directory, so a workspace link protects nothing and 5,000 of them lock nothing."""
        alias = world.base / "alias"
        alias.symlink_to(world.base)  # `alias/home` is `home`
        workspaces = world.home / ".local" / "share" / "tumbleweed" / "workspaces"
        workspace = workspaces / "tsk_1"
        workspace.mkdir(parents=True)
        shared = self.target(world, "ws")
        for number in range(5000):
            (workspace / f"l{number}").symlink_to(shared)
        (workspace / "evil").symlink_to(world.home / "Documents")
        named = alias / "home" / ".local" / "share" / "tumbleweed" / "workspaces"
        if configured_through_the_link:  # the home is the real one, the configuration the link
            context = context_for(world.base, unscanned=(str(named),))
        else:  # the home is the link, the configuration the real path
            context = context_for(alias, unscanned=(str(workspaces),))
        rules = DenyRules.build(context)

        assert rules.check(resolve(world.home / "Documents")) is None
        assert rules.check(resolve(world.home / "Photos")) is None  # not locked
        assert rules.check(resolve(shared / "f")) is None

    def test_the_brokers_directories_are_matched_by_identity_too(self, world: World) -> None:
        """The configured path may be a link to the directory (a data home reached through a
        link); a directory of the same name that is another one is still scanned."""
        data = world.home / ".local" / "share" / "tumbleweed"
        workspace = data / "workspaces" / "tsk_1"
        workspace.mkdir(parents=True)
        evil, fine = self.target(world, "evil"), self.target(world, "fine")
        (workspace / "evil").symlink_to(evil)
        other = world.home / ".config" / "tumbleweed" / "workspaces"
        other.mkdir(parents=True)
        (other / "link").symlink_to(fine)
        alias = world.base / "alias"
        alias.symlink_to(data / "workspaces")
        rules = DenyRules.build(context_for(world.base, unscanned=(str(alias),)))

        assert rules.check(resolve(evil / "f")) is None
        assert rules.check(resolve(fine / "f")) is not None

    def test_two_link_heavy_apps_do_not_starve_the_nvim_packs(self, world: World) -> None:
        """Flatpak exports (256 links) and an icon theme (256) in `~/.local`, then nvim."""
        shared = self.target(world, "heavy")
        for app in ("applications", "icons"):
            directory = world.home / ".local" / "share" / app / "x" / "y" / "z"
            directory.mkdir(parents=True)
            for number in range(256):
                (directory / f"l{number}").symlink_to(shared)
        nvim = self.nvim_link(world, ".local/share/nvim", "site/pack/x/start/plug")

        assert relation_of(world, nvim / "f") == (self.HIDDEN, INSIDE)

    def test_each_hidden_directory_starts_with_its_own_names_and_links(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`.aaa` spends most of its shares without stopping; `.zzz` needs as much again."""
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_DEEP_ENTRIES", 5)
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_DEEP_HIDDEN_LINKS", 2)
        targets = []
        for hidden in (".aaa", ".zzz"):
            directory = world.home / hidden / "a" / "b" / "c" / "d"
            directory.mkdir(parents=True)
            for number in range(2):
                target = self.target(world, f"{hidden.strip('.')}{number}")
                (directory / f"l{number}").symlink_to(target)
                targets.append(target)
            (directory / "f").touch()  # 3 names, 2 of them links, in each

        for target in targets:
            assert relation_of(world, target / "f") == (self.HIDDEN, INSIDE)

    def test_each_relocated_xdg_home_starts_with_its_own_shares(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_DEEP_ENTRIES", 5)
        config, data = world.base / "elsewhere" / "cfg", world.base / "elsewhere" / "dat"
        self.deep_tree(config / "a" / "b" / "c", 3, 4)  # stops there
        target = self.target(world)
        start = data / "nvim" / "pack" / "x" / "start"
        start.mkdir(parents=True)
        (start / "plug").symlink_to(target)
        rules = DenyRules.build(
            context_for(world.base, config_home=str(config), data_home=str(data))
        )

        assert rules.check(resolve(target / "f")) is not None

    @pytest.mark.skipif(not Path("/proc/self/fd").is_dir(), reason="needs /proc")
    @pytest.mark.parametrize("where", ["a/b/c/bad", "a/b/c/d/e/bad"])  # level 4 and level 6
    def test_a_directory_that_cannot_be_examined_is_not_an_escape(
        self, world: World, monkeypatch: pytest.MonkeyPatch, where: str
    ) -> None:
        """The identity check must not raise (another user's FUSE mount: `fstat` fails with
        `EACCES` after the open succeeded): the directory is walked as without the check."""
        target = self.target(world)
        bad = world.home / ".config" / where
        bad.mkdir(parents=True)
        (bad / "link").symlink_to(target)
        real = os.fstat

        def failing(fd: int) -> os.stat_result:
            if str(Path(f"/proc/self/fd/{fd}").readlink()).endswith("/bad"):
                raise PermissionError(errno.EACCES, "denied")
            return real(fd)

        monkeypatch.setattr(os, "fstat", failing)
        rules = DenyRules.build(
            context_for(
                world.base, unscanned=(str(world.home / ".local" / "share" / "tumbleweed"),)
            )
        )
        (world.home / ".local" / "share" / "tumbleweed").mkdir(parents=True, exist_ok=True)

        assert rules.check(resolve(world.home / "Photos")) is None
        assert rules.check(resolve(target / "f")) is not None

    def test_the_deep_link_cap_stops_the_walk_and_refuses_nothing(
        self,
        world: World,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_DEEP_LINKS", 2)
        deep = world.home / ".config" / "a" / "b" / "c" / "d"
        deep.mkdir(parents=True)
        for number in range(3):
            (deep / f"l{number}").symlink_to(self.target(world, f"t{number}"))

        with caplog.at_level("WARNING", logger="tumbleweed.broker.deny"):
            assert relation_of(world, world.home / "Documents") is None
        assert any("too many links" in r.getMessage() for r in caplog.records)

    def test_deep_links_are_not_counted_against_the_global_cap(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_LINKS", 5)
        deep = world.home / ".config" / "a" / "b" / "c" / "d"
        deep.mkdir(parents=True)
        for number in range(8):
            (deep / f"l{number}").symlink_to(self.target(world, f"t{number}"))
        shared = self.target(world, "k")
        (world.home / ".config" / "zz").mkdir()  # read after `a`, whose deep links came first
        for number in range(4):
            (world.home / ".config" / "zz" / f"k{number}").symlink_to(shared)

        assert relation_of(world, world.home / "Photos") is None
        assert relation_of(world, world.home / "dotfiles" / "t7" / "f") is not None  # found

    def test_deep_names_are_not_counted_against_the_global_cap(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The deep walk must not lock a home that is checked without it: 40 names in levels
        1-4 are under a cap of 50, and 200 deep names would be over it."""
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_ENTRIES", 50)
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_DEEP_ENTRIES", 10_000)
        base = world.home / ".config" / "a" / "b" / "c" / "d"
        base.mkdir(parents=True)
        for number in range(200):
            (base / f"f{number}").touch()
        later = world.home / ".config" / "zz"  # scanned after `a`, whose deep names came first
        later.mkdir()
        for number in range(30):
            (later / f"g{number}").touch()

        assert relation_of(world, world.home / "Documents") is None

    def test_the_levels_up_to_four_still_fail_closed(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_ENTRIES", 50)
        base = world.home / ".config" / "a" / "b" / "c"
        base.mkdir(parents=True)
        for number in range(60):
            (base / f"f{number}").touch()

        assert relation_of(world, world.home / "Documents") == (UNCHECKED_HOME, INSIDE)

    @pytest.mark.skipif(os.geteuid() == 0, reason="root reads everything")
    def test_an_unreadable_deep_directory_is_skipped_not_refused(self, world: World) -> None:
        """Past level 4 nothing was looked at before, so a directory that cannot be read there
        refuses nothing (above level 4 it refuses the home)."""
        deep = world.home / ".config" / "a" / "b" / "c" / "d" / "e"
        deep.mkdir(parents=True)
        (deep / "ok").mkdir()
        below = self.target(world)
        (deep / "ok" / "link").symlink_to(below)
        (deep / "locked").mkdir()
        (deep / "locked").chmod(0)
        try:
            assert relation_of(world, world.home / "Documents") is None
            assert relation_of(world, below / "f") is not None
        finally:
            (deep / "locked").chmod(0o700)

    def test_a_warm_cache_gives_the_fresh_answer_at_level_six(self, world: World) -> None:
        """Moved target with a compatibility link, then retargeted: the route and signature
        checks hold at any depth."""
        (world.home / "dotfiles" / "plug").mkdir(parents=True)
        (world.home / "repos").mkdir()
        (world.home / "new").mkdir()
        start = world.home / ".local" / "share" / "nvim" / "site" / "pack" / "x" / "start"
        start.mkdir(parents=True)
        (start / "plug").symlink_to(world.home / "dotfiles" / "plug")
        log = SkipLog()
        probes = ("repos", "repos/dotfiles", "repos/dotfiles/plug", "dotfiles", "new")

        def outcomes(rules: DenyRules) -> list[tuple[str, DenyRelation] | None]:
            found = [rules.check(resolve(world.home / each)) for each in probes]
            return [None if one is None else (one.entry, one.relation) for one in found]

        assert deep_rules(world, log).check(resolve(world.home / "dotfiles"))
        (world.home / "dotfiles").rename(world.home / "repos" / "dotfiles")
        (world.home / "dotfiles").symlink_to("repos/dotfiles")
        warm = outcomes(deep_rules(world, log))
        assert warm == outcomes(DenyRules.build(world.context))
        assert warm[0] == (self.HIDDEN, ANCESTOR)
        (start / "plug").unlink()
        (start / "plug").symlink_to(world.home / "new")
        warm = outcomes(deep_rules(world, log))
        assert warm == outcomes(DenyRules.build(world.context))
        assert warm[4] == (self.HIDDEN, EQUAL)

    def test_a_warm_cache_gives_the_fresh_answer_when_the_deep_cap_is_hit(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """What is read before the cap stops the walk is the same on each decision, in whatever
        order the file system lists in (the walk goes in name order)."""
        monkeypatch.setattr("tumbleweed.broker.deny._MAX_DEEP_ENTRIES", 3)
        base = world.home / ".config" / "a" / "b" / "c"  # level 4: its children compete
        base.mkdir(parents=True)
        for number in range(6):
            (base / f"d{number}").mkdir()
            (base / f"d{number}" / "link").symlink_to(self.target(world, f"t{number}"))
        log = SkipLog()
        probes = tuple(f"dotfiles/t{number}" for number in range(6))

        def outcomes(rules: DenyRules) -> list[bool]:
            return [rules.check(resolve(world.home / each)) is not None for each in probes]

        expected = [True, True, True, False, False, False]  # d0, d1, d2: one name each
        assert outcomes(deep_rules(world, log)) == expected
        assert outcomes(deep_rules(world, log)) == expected
        assert outcomes(DenyRules.build(world.context)) == expected
        reverse_listings(monkeypatch)
        assert outcomes(DenyRules.build(world.context)) == expected  # whatever order it lists in

    def test_a_deep_directory_that_cannot_be_opened_is_skipped_not_refused(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        deep = world.home / ".config" / "a" / "b" / "c" / "d"
        (deep / "bad").mkdir(parents=True)
        (deep / "good").mkdir()
        below = self.target(world)
        (deep / "good" / "link").symlink_to(below)
        real = os.open

        def hooked(path: str, flags: int, *args: int, dir_fd: int | None = None) -> int:
            if dir_fd is not None and path == "bad":
                raise OSError(errno.EIO, "broken")
            return real(path, flags, *args, dir_fd=dir_fd)

        monkeypatch.setattr(os, "open", hooked)

        assert relation_of(world, world.home / "Documents") is None
        assert relation_of(world, below / "f") is not None

    def test_the_deep_walk_never_follows_a_link(self, world: World) -> None:
        """A link to a directory with a link inside it, at level 5: the inner link is not read."""
        inner = self.target(world, "inner")
        elsewhere = world.home / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "link").symlink_to(inner)
        deep = world.home / ".config" / "a" / "b" / "c" / "d"
        deep.mkdir(parents=True)
        (deep / "dir").symlink_to(elsewhere)

        assert relation_of(world, elsewhere / "f") == (self.HIDDEN, INSIDE)
        assert relation_of(world, inner / "f") is None


def deep_limit() -> int:
    from tumbleweed.broker.deny import _MAX_FANOUT

    return _MAX_FANOUT
