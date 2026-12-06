"""What the daemon is configured with, and what the broker adds to the static deny rules (S17).

`BrokerConfig` is a validated frozen dataclass (it is built once, in this process, and never
serialised). Two of its fields are the answers to questions earlier steps left to the daemon:

- `require_landlock` (S15, ARCHITECTURE section 2 "require_landlock"). **True unless the
  operator of a development host says otherwise** (`tumbleweed-broker --no-landlock`, for a
  kernel such as Docker Desktop's that has none). It is a setting of the daemon, never of a
  request: nothing that arrives over IPC can lower it. The start of the daemon is audited with
  the setting, and every run's result says whether Landlock was applied.
- `require_scope_limits` (S14, #74). **True unless the operator says otherwise**
  (`--allow-unenforced-limits`, for hosts with no systemd user manager, which includes the test
  container and CI). Before a run the broker asks the runner how limits are applied here, and
  refuses to start a run on a host that cannot enforce the process (`pids`) and total-memory
  limits, which I3 requires on the target.

`deny_context` is the broker's own addition to `DenyContext`: the places it knows about and the
policy core cannot. Those are the broker's data and workspaces directories wherever they are, the
socket directory, the paths the sandbox builds itself (`/tmp`, `/workspace`, `/inputs`, the
launcher's file) and the runtime's own paths (a grant over them would be refused by the sandbox
policy; refusing it here, at decision time, is the answer to #79's `/tmp` mismatch), and the
directory of `$SSH_AUTH_SOCK` when the environment has one (#71: a read-only bind of a directory
still lets a sandbox `connect()` to a socket in it). The daemon's own environment is what it
sees: a systemd user service does not have `TMUX_TMPDIR` or `SSH_AUTH_SOCK` from the user's login
shell, so the defaults (`/tmp/tmux-<uid>`, anything under `/tmp`, `$XDG_RUNTIME_DIR`) are what
protects there, and they are all refused.
"""

import posixpath
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from enum import StrEnum
from pathlib import Path
from typing import Final, final

from tumbleweed.broker.deny import DenyContext, ExtraDeny
from tumbleweed.broker.paths import components_of
from tumbleweed.core.errors import InvalidValueError
from tumbleweed.sandbox.policy import (
    HELPER_TARGET,
    INPUTS_TARGET,
    TMPFS_TARGET,
    WORKSPACE_TARGET,
    RuntimeSpec,
    SandboxLimits,
)

DEFAULT_RETENTION: Final = timedelta(days=7)
MAX_PROMPT_TIMEOUT: Final = timedelta(seconds=120)
"""The longest a prompt may wait."""
PROMPT_MARGIN: Final = timedelta(seconds=30)
PROMPT_QUEUE_WAIT: Final = timedelta(seconds=125)
"""The most a prompt may wait to be shown, behind other prompts (#145). A little more than
`MAX_PROMPT_TIMEOUT`, so a prompt queued behind one that ran its full time is not denied the
instant it comes up. It then has its own full time, so a prompt's wait from the send is at most
`prompt_timeout` plus this: the absolute cap."""
PROMPT_WAIT: Final = MAX_PROMPT_TIMEOUT + PROMPT_QUEUE_WAIT + PROMPT_MARGIN
"""How long a caller of `request_grant` waits (`client`), and the most one request may spend: the
prompt's wait (its time in the queue and its own time once shown) and the file system calls around
it (`FS_CALLS_PER_PROMPT`, each bounded by `fs_timeout`). `BrokerConfig` refuses settings whose sum
is longer, and the daemon's handlers get at least that: otherwise a transport timeout would reach
the caller while the broker still asks, and an Allow after it would make a grant the caller never
hears about (#60)."""
PROMPT_SLACK: Final = timedelta(seconds=5)
"""What must be left of `PROMPT_WAIT` after the prompt and the file system calls."""
FS_CALLS_PER_PROMPT: Final = 3
"""A grant request resolves the path and builds the deny rules before the prompt and builds the
rules again after it (a picker resolves after it and builds rules once more)."""
_MAX_EXTRA: Final = 64
GIB: Final = 1024**3
MAX_SNAPSHOT_TIMEOUT: Final = timedelta(minutes=5)
"""The longest taking or restoring a snapshot may be allowed."""
SNAPSHOT_SLACK: Final = timedelta(seconds=5)
"""What the file system worker's deadline allows beyond the snapshot's own (the tree walks check
their own deadline, so the thread ends by itself)."""
MAX_WRITE_RUN_WAIT: Final = timedelta(seconds=60)
"""The longest a write run may wait for another that writes the same places (D28, J7)."""
RUN_SETUP_WAIT: Final = (
    MAX_WRITE_RUN_WAIT  # another run on the same places
    + timedelta(seconds=20)  # opening the grants and measuring the workspace
    + timedelta(seconds=60)  # making room: deleting the oldest snapshots
    + MAX_SNAPSHOT_TIMEOUT
    + SNAPSHOT_SLACK  # the snapshot of what the run may write
    + MAX_PROMPT_TIMEOUT  # and, if it cannot be taken, the user's answer to "no undo?"
    + PROMPT_QUEUE_WAIT  # after waiting to be shown (#145)
)
"""What a caller of `run_in_sandbox` waits for the broker's setup, on top of the run's wall time
and the launcher's own allowance (S21, D28 H13). The agent and the client derive their deadlines
from it, so that they cannot give up while the broker still asks."""
UNDO_WAIT: Final = (
    timedelta(minutes=3)  # waiting for another undo, and stopping the runs in the way
    + 3 * (MAX_SNAPSHOT_TIMEOUT + SNAPSHOT_SLACK)  # the safety snapshot, the restore, a rollback
    + MAX_PROMPT_TIMEOUT  # "undo without being able to undo this undo?"
    + PROMPT_QUEUE_WAIT  # after waiting to be shown (#145)
)
"""What a caller of an undo waits."""


class SnapshotMode(StrEnum):
    """Which snapshot backends a broker may use (S21, D28)."""

    AUTO = "auto"  # btrfs where the target is on the configured btrfs file system, else copy
    COPY = "copy"  # always copy (or reflink)
    NOOP = "noop"  # none: every write run needs the user's "no undo"


@final
@dataclass(frozen=True, slots=True, kw_only=True)
class SnapshotSettings:
    """What the snapshots may take and keep (D28).

    - `max_bytes`, `max_files`: what one run's copy snapshot may hold (1 GiB, 100,000 files); a
      tree over either is refused before the run (the user may accept "no undo" instead).
    - `store_max_bytes`: all the copies together; over it the oldest are deleted (audited).
    - `retention`, `max_snapshots`: a snapshot is kept 7 days or until 100 newer ones exist.
    - `task_snapshots`, `task_bytes`: one task's share of the store (D28, J1, K2): by default a
      quarter of `max_snapshots` (at least 10) and of `store_max_bytes` (at least three times
      `max_bytes`). A task at
      its share makes room from its own snapshots or is refused alone; it cannot fill the store
      for the others. The count cap is soft by up to `max_concurrent_runs`: runs that are in the
      same step together each see the room the others are about to take.
    - `timeout`: how long taking or restoring one may take.
    - `btrfs_directory`: the dedicated btrfs subvolume snapshots are made in, if the host has
      one; it is on the deny list. Only a target on the same file system uses the btrfs backend.
    - `btrfs_program`: the `btrfs` tool's path (an argv entry, never run through a shell).
    """

    mode: SnapshotMode = SnapshotMode.AUTO
    max_bytes: int = GIB
    max_files: int = 100_000
    store_max_bytes: int = 8 * GIB
    retention: timedelta = timedelta(days=7)
    max_snapshots: int = 100
    task_snapshots: int | None = None
    task_bytes: int | None = None
    timeout: timedelta = timedelta(seconds=60)
    btrfs_directory: Path | None = None
    btrfs_program: str = "btrfs"

    @property
    def task_share_snapshots(self) -> int:
        """A task's share of the snapshot count: a quarter of the cap, never less than 10 (a task
        keeps up to three anchors and one snapshot being made, D28 K2), never more than the cap."""
        return min(self.max_snapshots, self.task_snapshots or max(10, self.max_snapshots // 4))

    @property
    def task_share_bytes(self) -> int:
        """A task's share of the store's bytes: a quarter of the store, but at least three
        snapshots' worth, so that one task on one place of any size up to `max_bytes` can keep its
        oldest run, its newest safety copy and the run it is making (D28 K2); never more than the
        store. An explicit `task_bytes` is clamped up to one snapshot (below it nothing fits)."""
        if self.task_bytes is not None:
            return min(self.store_max_bytes, max(self.task_bytes, self.max_bytes))
        return min(self.store_max_bytes, max(3 * self.max_bytes, self.store_max_bytes // 4))

    @property
    def pin_pool_bytes(self) -> int:
        """The broker-wide pool for safety copies made for the model's undos (D28, M1): an eighth
        of the store, outside every task's share. With the shares (two tasks at three snapshots of
        `max_bytes` each) and one snapshot being made, the pool still fits the default store."""
        return self.store_max_bytes // 8

    @property
    def pin_pool_snapshots(self) -> int:
        """How many pinned safety copies the pool holds: a tenth of the count cap, at least one."""
        return max(1, self.max_snapshots // 10)

    def __post_init__(self) -> None:
        if type(self.mode) is not SnapshotMode:
            raise InvalidValueError("snapshot mode must be a SnapshotMode")
        for name, high in (
            ("max_bytes", 1024 * GIB),
            ("max_files", 10_000_000),
            ("store_max_bytes", 1024 * GIB),
            ("max_snapshots", 1000),
        ):
            value = getattr(self, name)
            if type(value) is not int or not 1 <= value <= high:
                raise InvalidValueError(f"{name} must be an int from 1 to {high}")
        for name, high in (("task_snapshots", 1000), ("task_bytes", 1024 * GIB)):
            value = getattr(self, name)
            if value is not None and (type(value) is not int or not 1 <= value <= high):
                raise InvalidValueError(f"{name} must be an int from 1 to {high}")
        if self.store_max_bytes < self.max_bytes:
            raise InvalidValueError("store_max_bytes must hold at least one snapshot")
        _require_duration("snapshot retention", self.retention, maximum=timedelta(days=3650))
        _require_duration("snapshot timeout", self.timeout, maximum=MAX_SNAPSHOT_TIMEOUT)
        if not self.btrfs_program or "\0" in self.btrfs_program or len(self.btrfs_program) > 1024:
            raise InvalidValueError("btrfs_program must be a program name or path")


def _require_duration(name: str, value: object, *, maximum: timedelta) -> None:
    if type(value) is not timedelta or not timedelta(0) < value <= maximum:
        raise InvalidValueError(f"{name} must be a positive timedelta of at most {maximum}")


@final
@dataclass(frozen=True, slots=True, kw_only=True)
class BrokerConfig:
    """The broker's settings. Directories are the user's data home and runtime socket directory;
    `deny` is the user's deny context (their home and XDG directories).

    - `retention`: how long a workspace is kept after its task ended (D7: 7 days).
    - `max_live_tasks`, `max_concurrent_runs`: bounds (I9); more are refused with `busy`.
    - `fs_timeout`: how long a decision-time or run-time file system call may take, one that
      reads or walks paths. `delete_timeout`: the same for deleting a workspace.
    - `prompt_timeout`: how long a prompt may wait for the user, at most `MAX_PROMPT_TIMEOUT`; a
      timeout is a denial. It and `fs_timeout` are limited together: a grant request spends the
      prompt (its time once shown, and up to `PROMPT_QUEUE_WAIT` before that, #145) and three file
      system calls (`FS_CALLS_PER_PROMPT`), and those and `PROMPT_SLACK` must fit in `PROMPT_WAIT`
      (275 s), which is what a caller waits. With the default `prompt_timeout`
      that leaves `fs_timeout` at most about 8.3 s; a shorter prompt leaves more.
    - `prompts_per_window`, `prompt_window`: how many prompts a task may cause in that long (I5:
      5 in 10 minutes); the rest are denied without asking, and the model is told why. A task that
      replaces another has what is left of the allowance of the one it replaces.
      `owner_prompts_per_window` is the ceiling of one connection over all its tasks (15).
    - `run_grace`: how long past its wall-clock limit a run may take to set up and be reaped.
    - `sandbox_path`: the `PATH` inside a sandbox (the runtime decides where its programs are).
    - `limits`: the sandbox limits of a run, except what a request may lower.
    - `write_run_wait`: how long a run that writes places another live run writes waits for it,
      before it is refused `busy` (D28, J7).
    - `max_connections_per_task`, `max_connections_per_instance`, `max_fan_out`: the bounds of
      tool composition (D31 (3), I9), counted per consumer task.
    - `snapshots`: undo (D28). `workspace_max_bytes`, `workspace_max_files`: what a task's
      workspace may hold; a run is refused while it holds more (#74's disk box, D28).
    """

    data_home: Path
    socket_directory: Path
    deny: DenyContext
    runtime: RuntimeSpec = field(default_factory=RuntimeSpec.merged_usr)
    limits: SandboxLimits = field(default_factory=SandboxLimits)
    require_landlock: bool = True
    require_scope_limits: bool = True
    retention: timedelta = DEFAULT_RETENTION
    sweep_interval: timedelta = timedelta(hours=1)
    max_live_tasks: int = 16
    max_concurrent_runs: int = 4
    max_runs_per_task: int = 1000
    fs_timeout: timedelta = timedelta(seconds=5)
    delete_timeout: timedelta = timedelta(seconds=60)
    prompt_timeout: timedelta = timedelta(seconds=120)
    prompts_per_window: int = 5
    owner_prompts_per_window: int = 15
    prompt_window: timedelta = timedelta(minutes=10)
    run_grace: timedelta = timedelta(seconds=20)
    sandbox_path: str = "/usr/bin:/bin"
    write_run_wait: timedelta = timedelta(seconds=20)
    snapshots: SnapshotSettings = field(default_factory=SnapshotSettings)
    workspace_max_bytes: int = 512 * 1024 * 1024
    workspace_max_files: int = 50_000
    max_connections_per_task: int = 16
    max_connections_per_instance: int = 8
    max_fan_out: int = 4

    def __post_init__(self) -> None:
        for name in ("require_landlock", "require_scope_limits"):
            if type(getattr(self, name)) is not bool:
                raise InvalidValueError(f"{name} must be a bool")
        ceiling = timedelta(days=3650)
        _require_duration("retention", self.retention, maximum=ceiling)
        _require_duration("sweep_interval", self.sweep_interval, maximum=timedelta(days=1))
        _require_duration("fs_timeout", self.fs_timeout, maximum=timedelta(minutes=5))
        _require_duration("delete_timeout", self.delete_timeout, maximum=timedelta(hours=1))
        _require_duration("prompt_timeout", self.prompt_timeout, maximum=MAX_PROMPT_TIMEOUT)
        _require_duration("prompt_window", self.prompt_window, maximum=timedelta(days=1))
        _require_duration("run_grace", self.run_grace, maximum=timedelta(minutes=5))
        _require_duration("write_run_wait", self.write_run_wait, maximum=MAX_WRITE_RUN_WAIT)
        spent = self.prompt_timeout + PROMPT_QUEUE_WAIT + FS_CALLS_PER_PROMPT * self.fs_timeout
        if spent + PROMPT_SLACK > PROMPT_WAIT:
            raise InvalidValueError(
                "prompt_timeout, the queue wait and the file system calls around a prompt "
                f"({FS_CALLS_PER_PROMPT} x fs_timeout) and {PROMPT_SLACK} must fit in {PROMPT_WAIT}"
            )
        for name in ("prompts_per_window", "owner_prompts_per_window"):
            value = getattr(self, name)
            if type(value) is not int or not 1 <= value <= 10_000:
                raise InvalidValueError(f"{name} must be an int from 1 to 10000")
        for name, high in (("max_live_tasks", 1024), ("max_concurrent_runs", 64)):
            value = getattr(self, name)
            if type(value) is not int or not 1 <= value <= high:
                raise InvalidValueError(f"{name} must be an int from 1 to {high}")
        if type(self.max_runs_per_task) is not int or not 1 <= self.max_runs_per_task <= 100_000:
            raise InvalidValueError("max_runs_per_task must be an int from 1 to 100000")
        if type(self.snapshots) is not SnapshotSettings:
            raise InvalidValueError("snapshots must be SnapshotSettings")
        for name, high in (
            ("workspace_max_bytes", 1024 * GIB),
            ("workspace_max_files", 10_000_000),
        ):
            value = getattr(self, name)
            if type(value) is not int or not 1 <= value <= high:
                raise InvalidValueError(f"{name} must be an int from 1 to {high}")
        for name in ("max_connections_per_task", "max_connections_per_instance", "max_fan_out"):
            value = getattr(self, name)
            if type(value) is not int or not 1 <= value <= 64:
                raise InvalidValueError(f"{name} must be an int from 1 to 64")
        if not self.sandbox_path or "\0" in self.sandbox_path or len(self.sandbox_path) > 1024:
            raise InvalidValueError("sandbox_path must be a non-empty path list")

    @property
    def broker_directory(self) -> Path:
        """Grants, audit log and the rest of the broker's data (ARCHITECTURE section 9)."""
        return self.data_home / "tumbleweed" / "broker"

    @property
    def snapshots_directory(self) -> Path:
        """Where copy snapshots live (ARCHITECTURE section 9); inside the broker's data, which is
        denied, and named on its own so that a rule that moves the data still covers it."""
        return self.broker_directory / "snapshots"

    @property
    def workspaces_directory(self) -> Path:
        return self.data_home / "tumbleweed" / "workspaces"

    def deny_context(self, environ: Mapping[str, str]) -> DenyContext:
        """The user's deny context with the broker's own entries added (see the module doc)."""
        extra = list(self.deny.extra)
        entries: list[tuple[str, str]] = [
            ("broker data", str(self.broker_directory)),
            ("broker workspaces", str(self.workspaces_directory)),
            ("broker snapshots", str(self.snapshots_directory)),
            ("broker sockets", str(self.socket_directory)),
            ("sandbox /tmp", TMPFS_TARGET),
            ("sandbox /workspace", WORKSPACE_TARGET),
            ("sandbox /inputs", INPUTS_TARGET),
            ("sandbox launcher", HELPER_TARGET),
        ]
        if self.snapshots.btrfs_directory is not None:
            entries.append(("btrfs snapshots", str(self.snapshots.btrfs_directory)))
        entries += [(f"sandbox runtime {root}", root) for root in _runtime_roots(self.runtime)]
        agent = _directory_of(environ.get("SSH_AUTH_SOCK", ""))
        if agent is not None:
            entries.append(("$SSH_AUTH_SOCK directory", agent))
        seen = {entry.path for entry in extra}
        for label, path in entries:
            if path not in seen:
                seen.add(path)
                extra.append(ExtraDeny(label=label[:64], path=path))
        if len(extra) > _MAX_EXTRA:
            raise InvalidValueError("too many extra deny entries")
        # The sandbox's /workspace is a directory of the workspaces: a link a tool makes there is
        # not the user's (D33 (11), #211), and the broker's own data is not configuration
        unscanned = [str(self.workspaces_directory), str(self.broker_directory)]
        if self.snapshots.btrfs_directory is not None:
            unscanned.append(str(self.snapshots.btrfs_directory))
        base = self.deny
        return DenyContext(
            homes=base.homes,
            config_home=base.config_home,
            data_home=base.data_home,
            state_home=base.state_home,
            cache_home=base.cache_home,
            runtime_dir=base.runtime_dir,
            tmux_tmpdir=base.tmux_tmpdir,
            uid=base.uid,
            extra=tuple(extra),
            unscanned=tuple(unscanned),
        )


def _runtime_roots(runtime: RuntimeSpec) -> list[str]:
    """The paths of the runtime to refuse grants over, a store's closure folded into its root
    (a NixOS runtime has a hundred store paths, and the deny list is bounded)."""
    roots: list[str] = []
    for target in runtime.targets:
        root = "/nix/store" if target.startswith("/nix/store/") else target
        if root not in roots:
            roots.append(root)
    return roots


def _directory_of(socket_path: str) -> str | None:
    """The directory of an agent socket, if it is an absolute path that is not just under `/`
    (`/` itself would refuse everything)."""
    if not socket_path.startswith("/"):
        return None
    directory = posixpath.dirname(posixpath.normpath(socket_path))
    try:
        if len(components_of(directory)) < 1:
            return None
    except InvalidValueError:
        return None
    return directory
