"""The static deny rules: places no grant may ever reach, whatever any grant or the user says.

ARCHITECTURE section 7: credential and key directories, keyrings, browser profiles,
Tumbleweed's own directories and sockets, `$XDG_RUNTIME_DIR` and the system's secrets are
refused. A path is refused when it **equals, is inside, or is an ancestor of** any entry
(`DenyRelation`), so `~` is never grantable: it is an ancestor of `~/.ssh`. The lists are
`HOME_DENY` (relative to the user's home), `SYSTEM_DENY` (absolute) and what `deny_entries`
derives from a `DenyContext` (every `HOME_DENY` entry under `.config`, `.local/share`,
`.local/state` or `.cache` again where the XDG variables put them, the runtime directory, the
tmux socket directory of this uid and `$TMUX_TMPDIR`, and extra entries such as the broker's
socket directory, which the daemon knows and this module does not). The sockets under `/tmp`
are entries because a read-only bind of a directory still lets a sandbox `connect()` to them,
and that makes `/tmp` itself ungrantable; a directory that is world-writable and sticky is
refused as a target whatever its name (`SHARED_DIRECTORY`).

Matching never trusts a name alone (the S01 review, #16). `DenyRules.build` resolves every entry
once and keeps, besides the folded text, the identity of each directory on the way to it
(`paths.ResolvedPath`), so a path that reaches a protected directory through a bind mount, or
by another spelling on a case-insensitive volume (macOS), is the same object and is refused. Text
is compared too, through `paths.fold_name` (case, Unicode normalisation), because an entry
that does not exist yet has no identity to compare, and because a rule that is checked only
by identity is only as good as the moment it was built. So a rule set is rebuilt when a decision
needs a fresh answer, and it is cheap enough for that (some hundred path walks).

An entry is held in two forms: the literal path built for the user (`~/.aws`) and its canonical
form if the two differ (`~/.aws` is a symlink to `/data/aws`): a grant on `/data/aws` is refused,
and so is one on `~/.aws` after the symlink is replaced by a directory. On macOS each is also
held under `/System/Volumes/Data`, where the data volume is mounted and from where `/Users` and
`/private` are the same directories (firmlinks, which are not symlinks).

Cost. `check` and `check_text` are not pure: each reads the names in the directories of every
home that can hold a link out of the hidden namespace (`DenyRules._link_forms`, D33 (11)): the
home, and each real hidden directory (not `~/.cache`; of `~/.local` only `share`, `state` and
`bin`) down to `_MAX_DEPTH` (4) levels, and to `_DEEP_DEPTH` (8) below those through narrow
directories only (`~/.config/nvim/pack/x/start/plugin`; `_walk`). Names only (`os.scandir` of a
directory opened once, no `stat` per entry): a decision, rules built and checked, costs 29 ms
on a developer home (5,000 names, 3,000 of them below level 4; 25 ms before #203) and 59 ms on a
fake heavy one (16,000 names: 200 apps in `~/.config`, Steam, a cargo registry), and the caps are
100,000 names and 4096 links per home and check (and shares of their own below level 4: they stop
that walk and refuse nothing).
A home that cannot be read, or is over a cap of levels 1 to 4, refuses every request inside
it. A link deeper than that is not followed. The name cap counts every name read, regular files at
the deepest level too: it bounds the `readdir` work, and the deepest level is where most names are.

Limits.

- A stored grant has no identities to compare, only text (`DenyRules.check_text`), so the
  decision-time `check` on a `ResolvedPath` is the authoritative one.
- Identity is that of the objects the entries name. A hard link to a protected *file entry*
  (`~/.netrc`) is that file; a hard link to a file inside a protected directory is not
  recognised, since only the directory is an entry (a sandbox cannot make one: it sees none of
  these directories).
- Folding is Unicode caseless matching, not the file system's own idea of equal names. Where a
  file system equates names that fold apart (some compatibility characters, Turkish dotless i),
  an entry that does not exist when the rules are built and appears later is matched only by
  exact fold.
"""

import contextlib
import errno
import itertools
import logging
import os
import platform
import posixpath
import pwd
import stat
import threading
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Final, Literal, NamedTuple, Self, final

from pydantic import Field

from tumbleweed.broker.errors import BrokerError, PathError
from tumbleweed.broker.identity import FsIdentity
from tumbleweed.broker.model import PolicyModel
from tumbleweed.broker.paths import (
    AbsoluteText,
    ResolvedPath,
    StoredPath,
    components_of,
    fold_name,
)
from tumbleweed.core.errors import InvalidValueError

_LOG = logging.getLogger(__name__)

# Relative to the user's home. Credentials and keys, cloud and container tooling, package
# registries, keyrings and password managers, browsers and mail, and shell histories (which hold
# pasted secrets). A directory that does not exist is no problem: it is matched by text.
HOME_DENY: Final = (
    # keys and general credentials
    ".ssh",
    ".gnupg",
    ".pki",
    ".password-store",
    ".netrc",
    "_netrc",
    ".git-credentials",
    ".authinfo",
    ".authinfo.gpg",
    ".vault-token",
    ".config/git/credentials",
    ".terraformrc",
    ".huggingface",
    ".cache/huggingface/token",
    ".config/hub",
    ".config/msmtp",
    ".msmtprc",
    # assistants' and VMs' state: credentials, history and sockets
    ".claude",
    ".codex",
    ".lima",
    ".colima",
    # cloud and infrastructure
    ".aws",
    ".azure",
    ".kube",
    ".oci",
    ".terraform.d",
    ".pulumi",
    ".cloudflared",
    ".fly",
    ".s3cfg",
    ".boto",
    ".databrickscfg",
    ".config/gcloud",
    ".config/doctl",
    ".config/hcloud",
    ".config/helm",
    ".config/gh",
    ".config/glab-cli",
    ".config/op",
    ".config/rclone",
    ".config/sops",
    ".config/pulumi",
    ".config/flyctl",
    ".config/heroku",
    # containers
    ".docker",
    ".config/containers",
    # package managers and registries
    ".npmrc",
    ".yarnrc",
    ".yarnrc.yml",
    ".pypirc",
    ".pip",
    ".config/pip",
    ".cargo/credentials",
    ".cargo/credentials.toml",
    ".gem/credentials",
    ".m2/settings.xml",
    ".m2/settings-security.xml",
    ".gradle/gradle.properties",
    ".composer/auth.json",
    ".config/composer/auth.json",
    ".nuget/NuGet",
    ".config/NuGet",
    # keyrings and password managers
    ".local/share/keyrings",
    ".local/share/gnome-keyring",
    ".gnome2/keyrings",
    ".local/share/kwalletd",
    ".kde/share/apps/kwallet",
    ".kde4/share/apps/kwallet",
    ".config/kwalletrc",
    ".config/1Password",
    ".config/Bitwarden",
    ".config/keepassxc",
    "Library/Keychains",
    # browsers and mail
    ".mozilla",
    ".librewolf",
    ".waterfox",
    ".thunderbird",
    ".config/google-chrome",
    ".config/chromium",
    ".config/BraveSoftware",
    ".config/microsoft-edge",
    ".config/vivaldi",
    ".config/opera",
    ".cache/mozilla",
    ".cache/google-chrome",
    ".cache/chromium",
    ".var/app",
    "snap/firefox",
    "snap/chromium",
    "Library/Application Support/Firefox",
    "Library/Application Support/Google/Chrome",
    "Library/Application Support/Chromium",
    "Library/Application Support/BraveSoftware",
    "Library/Application Support/Microsoft Edge",
    "Library/Safari",
    "Library/Cookies",
    "Library/Mail",
    "Library/Messages",
    # shell and tool histories
    ".bash_history",
    ".zsh_history",
    ".local/share/fish/fish_history",
    ".zhistory",
    ".python_history",
    ".psql_history",
    ".mysql_history",
    ".sqlite_history",
    ".node_repl_history",
    # what the user's session, manager, session bus, terminal, compositor or `PATH` runs at the
    # next login or activation: a write there escapes the sandbox later (S27, D33 (11)). These
    # are the entries the XDG variables can move; every hidden entry of a home is refused as a
    # class besides (`HIDDEN_HOME_ENTRIES`)
    ".profile",
    ".bash_profile",
    ".bash_login",
    ".bashrc",
    ".zprofile",
    ".zshrc",
    ".zshenv",
    ".config/systemd",
    ".config/environment.d",
    ".config/autostart",
    ".bash_logout",
    ".config/foot",
    ".config/sway",
    ".config/i3",
    ".config/pipewire",
    ".config/wireplumber",
    ".config/mimeapps.list",
    ".sway",
    ".i3",
    "bin",  # Debian's ~/.profile puts ~/bin on PATH when it exists: not hidden, so named
    ".local/bin",  # on PATH; the class and the link scan cover it, this one resolves through links
    ".nix-profile",
    ".local/state/nix",
    ".local/share/systemd",
    ".local/share/dbus-1",
    ".local/share/applications",
    # Tumbleweed's own directories at their default places (the XDG variables may differ
    # between processes, so the defaults are listed as well as what the environment says)
    ".config/tumbleweed",
    ".local/share/tumbleweed",
    ".local/state/tumbleweed",
    ".cache/tumbleweed",
)

SYSTEM_DENY: Final = (
    "/proc",
    "/sys",
    "/dev",
    "/run/user",  # every user's $XDG_RUNTIME_DIR: sockets, keyring and bus
    # Sockets of the user's desktop and shell live under /tmp, and a read-only bind of a directory
    # still lets a sandbox connect() to them (tmux runs commands as the user, X11 takes
    # keystrokes). Protecting them makes /tmp itself ungrantable (the ancestor rule).
    "/tmp/.X11-unix",  # noqa: S108  (a deny list names /tmp, it does not use it)
    "/tmp/.ICE-unix",  # noqa: S108  (a deny list names /tmp, it does not use it)
    "/tmp/.XIM-unix",  # noqa: S108  (a deny list names /tmp, it does not use it)
    "/tmp/.font-unix",  # noqa: S108  (a deny list names /tmp, it does not use it)
    "/var/tmp",  # noqa: S108  (a deny list names /tmp, it does not use it)
    "/run/dbus",
    "/run/docker.sock",
    "/var/run/docker.sock",
    "/run/containerd",
    "/run/podman",
    "/run/secrets",
    "/etc/shadow",
    "/etc/shadow-",
    "/etc/gshadow",
    "/etc/gshadow-",
    "/etc/sudoers",
    "/etc/sudoers.d",
    "/etc/ssh",
    "/etc/ssl/private",
    "/etc/security",
    "/etc/krb5.keytab",
    "/etc/master.passwd",
    "/root",
    "/private/etc/master.passwd",
    "/private/var/db",
    "/Library/Keychains",
    "/System/Library/Keychains",
)

SHARED_DIRECTORY: Final = "world-writable sticky directory"  # the label of that refusal
HIDDEN_HOME_ENTRIES: Final = "hidden entries of the home"
"""The label of the class refusal: no grant may be, or be inside, `~/.<anything>`. Every login-,
session-, bus-, terminal-, compositor- and `PATH`-configuration a user has lives there, and a
list of names cannot keep up with it (S27, D33 (11)); `~` itself is refused as an ancestor."""
UNCHECKED_HOME: Final = "home whose links are unchecked"
"""The label of the refusal of every request inside a home that could not be checked for hidden
links (it could not be listed, or has more names or links than `_MAX_ENTRIES`/`_MAX_LINKS`):
fail closed."""
_XDG: Final = (
    ("XDG_CONFIG_HOME", ".config"),
    ("XDG_DATA_HOME", ".local/share"),
    ("XDG_STATE_HOME", ".local/state"),
    ("XDG_CACHE_HOME", ".cache"),
)
_DATA_VOLUME: Final = ("system", "volumes", "data")  # folded, as the forms hold them
_MAX_HOMES: Final = 4
_MAX_ENTRIES: Final = 100_000  # names read per home and check, over every directory scanned
_MAX_LINKS: Final = 4096  # links resolved per home and check; past either cap the home is unchecked
_MAX_EXTRA: Final = 64
_LABEL_PATTERN: Final = r"[ -~]{1,64}"  # printable ASCII: a label goes into logs and prompts

Label = Annotated[str, Field(pattern=f"^{_LABEL_PATTERN}$", strict=True)]


class DenyRelation(StrEnum):
    """How a path relates to a deny entry."""

    EQUAL = "equal"
    INSIDE = "inside"  # the path is below the entry
    ANCESTOR = "ancestor"  # the entry is below the path


@final
class DenyMatch(PolicyModel):
    """A deny entry that a path equals, is inside or is an ancestor of. `entry` is the entry's
    label, text of the rule list and not of the path that was refused."""

    entry: Label
    relation: DenyRelation


@final
class ExtraDeny(PolicyModel):
    """An entry the daemon adds to the lists: the broker and shell socket directories, the btrfs
    snapshot subvolume, anything else only it knows the path of."""

    label: Label
    path: AbsoluteText


@final
class DenyContext(PolicyModel):
    """What the deny list is computed from: where this user's home and XDG directories are."""

    homes: Annotated[tuple[AbsoluteText, ...], Field(min_length=1, max_length=_MAX_HOMES)]
    config_home: AbsoluteText
    data_home: AbsoluteText
    state_home: AbsoluteText
    cache_home: AbsoluteText
    runtime_dir: AbsoluteText | None = None
    tmux_tmpdir: AbsoluteText | None = None
    uid: Annotated[int, Field(ge=0, le=2**32 - 1)] = Field(default_factory=os.getuid)
    extra: Annotated[tuple[ExtraDeny, ...], Field(max_length=_MAX_EXTRA)] = ()
    # Directories the scan for hidden links never enters: what a sandboxed tool writes in
    # (the broker's workspaces) and the broker's own data. A link there is not the user's (#211).
    unscanned: Annotated[tuple[AbsoluteText, ...], Field(max_length=_MAX_EXTRA)] = ()

    @classmethod
    def for_current_user(
        cls, environ: Mapping[str, str] | None = None, *, extra: Sequence[ExtraDeny] = ()
    ) -> Self:
        """The context of the user this process runs as.

        The home directory is the passwd entry's, and `$HOME` as well if it names another one;
        both are protected. The XDG directories are the environment's if set to an absolute path
        (a relative one is ignored, as the XDG specification says) and the usual places under the
        passwd home otherwise; `$XDG_RUNTIME_DIR` only if set. `BrokerError` if no home can be
        found or a variable holds an absolute path that is not usable.
        """
        env = os.environ if environ is None else environ
        homes: list[str] = []
        try:
            candidates = [pwd.getpwuid(os.getuid()).pw_dir, env.get("HOME", "")]
        except KeyError:  # a uid with no passwd entry, as in some containers
            candidates = [env.get("HOME", "")]
        for candidate in candidates:
            home = _absolute_or_none(candidate, "the home directory")
            if home is not None and home not in homes:
                homes.append(home)
        if not homes:
            raise BrokerError("cannot determine the user's home directory")
        xdg = {
            name: _absolute_or_none(env.get(name, ""), name) or posixpath.join(homes[0], default)
            for name, default in _XDG
        }
        return cls(
            homes=tuple(homes),
            config_home=xdg["XDG_CONFIG_HOME"],
            data_home=xdg["XDG_DATA_HOME"],
            state_home=xdg["XDG_STATE_HOME"],
            cache_home=xdg["XDG_CACHE_HOME"],
            runtime_dir=_absolute_or_none(env.get("XDG_RUNTIME_DIR", ""), "XDG_RUNTIME_DIR"),
            tmux_tmpdir=_absolute_or_none(env.get("TMUX_TMPDIR", ""), "TMUX_TMPDIR"),
            uid=os.getuid(),
            extra=tuple(extra),
        )


def _absolute_or_none(value: str, what: str) -> str | None:
    """`value` normalised if it is an absolute path, None if empty or relative; `BrokerError`
    if it is absolute and still not a usable path."""
    if not value.startswith("/"):
        return None
    normal = "/" + posixpath.normpath(value).lstrip("/")
    try:
        components_of(normal)
    except InvalidValueError:
        raise BrokerError(f"{what} is not a usable absolute path") from None
    return normal


@final
@dataclass(frozen=True, slots=True)
class DenyDefinition:
    """One entry before it is resolved: its label and the literal path built for this user."""

    label: str
    path: str


def _under(root: str, relative: str) -> str:
    return posixpath.join(root, relative)


def _under_hidden(home: str, path: str) -> bool:
    """Whether `path` is a hidden entry of `home`, or inside one (the class covers it)."""
    relative = posixpath.relpath(path, home)
    return not relative.startswith("..") and relative.startswith(".")


def deny_entries(context: DenyContext) -> Iterator[DenyDefinition]:
    """Every entry of the deny list for `context`, in the order they are checked.

    Pure: nothing is looked up. An entry may appear more than once (the XDG data directory is
    usually `~/.local/share`); `DenyRules.build` keeps the first.
    """
    for home in context.homes:
        for relative in HOME_DENY:
            yield DenyDefinition(f"~/{relative}", _under(home, relative))
    # The XDG variables may move these places away from their defaults: every entry that lives
    # under one of them is protected at its new place as well as at the default one above.
    for variable, root, prefix in (
        ("XDG_CONFIG_HOME", context.config_home, ".config/"),
        ("XDG_DATA_HOME", context.data_home, ".local/share/"),
        ("XDG_STATE_HOME", context.state_home, ".local/state/"),
        ("XDG_CACHE_HOME", context.cache_home, ".cache/"),
    ):
        for relative in HOME_DENY:
            if relative.startswith(prefix):
                rest = relative.removeprefix(prefix)
                yield DenyDefinition(f"${variable}/{rest}", _under(root, rest))
    # A relocated config, data or state home outside the hidden entries of a home is not reached
    # by the class (`HIDDEN_HOME_ENTRIES`): it is an entry itself (D33 (11)).
    for variable, root in (
        ("XDG_CONFIG_HOME", context.config_home),
        ("XDG_DATA_HOME", context.data_home),
        ("XDG_STATE_HOME", context.state_home),
    ):
        if not any(_under_hidden(home, root) for home in context.homes):
            yield DenyDefinition(f"${variable}", root)
    if context.runtime_dir is not None:
        yield DenyDefinition("$XDG_RUNTIME_DIR", context.runtime_dir)
    for path in SYSTEM_DENY:
        yield DenyDefinition(path, path)
    yield DenyDefinition("/tmp/tmux-<uid>", f"/tmp/tmux-{context.uid}")  # noqa: S108
    if context.tmux_tmpdir is not None:
        yield DenyDefinition("$TMUX_TMPDIR", context.tmux_tmpdir)
    for entry in context.extra:
        yield DenyDefinition(entry.label, entry.path)


@final
@dataclass(frozen=True, slots=True)
class DenyForm:
    """One way an entry can be named: its folded components, and for a form that was resolved
    against the file system the identity of each directory on the way (`chain`) and of the
    entry itself (`target`, None if it does not exist). Empty for a form held by text only."""

    folded: tuple[str, ...]
    chain: frozenset[FsIdentity] = frozenset()
    target: FsIdentity | None = None
    origin: str = field(default="", compare=False)  # the link it came from, for the journal


@final
@dataclass(frozen=True, slots=True)
class DenyEntry:
    """A protected place: its label and every form it can be named by."""

    label: str
    forms: tuple[DenyForm, ...]


def _relation(
    form: DenyForm,
    folded: tuple[str, ...],
    chain: frozenset[FsIdentity],
    identity: FsIdentity | None,
) -> DenyRelation | None:
    """How the path (as folded text, identities along it, identity of the target) relates to one
    form of an entry: by identity first, then by text."""
    if form.target is not None and form.target in chain:
        return DenyRelation.EQUAL if form.target == identity else DenyRelation.INSIDE
    if identity is not None and identity in form.chain:
        return DenyRelation.EQUAL if identity == form.target else DenyRelation.ANCESTOR
    shared = min(len(folded), len(form.folded))
    if folded[:shared] != form.folded[:shared]:
        return None
    if len(folded) == len(form.folded):
        return DenyRelation.EQUAL
    return DenyRelation.INSIDE if len(folded) > len(form.folded) else DenyRelation.ANCESTOR


def _forms_of(label: str, literal: str) -> tuple[DenyForm, ...]:
    """The forms of one entry: its literal path (text), its canonical path (text and
    identities) if it can be resolved, and on macOS the same under the data volume."""
    forms = [DenyForm(tuple(fold_name(name) for name in components_of(literal)))]
    try:
        resolved = ResolvedPath.resolve(literal)
    except PathError as error:
        # An unresolvable entry is still matched by its literal text, which refuses more, not less.
        _LOG.warning("deny entry %s was not resolved (%s); matching it by text", label, error.fault)
    else:
        forms.append(DenyForm(resolved.folded, resolved.chain_set, resolved.identity))
    if platform.system() == "Darwin":
        forms.extend(DenyForm(_DATA_VOLUME + form.folded) for form in list(forms))
    return tuple(dict.fromkeys(forms))


class _Budget:
    """What one check of one home may read: names and links (`_MAX_ENTRIES`, `_MAX_LINKS`), and
    apart from those, for the levels below `_MAX_DEPTH`, shares that stop that walk and refuse
    nothing (D33 (11)). Names: one for each directory at `app_level` (`app_*`: `~/.config/nvim`,
    `~/.local/share/wineprefixes/<prefix>`) and at `part_level` (`part_*`), where `~/.local` is
    one level lower because its apps are, one for each hidden directory of the home (`deep_*`)
    and one for the home (`home_*`). Links: one for each directory at level 2 (`links_*`:
    `~/.local/share/icons`), each hidden directory and the home. `unscanned` are the directories
    never walked, at any level, and `unscanned_ids` the same by identity."""

    __slots__ = (
        "app_entries",
        "app_level",
        "app_stopped",
        "deep_entries",
        "deep_links",
        "entries",
        "home_entries",
        "home_links",
        "home_stopped",
        "links",
        "links_stopped",
        "links_taken",
        "part_entries",
        "part_level",
        "part_stopped",
        "stopped",
        "unscanned",
        "unscanned_ids",
    )

    def __init__(
        self,
        unscanned: frozenset[str] = frozenset(),
        unscanned_ids: frozenset[tuple[int, int]] = frozenset(),
    ) -> None:
        self.entries = 0
        self.links = 0
        self.unscanned = unscanned
        self.unscanned_ids = unscanned_ids
        self.deep_entries = 0
        self.deep_links = 0
        self.stopped = False
        self.app_level = _APP_LEVEL
        self.part_level = _PART_LEVEL
        self.app_entries = 0
        self.app_stopped = False
        self.part_entries = 0
        self.part_stopped = False
        self.links_taken = 0
        self.links_stopped = False
        self.home_entries = 0
        self.home_links = 0
        self.home_stopped = False

    def begin_hidden(self, offset: int = 0) -> None:
        """A new hidden directory of the home: its own shares of the deep walk, whose apps are
        `offset` levels lower (`~/.config/nvim` is at level 2, `~/.local/share/nvim/mason` at 3)."""
        self.deep_entries = self.deep_links = 0
        self.stopped = False
        self.app_level = _APP_LEVEL + offset
        self.part_level = _PART_LEVEL + offset

    def deep_closed(self) -> bool:
        return (
            self.stopped
            or self.app_stopped
            or self.part_stopped
            or self.links_stopped
            or self.home_stopped
        )


def _identities(paths: Iterable[str]) -> frozenset[tuple[int, int]]:
    """(device, inode) of each of `paths` that exists (a link followed: it is the directory the
    path names now that counts)."""
    found: set[tuple[int, int]] = set()
    for path in paths:
        try:
            info = os.stat(path)  # noqa: PTH116  (a name; the result is two numbers)
        except OSError:
            continue
        found.add((info.st_dev, info.st_ino))
    return frozenset(found)


def _link_form(path: str) -> DenyForm | None:
    """The form of what the link at `path` points to. `ResolvedPath.resolve` follows it, also
    when the target does not exist yet (text of the target, no identity: a grant could create
    it later). Only where that refuses (a link loop, too many links, an invalid name) is the
    link read and its target made absolute against the link's directory and normalised, its
    existing prefix resolved; if that fails too there is no form.

    It is resolved by the text of the path, after the listing that saw the link: a link replaced
    in between is looked at as it is now, which only adds or drops its own form (no directory is
    scanned through it), and the next check sees whatever came after."""
    try:
        resolved = ResolvedPath.resolve(path)
    except PathError:
        pass
    else:
        return DenyForm(resolved.folded, resolved.chain_set, resolved.identity)
    try:
        target = posixpath.normpath(
            posixpath.join(posixpath.dirname(path), str(Path(path).readlink()))
        )
        return DenyForm(tuple(fold_name(name) for name in components_of(os.path.realpath(target))))
    except (OSError, InvalidValueError):
        return None


class _Unchecked(Exception):  # noqa: N818  (a condition of a scan, not an error to report)
    """A directory that could not be scanned: where, and why (an `OSError`, or the budget)."""

    def __init__(self, directory: str, cause: OSError) -> None:
        super().__init__(f"{directory!r}: {cause}")
        self.directory = directory
        self.cause = cause


# `ENOTCONN` is not here: a dead mount cannot be `stat`ed, so nobody can show it is not the
# user's and it fails closed whoever mounted it.
_FUSE_ERRORS: Final = frozenset({errno.EIO, errno.ENODEV, errno.ESTALE})
_MAX_LOGGED: Final = 1024  # problems a `SkipLog` remembers having logged, in all its homes


_DIRECTORY: Final = os.O_DIRECTORY | os.O_CLOEXEC
_O_PATH: Final = getattr(os, "O_PATH", None)  # Linux: a descriptor that needs no permission
_MAX_DEPTH: Final = 4  # levels below each hidden directory always read (see _link_forms)
# Below `_MAX_DEPTH`, to `_DEEP_DEPTH` levels, nothing is entered under a directory (from level
# `_GATE_FROM` on) with more than `_MAX_FANOUT` real subdirectories. The names and links read there
# have shares (`_Budget`): of the directory at level 2 and at level 3, of the hidden directory, of
# the home. Past one the deep walk stops there and refuses nothing: D33 (11).
_DEEP_DEPTH: Final = 8
_MAX_FANOUT: Final = 24
_APP_LEVEL: Final = 2  # the level of the directories that have a share of their own
_PART_LEVEL: Final = 3  # the level of the directories that have a deep share of their own
_GATE_FROM: Final = 3  # the first level whose width closes the deep walk below it (`_walk`)
_MAX_DEEP_ENTRIES: Final = 20_000  # names, for each hidden directory of the home
_MAX_DEEP_APP: Final = 8_000  # names, for each directory at level 2
_MAX_DEEP_PART: Final = 4_000  # names, for each directory at level 3
_MAX_DEEP_APP_LINKS: Final = 256  # links, for each directory at level 2
_MAX_DEEP_HOME: Final = 100_000  # names, for the home
_MAX_DEEP_HIDDEN_LINKS: Final = 1024  # links, for each hidden directory of the home
_MAX_DEEP_LINKS: Final = 2048  # links, for the home (what the link cache is made room for)


class _Dir(NamedTuple):
    """A directory opened once: every look at it (listing, owner, access) goes through `fd`.
    `listable` is False where it could be opened only by `O_PATH`, as a directory that cannot
    be read is, which still lets `fstat` and `faccessat` say whose it is. Where there is no
    `O_PATH` (macOS) `fd` is None for such a directory, and it is examined by `lstat` of its
    name in `parent` (the same race as a swap between two scans, #187); `name` is then its path
    if `parent` is None."""

    fd: int | None
    listable: bool
    parent: int | None = None
    name: str = ""

    def uid(self) -> int:
        if self.fd is not None:
            return os.fstat(self.fd).st_uid
        return os.lstat(self.name, dir_fd=self.parent).st_uid

    def access(self, mode: int) -> bool:
        if self.fd is not None:
            return os.access(".", mode, dir_fd=self.fd)
        return os.access(self.name, mode, dir_fd=self.parent)

    def close(self) -> None:
        if self.fd is not None:
            os.close(self.fd)


@final
class LinkCache:
    """Where each link of the homes led, kept across decisions: resolving a link costs about
    0.4 ms (a walk of its target), and a home-manager profile or a cursor theme has hundreds.
    Meant to live as long as the service, like `SkipLog`; used from several threads, hence the
    lock; at most `_MAX_LINKS` + `_MAX_DEEP_LINKS` links per home of the rules are kept (the
    oldest inserted goes first: FIFO, not LRU), which bounds the memory (D33 (11)).

    An entry is served only while the link and what it leads to look as they did: the link's
    device, inode and change time (`lstat`; a change of the modification time changes it too),
    the target's device, inode and change time (`stat`, which follows), and **the route**: where
    the target really is now (`realpath` of the target text: a link in any component of it, the
    last included, moves it; the directory that holds it is resolved once per decision). The
    route is what a directory moved with a compatibility link left behind (`mv ~/dotfiles
    ~/repos/dotfiles; ln -s repos/dotfiles ~/dotfiles`) changes while the link and the target
    keep their inodes and times; the form holds the old chain of directories and would not
    protect `~/repos`. Anything different makes the link resolved again; a dangling link, which
    is cheap to resolve and depends on text, is never cached."""

    __slots__ = ("_items", "_lock")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: dict[str, tuple[tuple[int, ...], str, DenyForm]] = {}

    @staticmethod
    def _signature(link: str) -> tuple[int, ...] | None:
        try:
            # pathlib parses the path again each time, which costs more than the call itself
            own, target = os.lstat(link), os.stat(link)  # noqa: PTH116
        except OSError:
            return None
        return (
            own.st_dev,
            own.st_ino,
            own.st_ctime_ns,
            target.st_dev,
            target.st_ino,
            target.st_ctime_ns,
        )

    @staticmethod
    def _route(link: str, routes: dict[str, str]) -> str | None:
        """Where the target of `link` really is, with every link on the way resolved. The
        directory that holds it is resolved once per decision for all the links in it (`routes`);
        its own name is the one component that may be a link, and then the whole is resolved."""
        try:
            text = os.readlink(link)  # noqa: PTH115  (pathlib parses again: see `_signature`)
        except OSError:
            return None
        joined = posixpath.join(posixpath.dirname(link), text)
        parent, name = posixpath.split(joined)
        if name in ("", ".", ".."):
            return os.path.realpath(joined)
        if parent not in routes:
            routes[parent] = os.path.realpath(parent)
        route = posixpath.join(routes[parent], name)
        return os.path.realpath(route) if posixpath.islink(route) else route

    def form(self, link: str, routes: dict[str, str], limit: int) -> DenyForm | None:
        signature = self._signature(link)
        route = self._route(link, routes) if signature is not None else None
        if route is not None:
            with self._lock:
                hit = self._items.get(link)
            if hit is not None and hit[:2] == (signature, route):
                return hit[2]
        form = _link_form(link)
        if form is not None:
            form = replace(form, origin=link)
        if signature is not None and route is not None and form is not None:
            with self._lock:
                self._items.pop(link, None)
                while len(self._items) >= limit:
                    del self._items[next(iter(self._items))]
                self._items[link] = (signature, route, form)
        return form


# What Wine makes in `drive_c/users/<user>`, as links to the home's own folders (winecfg, shell32;
# the `My ...` names are older prefixes'). Compared folded: they are Windows names.
_WINE_USER_FOLDERS: Final = frozenset(
    fold_name(name)
    for name in (
        "Desktop",
        "Documents",
        "Downloads",
        "Music",
        "Pictures",
        "Videos",
        "Templates",
        "My Documents",
        "My Music",
        "My Pictures",
        "My Videos",
    )
)


def _in_wine_user_folder(link: str) -> bool:
    """`link` is one of the user-folder links of a Wine prefix: named as Wine names them, directly
    in `<prefix>/drive_c/users/<user>`, where `<prefix>` holds `dosdevices` as a real directory.
    They lead to the user's files, not to configuration, and protecting them would refuse every
    grant on those folders. Any other link there (`AppData`, which Windows programs read their
    plugins from and Wine runs `Startup` items of) is a link like any other."""
    directory, name = posixpath.split(link)
    users, user = posixpath.split(directory)
    drive, users_name = posixpath.split(users)
    prefix, drive_name = posixpath.split(drive)
    if not user or users_name != "users" or drive_name != "drive_c" or not prefix:
        return False
    if fold_name(name) not in _WINE_USER_FOLDERS:
        return False
    try:
        return stat.S_ISDIR(os.lstat(posixpath.join(prefix, "dosdevices")).st_mode)
    except OSError:
        return False


@final
class _Forms:
    """The forms of the links found in one home, and the links left out.

    A link whose target is, or contains, the link's own directory, or contains a home of the
    rules (`z: -> /` in a Wine prefix, `~/.x -> ~`), protects nothing meaningful: every path
    would be inside it and every grant refused. It is not recorded; the link is named in
    `ignored`, for the journal."""

    __slots__ = ("_routes", "_scoped", "cache", "homes", "ignored", "items", "limit")

    def __init__(self, homes: Sequence[tuple[str, ...]], cache: LinkCache, limit: int) -> None:
        self.homes = homes
        self.cache = cache
        self.limit = (
            limit  # links the cache may keep: `_MAX_LINKS` and `_MAX_DEEP_LINKS` for each home
        )
        self._scoped: dict[str, tuple[tuple[str, ...], ...]] = {}
        self._routes: dict[str, str] = {}  # the directories of targets, resolved once
        self.items: list[DenyForm] = []
        self.ignored: list[str] = []

    def add_link(self, link: str) -> None:
        """Record where the link at `link` leads (see `LinkCache`)."""
        form = self.cache.form(link, self._routes, self.limit)
        if form is not None:
            self.add(form, link)

    def _scopes(self, directory: str) -> tuple[tuple[str, ...], ...]:
        """The places a link in `directory` may not lead to or above: its own, and the homes."""
        if directory not in self._scoped:
            scopes = list(self.homes)
            with contextlib.suppress(InvalidValueError):  # a name no path may hold: the homes only
                scopes.append(tuple(fold_name(name) for name in components_of(directory)))
            self._scoped[directory] = tuple(scopes)
        return self._scoped[directory]

    def _is_home_folder(self, link: str) -> bool:
        """The link's own target text, one hop (never followed further), is a home or a folder
        directly in one: where Wine's user-folder link is made to lead, whatever that folder is
        itself (`~/Documents -> /data/Documents` on another disk is common). `Desktop ->
        ~/dotfiles/x` does not, and the end of a chain into a hidden folder is refused by the
        hidden class whatever is dropped here (D33 (11)); the test of a hidden name is defence in
        depth for that reason."""
        try:
            text = os.readlink(link)  # noqa: PTH115  (a name; pathlib would parse it again)
            hop = tuple(
                fold_name(name)
                for name in components_of(
                    posixpath.normpath(posixpath.join(posixpath.dirname(link), text))
                )
            )
        except (OSError, InvalidValueError):
            return False
        return any(
            hop == home or (hop[:-1] == home and not hop[-1].startswith(".")) for home in self.homes
        )

    def add(self, form: DenyForm, link: str) -> None:
        if _in_wine_user_folder(link) and self._is_home_folder(link):
            self.ignored.append(
                f"{link!r} is a Wine user-folder link (a shortcut to your own folders): "
                "not treated as a protected target"
            )
            return
        wide = len(form.folded)
        if any(scope[:wide] == form.folded for scope in self._scopes(posixpath.dirname(link))):
            self.ignored.append(
                f"{link!r} leads to a place that contains it or the home: not treated as a "
                "protected target"
            )
            return
        self.items.append(form)


def _foreign_by_name(parent: int | None, target: str) -> bool:
    """`target` (never followed) is a directory of another user, as `lstat` of its name says."""
    try:
        found = os.lstat(target, dir_fd=parent)
    except OSError:
        return False
    return not stat.S_ISLNK(found.st_mode) and found.st_uid != os.getuid()


def _open_anchor(
    parent: int | None,
    name: str,
    path: str,
    *,
    follow: bool,
    forms: _Forms | None,
    skipped: list[str] | None = None,
) -> _Dir | None:
    """Open the directory `name` of `parent` (`name` is the absolute `path` if `parent` is None)
    **once**, without following a link unless `follow` (a home or a relocated XDG home, which may
    be one), so that a directory swapped for a link after it was listed is never scanned through
    (#187). None if it is not there, or is not a directory any more; a link found in its place
    has its form added to `forms` (unless that is None: a link of someone else's is not the
    user's to follow out). A directory that cannot be read is opened by `O_PATH` where the
    system has it (a second open of the same name, taken only after the first failed, and not
    followed either); elsewhere, and for any other failure, `_Unchecked`, except that a broken
    FUSE mount of another user's (`EIO`, `ESTALE`, `ENODEV` at the open, judged by `lstat` of
    its name, never followed) is skipped as `_scan_sub` skips one that fails at the listing,
    and noted in `skipped` (given for the directories below a home, not for the home). A home
    that is not a directory has nothing to check."""
    flags = _DIRECTORY | (0 if follow else os.O_NOFOLLOW)
    target = path if parent is None else name
    try:
        try:
            return _Dir(os.open(target, flags | os.O_RDONLY, dir_fd=parent), True)
        except PermissionError:
            if _O_PATH is not None:
                return _Dir(os.open(target, flags | _O_PATH, dir_fd=parent), False)
            return _Dir(None, False, parent, target)  # no `O_PATH`: examined by name
    except FileNotFoundError:
        return None
    except OSError as error:
        if follow and error.errno == errno.ENOTDIR:
            return None
        if error.errno in _FUSE_ERRORS and skipped is not None and _foreign_by_name(parent, target):
            skipped.append(f"{path!r} is not listed for hidden links ({error}): skipped")
            return None
        if follow or error.errno not in (errno.ELOOP, errno.ENOTDIR):
            raise _Unchecked(path, error) from error
    # A link, or something that is not a directory, where the listing saw a directory.
    try:
        swapped = stat.S_ISLNK(os.lstat(target, dir_fd=parent).st_mode)
    except OSError:
        return None
    if swapped and forms is not None:
        forms.add_link(path)
    return None


class _DeepStop(Exception):  # noqa: N818  (a condition of a scan, not an error to report)
    """The names or links read past `_MAX_DEPTH` reached a cap in `directory`: a share of the
    directory that holds it, of its hidden directory or of the home. Not an `_Unchecked`: it
    refuses nothing, and `_walk` is the only place that catches it."""

    def __init__(
        self, directory: str, what: str, scope: Literal["app", "part", "links", "hidden", "home"]
    ) -> None:
        super().__init__(f"{directory!r}: too many {what} below level {_MAX_DEPTH}")
        self.scope = scope


def _list_directory(
    anchor: _Dir,
    directory: str,
    *,
    hidden_only: bool,
    forms: _Forms,
    budget: _Budget,
    deep: bool = False,
) -> list[str]:
    """Collect the forms of the links directly in the open directory (only the hidden names if
    `hidden_only`); the names of the real directories found are returned. A directory that is
    gone is empty; any other failure, and the budget, raise `_Unchecked`."""
    directories: list[str] = []
    if not anchor.listable or anchor.fd is None:
        raise _Unchecked(directory, PermissionError(errno.EACCES, "cannot be read"))
    try:
        with os.scandir(anchor.fd) as listing:  # `fd` is set when `listable`
            if deep:
                # All or nothing: what a directory below `_MAX_DEPTH` contributes does not depend
                # on the order the file system lists it in (`_descend` goes in name order), so
                # a decision with a warm cache and one with a cold cache see the same.
                found = list(
                    itertools.islice(
                        listing,
                        min(
                            _MAX_DEEP_ENTRIES - budget.deep_entries,
                            _MAX_DEEP_APP - budget.app_entries,
                            _MAX_DEEP_PART - budget.part_entries,
                            _MAX_DEEP_HOME - budget.home_entries,
                        )
                        + 1,
                    )
                )
                links = sum(each.is_symlink() for each in found)
                if budget.app_entries + len(found) > _MAX_DEEP_APP:
                    raise _DeepStop(directory, "names", "app")
                if budget.part_entries + len(found) > _MAX_DEEP_PART:
                    raise _DeepStop(directory, "names", "part")
                if budget.deep_entries + len(found) > _MAX_DEEP_ENTRIES:
                    raise _DeepStop(directory, "names", "hidden")
                if budget.links_taken + links > _MAX_DEEP_APP_LINKS:
                    raise _DeepStop(directory, "links", "links")
                if budget.deep_links + links > _MAX_DEEP_HIDDEN_LINKS:
                    raise _DeepStop(directory, "links", "hidden")
                if budget.home_links + links > _MAX_DEEP_LINKS:
                    raise _DeepStop(directory, "links", "home")
                if budget.home_entries + len(found) > _MAX_DEEP_HOME:
                    raise _DeepStop(directory, "names", "home")
                budget.deep_entries += len(found)
                budget.app_entries += len(found)
                budget.part_entries += len(found)
                budget.links_taken += links
                budget.home_links += links
                budget.home_entries += len(found)
                budget.deep_links += links
                entries: Iterable[os.DirEntry[str]] = found
            else:
                entries = listing
            for entry in entries:
                if not deep:
                    budget.entries += 1
                    if budget.entries > _MAX_ENTRIES:
                        raise _Unchecked(directory, OSError(errno.E2BIG, "too many names"))
                if hidden_only and not entry.name.startswith("."):
                    continue
                if entry.is_symlink():
                    if not deep:
                        budget.links += 1
                        if budget.links > _MAX_LINKS:
                            raise _Unchecked(directory, OSError(errno.E2BIG, "too many links"))
                    link = posixpath.join(directory, entry.name)
                    forms.add_link(link)
                elif entry.is_dir(follow_symlinks=False):
                    directories.append(entry.name)
    except (FileNotFoundError, NotADirectoryError):
        return []
    except OSError as error:
        raise _Unchecked(directory, error) from error
    return directories


def _not_owned(anchor: _Dir) -> bool:
    """The open directory belongs to another user, by the uid `fstat` reports (a FUSE file system
    chooses what it reports: sshfs with `idmap=none` shows the remote uids). What cannot be
    examined (a dead mount, `ENOTCONN`) is taken to be the user's, so that the caller fails
    closed."""
    try:
        return anchor.uid() != os.getuid()
    except OSError:
        return False


def _not_the_users(anchor: _Dir) -> bool:
    """The open directory is neither owned by this user nor writable by them."""
    return _not_owned(anchor) and not anchor.access(os.W_OK)


def _scan_sub(
    anchor: _Dir,
    directory: str,
    *,
    forms: _Forms,
    budget: _Budget,
    skipped: list[str],
    deep: bool = False,
) -> list[str]:
    """List an open real directory below a home, skipping the cases in which there is nothing to
    refuse, and failing closed (`_Unchecked`) in every other. Every skip is of a directory **the
    user does not own**; one they own that cannot be searched or listed (a mode `000`, a FUSE
    mount of their own failing with `EIO`) refuses the home, because they can restore it
    (`chmod`, a remount) and a link inside, not followed while it was skipped, is live again.

    - **Not the user's and not searchable** (`EACCES` and no `x` for this user: a root-owned
      `0700` `~/.docker` from a `sudo docker login`): no process of this user can follow a link
      inside it, and only its owner can change that.
    - **Not the user's and not writable by them** (root's `0750` or `--x` directory, a future
      `~/.snapshots`): no link of the user's can be in it, since making one needs write
      permission, and a link of someone else's is not the user's to follow out.
    - **Not the user's and a broken FUSE mount** (`EIO`, `ESTALE`, `ENODEV`: a mount made by
      another user, e.g. with `allow_other`): only its owner can remount it. A mount of the
      user's own fails closed, and so does `ENOTCONN` whoever mounted it (a dead mount cannot be
      `fstat`ed to show who owns it): `fusermount -u` clears it.

    The owner and the access are those of the directory that was opened (`anchor`), the one
    that was listed. A directory the user owns or can write, with `x` but not `r`, is not skipped
    either: a link inside can be followed by name, and cannot be listed. Each skip is appended to
    `skipped` (the caller logs it, once)."""
    try:
        return _list_directory(
            anchor, directory, hidden_only=False, forms=forms, budget=budget, deep=deep
        )
    except _Unchecked as failure:
        cause = failure.cause
        if isinstance(cause, PermissionError):
            denied = _not_the_users(anchor) or (_not_owned(anchor) and not anchor.access(os.X_OK))
        else:
            denied = cause.errno in _FUSE_ERRORS and _not_owned(anchor)
        if not denied:
            raise
        skipped.append(f"{directory!r} is not listed for hidden links ({cause}): skipped")
        return []


def _walk(
    anchor: _Dir,
    directory: str,
    level: int,
    *,
    forms: _Forms,
    budget: _Budget,
    skipped: list[str],
    skip: frozenset[str] = frozenset(),
    narrow: bool = True,
) -> None:
    """Scan the open directory, which is at `level` (1: the names directly in the hidden
    directory), then each real directory in it. Down to `_MAX_DEPTH` every directory is entered
    and any failure refuses the home. Below that (to `_DEEP_DEPTH`) a directory is entered only
    if no directory above it from level `_GATE_FROM` on has more than `_MAX_FANOUT` real
    subdirectories (`narrow`; the names of a directory are read whatever it has), and a failure
    there, or the deep caps, stops the deep walk and refuses nothing: what is found stays, and so
    does everything above (D33 (11)). The paths in `skip` are not walked."""
    deep = level > _MAX_DEPTH
    if deep:
        try:
            names = _scan_sub(
                anchor, directory, forms=forms, budget=budget, skipped=skipped, deep=True
            )
        except _DeepStop as stop:
            if stop.scope == "app":
                budget.app_stopped = True
            elif stop.scope == "links":
                budget.links_stopped = True
            elif stop.scope == "part":
                budget.part_stopped = True
            elif stop.scope == "hidden":
                budget.stopped = True
            else:
                budget.home_stopped = True
            skipped.append(f"{stop}: the walk below level {_MAX_DEPTH} stopped there")
            return
        except _Unchecked as failure:  # only above could be refused; here it is not looked at
            skipped.append(
                f"{directory!r} is not listed for hidden links ({failure.cause}): skipped"
            )
            return
    else:
        names = _scan_sub(anchor, directory, forms=forms, budget=budget, skipped=skipped)
    if level >= _GATE_FROM and len(names) > _MAX_FANOUT:
        narrow = False
    if level >= _DEEP_DEPTH or (level >= _MAX_DEPTH and not narrow):
        return
    _descend(
        anchor,
        directory,
        names,
        level + 1,
        forms=forms,
        budget=budget,
        skipped=skipped,
        record_swaps=True,
        skip=skip,
        narrow=narrow,
    )


def _descend(
    anchor: _Dir,
    directory: str,
    names: Sequence[str],
    level: int,
    *,
    forms: _Forms,
    budget: _Budget,
    skipped: list[str],
    record_swaps: bool,
    skip: frozenset[str] = frozenset(),
    narrow: bool = True,
) -> None:
    """`_walk` each of `names`, real directories of the open `directory`, opened from its
    descriptor without following a link, in sorted order (what is read before the deep caps stop
    the walk does not depend on the order the file system lists in)."""
    ordered = sorted(names)
    if "users" in ordered and posixpath.basename(directory) == "drive_c":
        # A Wine prefix keeps the user folders, which hold links, in `users`; read it before
        # `Program Files` and `windows` can spend the shares of the prefix. Only an order.
        ordered.remove("users")
        ordered.insert(0, "users")
    for name in ordered:
        if level > _MAX_DEPTH and budget.deep_closed():
            return
        if level == budget.app_level:
            budget.app_entries = 0
            budget.app_stopped = False
        if level == budget.part_level:
            budget.part_entries = 0
            budget.part_stopped = False
        if level == _APP_LEVEL:  # links are shared by the directory at level 2 everywhere
            budget.links_taken = 0
            budget.links_stopped = False
        path = posixpath.join(directory, name)
        if path in skip or path in budget.unscanned:
            continue
        try:
            child = _open_anchor(
                anchor.fd,
                name,
                path,
                follow=False,
                forms=forms if record_swaps else None,
                skipped=skipped,
            )
        except _Unchecked as failure:
            if level <= _MAX_DEPTH:
                raise
            skipped.append(f"{path!r} is not listed for hidden links ({failure.cause}): skipped")
            continue
        if child is None:
            continue
        if budget.unscanned_ids and child.fd is not None:
            # By identity as well as by text: the configured directory may be named through a link
            try:
                found = os.fstat(child.fd)
            except OSError:
                # A directory that cannot even be examined (another user's FUSE mount without
                # `allow_other`) is not one of ours: the walk treats it as it always did
                found = None
            if found is not None and (found.st_dev, found.st_ino) in budget.unscanned_ids:
                child.close()
                continue
        try:
            _walk(
                child,
                path,
                level,
                forms=forms,
                budget=budget,
                skipped=skipped,
                skip=skip,
                narrow=narrow,
            )
        finally:
            child.close()


_LOCAL_CHILDREN: Final = ("share", "state", "bin")
# What the user deleted: the freedesktop trash keeps links nothing follows, and can be big.
# Skipped like `~/.cache`, but only `~/.local/share/Trash` of a home as listed (a relocated data
# home is not told, and a `Trash` anywhere else is walked).
_TRASH: Final = "Trash"


def _scan_hidden(
    top: _Dir, home: str, name: str, forms: _Forms, budget: _Budget, skipped: list[str]
) -> None:
    """One real hidden directory of a home: `_MAX_DEPTH` levels of it, except `~/.local`, where
    only `share`, `state` and `bin` are walked (as deep, counted from each): the rest of it is
    programs and libraries, not configuration."""
    path = posixpath.join(home, name)
    anchor = _open_anchor(top.fd, name, path, follow=False, forms=forms, skipped=skipped)
    if anchor is None:
        return
    budget.begin_hidden(1 if name == ".local" else 0)
    try:
        if name != ".local":
            _walk(anchor, path, 1, forms=forms, budget=budget, skipped=skipped)
            return
        before = len(skipped)
        names = _scan_sub(anchor, path, forms=forms, budget=budget, skipped=skipped)
        listed = len(skipped) == before
        if not listed and anchor.access(os.X_OK):
            # Not listable (root's `--x`), but searchable: the user's own `bin`, `share` and
            # `state` in it are reached by name, and a link in them is theirs. A link in their
            # place is root's, not the user's to follow out.
            names = list(_LOCAL_CHILDREN)
        _descend(
            anchor,
            path,
            [each for each in names if each in _LOCAL_CHILDREN],
            1,
            forms=forms,
            budget=budget,
            skipped=skipped,
            record_swaps=listed,
            skip=frozenset({posixpath.join(path, "share", _TRASH)}),
        )
    finally:
        anchor.close()


def _scan_home(
    home: str,
    xdg_roots: Sequence[str],
    forms: _Forms,
    budget: _Budget,
    skipped: list[str],
) -> None:
    """The scan `DenyRules._link_forms` describes."""
    top = _open_anchor(None, home, home, follow=True, forms=None)
    if top is not None:
        try:
            hidden = _list_directory(top, home, hidden_only=True, forms=forms, budget=budget)
            for name in sorted(hidden):  # a fixed order: the deep shares do not depend on listing
                if name != ".cache":
                    _scan_hidden(top, home, name, forms, budget, skipped)
        finally:
            top.close()
    for root in xdg_roots:
        anchor = _open_anchor(None, root, root, follow=True, forms=None)
        if anchor is None:
            continue
        budget.begin_hidden()
        try:
            _walk(anchor, root, 1, forms=forms, budget=budget, skipped=skipped)
        finally:
            anchor.close()


@final
class SkipLog:
    """What the scans have logged and not yet seen recover, as (home, message): one WARNING per
    problem until its home is clean again. Meant to live as long as the service (a rules object
    is built per request) and used from worker threads and the event loop, hence the lock."""

    __slots__ = ("_capped", "_lock", "_logged", "links")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._logged: set[tuple[str, str]] = set()
        self._capped = False
        self.links = LinkCache()  # the other state of the scans that lives as long as the service

    def record(self, home: str, messages: list[str]) -> None:
        """Log what is new in `messages` for `home`, and forget what no longer happens there, so
        a home that recovers and fails again is logged again. At most `_MAX_LOGGED` are kept;
        past that one line says the rest are not logged, once, until room is free again."""
        current = {(home, message) for message in messages}
        with self._lock:
            self._logged -= {key for key in self._logged if key[0] == home and key not in current}
            if len(self._logged) < _MAX_LOGGED:
                self._capped = False  # room again: the next overflow is announced
            for key in sorted(current - self._logged):
                if len(self._logged) < _MAX_LOGGED:
                    self._logged.add(key)
                    _LOG.warning("%s", key[1])
                elif not self._capped:
                    self._capped = True
                    _LOG.warning(
                        "more than %d problems with homes: the rest are not logged", _MAX_LOGGED
                    )


@final
class DenyRules:
    """The deny list for one user at one moment. Build with `DenyRules.build`; immutable.

    The constructor takes entries as they are (a test of the matching can give it forms with
    identities of its own); `build` is how the real ones are made."""

    __slots__ = (
        "_entries",
        "_home_paths",
        "_homes",
        "_log",
        "_snapshot",
        "_unscanned",
        "_xdg_roots",
    )

    def __init__(
        self,
        entries: Sequence[DenyEntry],
        homes: Sequence[tuple[str, ...]] = (),
        home_paths: Sequence[str] = (),
        xdg_roots: Sequence[str] = (),
        log: SkipLog | None = None,
        unscanned: Iterable[str] = (),
    ) -> None:
        self._entries = tuple(entries)
        # What the broker keeps in the hidden namespace and a sandboxed tool can write in (its
        # workspaces, the broker's data): never walked, at any level (`DenyContext.unscanned`)
        self._unscanned = frozenset(unscanned)
        self._homes = tuple(homes)  # folded components of each home: see `HIDDEN_HOME_ENTRIES`
        self._home_paths = tuple(home_paths)  # the homes as written, to list at check time
        self._xdg_roots = tuple(xdg_roots)  # relocated XDG homes, whose children are listed too
        self._log = log if log is not None else SkipLog()  # shared by the copies `listed()` makes
        self._snapshot: (
            tuple[tuple[DenyForm, ...], tuple[tuple[tuple[str, ...], str], ...]] | None
        ) = None

    def listed(self) -> Self:
        """These rules with the homes listed **now** and kept: for one decision or selection that
        checks many paths (a task holds up to 64 grants, each re-checked), so that each home is
        read once, not once per path. A fresh `listed()` per request still sees a link made after
        the rules were built; this object must not be kept across requests."""
        if self._snapshot is not None:
            return self
        copy = type(self)(
            self._entries,
            self._homes,
            self._home_paths,
            self._xdg_roots,
            self._log,
            self._unscanned,
        )
        copy._snapshot = copy._link_forms()  # noqa: SLF001  (a copy of our own class)
        return copy

    def _link_forms(self) -> tuple[tuple[DenyForm, ...], tuple[tuple[tuple[str, ...], str], ...]]:
        """The forms of the targets of the links that point out of the hidden namespace, and the
        homes that could not be checked (as folded components, written and resolved).

        Looked at **at every check**, not at build time, so that a link made after the broker
        started is caught. The places looked at: the hidden entries of a home that are links
        (`~/.config -> ~/dotfiles/config`), and the **direct children** of each real hidden
        directory (`~/.local/bin -> ~/dotfiles/local/bin`, `~/.config/nvim -> ~/dotfiles/nvim`,
        stow's default layout) and, below them, of each real directory down to `_MAX_DEPTH`
        levels (`~/.config/a/b -> ~/dotfiles/a/b`, as stow makes with a folded package), of
        `~/.local/share`, `~/.local/state` and `~/.local/bin` to the same depth, and of a
        relocated XDG home; `~/.cache` and `~/.local/share/Trash` are skipped, and so is the rest of
        `~/.local`. Below `_MAX_DEPTH` a directory is entered only if no directory above it from
        level `_GATE_FROM` has more than `_MAX_FANOUT` real subdirectories, and the caps there
        (`_MAX_DEEP_APP`, `_MAX_DEEP_PART`, `_MAX_DEEP_ENTRIES`, `_MAX_DEEP_HOME` and the link
        shares) stop that walk and refuse nothing; the broker's own directories
        (`DenyContext.unscanned`) are not walked at all. **Not covered:** a link more than
        `_DEEP_DEPTH` levels below one of those, or below a wide directory past level 4, or where
        the deep walk stopped (D33 (11)).
        Every directory is opened once, without following a link (a directory swapped for a link
        since it was listed is recorded as a link, never scanned through: #187); every name in
        it is read (names only, no `stat` per entry) and only links are resolved, so the cost is
        one `readdir` of each directory: a few milliseconds for a heavy home. A link whose target
        contains the link's directory or a home (Wine's `z: -> /`) is left out (`_Forms`).
        A dangling link names a target that does not exist yet: it is refused by the text of its
        target, which a grant could otherwise create. More than `_MAX_ENTRIES` names or
        `_MAX_LINKS` links in a home, or a directory that cannot be read (anything but "it is not
        there"), makes the home **unchecked: every request inside it is refused**
        (`UNCHECKED_HOME`)."""
        if self._snapshot is not None:
            return self._snapshot
        forms: list[DenyForm] = []
        unchecked: list[tuple[tuple[str, ...], str]] = []
        for home in self._home_paths:
            budget = _Budget(self._unscanned, _identities(self._unscanned))
            messages: list[str] = []
            found = _Forms(
                self._homes,
                self._log.links,
                max(1, len(self._home_paths)) * (_MAX_LINKS + _MAX_DEEP_LINKS),
            )
            try:
                _scan_home(home, self._xdg_roots, found, budget, messages)
            except _Unchecked as failure:
                # The directory is named in the journal only: the entry is fixed text (it reaches
                # the model in the refusal, which names the rule and never a path).
                messages.append(f"home {home!r} could not be checked for hidden links: {failure}")
                for form in _forms_of("home", home):
                    unchecked.append((form.folded, UNCHECKED_HOME))
            forms.extend(found.items)
            messages.extend(found.ignored)
            self._log.record(home, messages)
        return tuple(forms), tuple(unchecked)

    def _linked(
        self,
        folded: tuple[str, ...],
        chain: frozenset[FsIdentity],
        identity: FsIdentity | None,
    ) -> DenyMatch | None:
        """The path is, is inside or **contains** the target of a hidden link of a home, exactly
        as for a named entry (a write grant on `~/dotfiles` reaches `~/.gitconfig ->
        ~/dotfiles/a.txt`: a grant is a tree), or is inside a home whose links could not be
        checked."""
        forms, unchecked = self._link_forms()
        for scope, label in unchecked:
            if folded[: len(scope)] == scope:
                return DenyMatch(entry=label, relation=DenyRelation.INSIDE)
        for form in forms:
            relation = _relation(form, folded, chain, identity)
            if relation is not None:
                # Journal only: which link made the target protected (a refusal names the rule).
                _LOG.info("refused as the target of the hidden link %r", form.origin)
                return DenyMatch(entry=HIDDEN_HOME_ENTRIES, relation=relation)
        return None

    def _hidden(self, folded: tuple[str, ...]) -> DenyMatch | None:
        for home in self._homes:
            if (
                len(folded) > len(home)
                and folded[: len(home)] == home
                and folded[len(home)].startswith(".")
            ):
                relation = (
                    DenyRelation.EQUAL if len(folded) == len(home) + 1 else DenyRelation.INSIDE
                )
                return DenyMatch(entry=HIDDEN_HOME_ENTRIES, relation=relation)
        return None

    @classmethod
    def build(cls, context: DenyContext, log: SkipLog | None = None) -> Self:
        """Resolve every entry of `deny_entries(context)` against the file system now. The
        service passes one `SkipLog` for all its builds, so a skip is logged once, not per
        request; without one the rules have a log of their own."""
        seen: set[str] = set()
        entries: list[DenyEntry] = []
        for definition in deny_entries(context):
            if definition.path in seen:
                continue
            seen.add(definition.path)
            entries.append(
                DenyEntry(definition.label, _forms_of(definition.label, definition.path))
            )
        homes: list[tuple[str, ...]] = []
        for home in context.homes:  # as written, and as the file system resolves it
            for form in _forms_of("home", home):
                if form.folded not in homes:
                    homes.append(form.folded)
        roots = [
            root
            for root in (context.config_home, context.data_home, context.state_home)
            if not any(_under_hidden(home, root) for home in context.homes)
        ]
        return cls(entries, homes, context.homes, roots, log, context.unscanned)

    @property
    def labels(self) -> tuple[str, ...]:
        """The label of every entry, in the order they are checked."""
        return tuple(entry.label for entry in self._entries)

    def check(self, path: ResolvedPath) -> DenyMatch | None:
        """The first entry that `path` equals, is inside or is an ancestor of, or None.

        By identity wherever both sides have one, and by folded text as well, so the path need
        not exist and a different spelling does not escape. A directory that anyone can write to
        and that is sticky (`/tmp`, `/var/tmp`, whatever a host adds) is refused as a target
        whatever its name: what other users and the desktop put there is theirs.
        """
        if path.shared_directory:
            return DenyMatch(entry=SHARED_DIRECTORY, relation=DenyRelation.EQUAL)
        for entry in self._entries:
            for form in entry.forms:
                relation = _relation(form, path.folded, path.chain_set, path.identity)
                if relation is not None:
                    return DenyMatch(entry=entry.label, relation=relation)
        # a named entry is reported by its own label first
        return self._hidden(path.folded) or self._linked(path.folded, path.chain_set, path.identity)

    def check_text(self, path: StoredPath) -> DenyMatch | None:
        """Like `check`, for a stored grant path: by folded text only, because a stored record
        has no identities along it. Used to re-check grants made before the list changed."""
        folded = tuple(fold_name(name) for name in path.components)
        for entry in self._entries:
            for form in entry.forms:
                relation = _relation(form, folded, frozenset(), None)
                if relation is not None:
                    return DenyMatch(entry=entry.label, relation=relation)
        return self._hidden(folded) or self._linked(folded, frozenset(), None)
