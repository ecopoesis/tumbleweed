"""The broker's service: tasks, grants, file access and sandbox runs, behind one `handle`.

This is the traffic cop (S17). `BrokerService.handle(owner, request)` takes one validated IPC
request and returns one response (`Refused` is a response: the broker's "no"). It owns what must
be one thing: the live tasks and their grants in memory, the database and the audit log they are
written to, and the workspaces. The pure decisions are S16's (`policy.decide`, `issue_grant`,
`select_grants`); everything here is what makes them true.

**Owners.** A task belongs to the connection that made it (`Owner`, one per IPC connection, given
by the daemon). A request about a task of another connection is answered `unknown_task`. When a
connection ends, its tasks end (a shell restart ends the current task: D7), and a broker that
starts finds no live task: whatever a stopped broker left live is ended, its grants revoked.

**Atomic sections.** There is no lock because there is no `await` between a decision and the
record of what it implies: `decide` or `select_grants`, the consumption of a once grant, the new
taint and the audit entries are one synchronous block (`_atomic`), so two requests racing for a
once grant cannot both win and a decision cannot outlive the state it was made on. Anything that
waits (the file system, the prompt, a sandbox) happens before or after such a block, and the
block re-reads the task, so a task that ended in the meantime refuses.

**Audit before act (I7).** The audit entries of a decision are written inside the transaction
that records it: if one cannot be written the transaction rolls back and the request is refused
(`unavailable`), so nothing privileged happens unrecorded. A run has two entries, written before
it starts and after it ends. Reads and listings of a task's own workspace are not decisions and
are not audited.

**The file system can hang.** Decision-time and run-time opens, walks, reads and deletions go
through `FsWorker`, which abandons a call after a deadline; the request then fails with `timeout`.

**The tool store (S23).** `list_tools`, `show_tool`, `export_tool` and `import_tool` are answered
here from `ToolStore`; none of them belongs to a task. Each is one synchronous block, so a version
that is opened is the one that is audited and returned, and a store that changes meanwhile cannot
make the two differ. An export is audited before the bundle is returned and an import before it
commits (inside `_atomic`, like every act that changes state); listing, showing and searching are
reads of the broker's own store and are not decisions. `save_tool` is the same block for a tool
saved from a task, whose taint is the broker's own record of it (I12); `save_tool`, `revert_tool`,
`open_tool`, `find_tools` and the tool-grant requests (S24, D30) are the same kind of synchronous
block, and a request that names a stored tool's binding has it **verified** against what this
module recorded when it opened the tool and against the store (`_context`) before anything else.

**Refusals never carry input.** A `Refused` message is fixed text: paths, commands and the
model's reason are never repeated in a response, a log line or an exception message, and no
`ValidationError` text ever leaves this module.
"""

import asyncio
import base64
import contextlib
import dataclasses
import itertools
import logging
import os
import time
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Final, Literal, Protocol, assert_never, final

from tumbleweed.broker.audit import (
    MAX_AUDITED_IDS,
    MAX_ROLLED_BACK_KINDS,
    AuditEntry,
    AuditLog,
    ConnectionMade,
    ConnectionRefused,
    ConnectionTainted,
    DaemonStart,
    FileAccess,
    GrantDecision,
    GrantRevoked,
    NoUndoAccepted,
    RolledBack,
    SandboxRun,
    SandboxRunResult,
    SnapshotDeleted,
    SnapshotFallback,
    SnapshotRefused,
    SnapshotTaken,
    TaskEndReason,
    ToolImportRefused,
    ToolOpenRefused,
    ToolSaved,
    ToolSearchTainted,
    ToolWriteTainted,
    UndoDone,
    WorkspaceDeleted,
    cut,
)
from tumbleweed.broker.audit import ConnectionRemoved as ConnectionRemovedEntry
from tumbleweed.broker.audit import TaskEnded as TaskEndedEntry
from tumbleweed.broker.audit import TaskStarted as TaskStartedEntry
from tumbleweed.broker.audit import ToolExported as ToolExportedEntry
from tumbleweed.broker.audit import ToolOpened as ToolOpenedEntry
from tumbleweed.broker.capabilities import CapabilityKind, FsRead, FsWrite, NetFull
from tumbleweed.broker.compose import InvalidRunError, Mount, disjoint_mounts, sandbox_environment
from tumbleweed.broker.config import SNAPSHOT_SLACK, BrokerConfig
from tumbleweed.broker.connections import (
    COMPUTED_INPUT_TEXT,
    CROSSING_BUSY_TEXT,
    CROSSING_DENIED_TEXT,
    CROSSING_UNAVAILABLE_TEXT,
    CYCLE_TEXT,
    FAN_OUT_TEXT,
    INPUT_TAKEN_TEXT,
    INPUTS_GONE_TEXT,
    INSTANCE_CAP_TEXT,
    INTEGRITY_TEXT,
    MARKED_TEXT,
    NET_WITH_INPUTS_TEXT,
    NO_CONNECTION_TEXT,
    SAME_INSTANCE_TEXT,
    TASK_CAP_TEXT,
    UNKNOWN_INSTANCE_TEXT,
    UNKNOWN_PORT_TEXT,
    Edge,
    makes_cycle,
    port_named,
    type_mismatch_text,
)
from tumbleweed.broker.deny import DenyRules, SkipLog
from tumbleweed.broker.errors import (
    AuditError,
    FsTimeoutError,
    PathError,
    PathFault,
    SnapshotError,
    SnapshotFault,
    StoreError,
    ToolBlobError,
    ToolBlobWriteError,
    ToolConflictError,
    ToolLineageBothError,
    ToolNotFoundError,
    ToolStoreFullError,
    ToolTaintConflictError,
    ToolVersionExhaustedError,
    UnknownTaskError,
    WorkspaceError,
    describe_fault,
    describe_snapshot_fault,
)
from tumbleweed.broker.fdio import FileKind, OpenedPath, read_capped
from tumbleweed.broker.fsworker import FsWorker
from tumbleweed.broker.grants import (
    Grant,
    GrantOrigin,
    GrantScope,
    OnceGrant,
    RunContext,
    RunTrigger,
    TaskGrant,
    ToolBinding,
    ToolGrant,
)
from tumbleweed.broker.identity import FsIdentity
from tumbleweed.broker.owner import Owner
from tumbleweed.broker.paths import ResolvedPath, StoredPath
from tumbleweed.broker.policy import (
    AccessRequest,
    Allow,
    BadExpiry,
    Deny,
    GrantSelection,
    Issued,
    NeedsPrompt,
    NoticeReason,
    Refusal,
    ScopeUnavailable,
    StaticDeny,
    TaintConflict,
    TaskEnded,
    TaskMismatch,
    Ungrantable,
    decide,
    describe,
    issue_grant,
    open_granted,
    select_grants,
    tool_grant_notices,
)
from tumbleweed.broker.prompts import (
    Allowed,
    CrossingSubject,
    DenialReason,
    Denied,
    GrantPrompt,
    NoNotices,
    NoticeInterface,
    NoUndoSubject,
    PromptAnswer,
    PromptInterface,
)
from tumbleweed.broker.snapshots import (
    MAX_TARGETS,
    BackendKind,
    SnapshotKind,
    SnapshotManager,
    SnapshotRecord,
    SnapshotTarget,
)
from tumbleweed.broker.store import (
    MAX_LIST,
    MAX_MARK_CHANGES,
    MAX_NET_MARKS,
    BrokerStore,
    MarkChange,
    StoredSnapshot,
    TaskRecord,
    ToolRecord,
    net_marks,
)
from tumbleweed.broker.task import TaintKind, TaskState, merged_taint
from tumbleweed.broker.toolflow import (
    BIT_CAP_TEXT,
    LINEAGE_BOTH_TEXT,
    NOT_VISIBLE_NET_TEXT,
    OPEN_REFUSAL_TEXT,
    SAVE_CAP_TEXT,
    WRITE_HIDDEN_TEXT,
    BoundRunError,
    bound_payload,
    open_refusal,
)
from tumbleweed.broker.toolstore import StoredTool, ToolStore, taint_names
from tumbleweed.broker.treeops import RestoreStats, measure
from tumbleweed.broker.workspace import open_in_workspace, read_workspace_file
from tumbleweed.broker.workspaces import Listing, Workspaces, list_directory
from tumbleweed.core.errors import InvalidValueError
from tumbleweed.core.ids import (
    ConnectionId,
    GrantId,
    PromptId,
    RunId,
    SnapshotId,
    TaskId,
    ToolId,
    ToolInstanceId,
)
from tumbleweed.core.types import ByteCount, ContentHash, ToolVersion, WorkspaceRelPath
from tumbleweed.ipc.broker_messages import (
    MODEL_ORIGIN,
    DirEntry,
    DirListing,
    EndTask,
    FileContent,
    GrantOutcome,
    ListDir,
    ListSnapshots,
    ListWorkspace,
    NetworkAccess,
    PickAccess,
    ReadAccess,
    ReadFile,
    ReadWorkspaceFile,
    RefusalReason,
    Refused,
    RequestGrant,
    Revoked,
    RevokeGrant,
    RunInSandbox,
    RunOrigin,
    RunResult,
    Scope,
    SnapshotInfo,
    SnapshotList,
    StartTask,
    Taint,
    TaskStarted,
    UndoLastChange,
    UndoResult,
    UndoSnapshot,
    WriteAccess,
)
from tumbleweed.ipc.broker_messages import TaskEnded as TaskEndedReply
from tumbleweed.ipc.connection_messages import (
    ConnectionInfo,
    ConnectionList,
    ConnectionRemoved,
    ConnectTools,
    ListConnections,
    RemoveConnection,
    ToolsConnected,
)
from tumbleweed.ipc.errors import ErrorCode, RequestRefused
from tumbleweed.ipc.messages import Echo, Ping, RequestBody, ResponseBody
from tumbleweed.ipc.prompt_messages import (
    AllowDecision,
    AnswerPrompt,
    CancelPrompts,
    ClosePrompt,
    DenyDecision,
    PromptAnswered,
    PromptDisplayed,
    PromptDisplayedAck,
    PromptsCancelled,
    ShowNotice,
    ShowPrompt,
)
from tumbleweed.ipc.tool_messages import (
    MAX_TOOL_GRANTS_LISTED,
    ExportTool,
    FindTools,
    ImportTool,
    ListToolGrants,
    ListTools,
    ListToolVersions,
    OpenTool,
    RevertTool,
    RevokeToolGrant,
    SaveTool,
    ShowTool,
    ToolBundle,
    ToolGrantInfo,
    ToolGrantList,
    ToolImported,
    ToolList,
    ToolMatches,
    ToolOpened,
    ToolShown,
    ToolStored,
    ToolSummary,
    ToolVersions,
)
from tumbleweed.sandbox.errors import (
    InvalidPolicyError,
    SandboxLaunchError,
    SandboxNetworkError,
    SandboxTeardownError,
    SandboxUnavailable,
    SandboxUnsupported,
)
from tumbleweed.sandbox.handler_protocol import handler_command
from tumbleweed.sandbox.limits import LimitsPlan
from tumbleweed.sandbox.policy import (
    INPUTS_TARGET,
    EnvName,
    EnvVar,
    GrantAccess,
    GrantMount,
    InputMount,
    MountPath,
    SandboxLimits,
    SandboxPolicy,
)
from tumbleweed.sandbox.result import (
    LandlockState,
    LimitKind,
    SandboxResult,
    Termination,
)
from tumbleweed.tools import (
    ToolDraft,
    ToolPackageError,
    ToolTooLargeError,
    draft_of,
    export_bundle,
    parse_bundle,
    parse_draft,
)
from tumbleweed.tools.limits import MAX_VERSIONS_PER_TOOL
from tumbleweed.tools.package import ToolPackage
from tumbleweed.ui.spec.names import StateKey
from tumbleweed.ui.spec.state import BoolState, FloatState, IntState, StateDecl, StringState
from tumbleweed.ui.spec.values import PortType

_log = logging.getLogger(__name__)


def _log_refusal(refusal: Refusal) -> None:
    """Name the rule of a static-deny refusal in the journal (a rule label, never a path): the
    model and the user are told only that the place is protected."""
    if isinstance(refusal, StaticDeny):
        _log.info("grant refused by the deny rule %s (%s)", refusal.entry, refusal.relation.value)


MAX_GRANTS_PER_TASK: Final = 64
_MAX_ENDED_PER_OWNER: Final = 256
_MAX_ENDED_WITH_INSTANCES: Final = 32
"""Ended tasks per connection whose instances are kept for connecting (D31 (2))."""
type RateLimitReason = Literal["rate_limited", "rate_limited_connection"]
"""Which prompt limit a request hit (I5): the task's lineage, or the connection's ceiling. The
values are the strings the audit has always carried."""
MAX_TOOL_GRANTS: Final = 100
"""Stored tool grants (I9): beyond it the prompt no longer offers `tool` (D30 (8))."""
MAX_NOTICES_PER_TASK: Final = 32
"""Grant notices a task remembers sending: each (tool, reason) is told once (#167, I9)."""
MAX_SESSION_NOTICES: Final = 64
"""Not-user-triggered notices a connection remembers: by D31 (4) a connection run never gets a tool
grant, so the same notice every task would be noise (#167)."""
MAX_INSTANCES_PER_TASK: Final = 32
"""Stored tools a task has opened and may still name in a binding (D30 (4))."""
MAX_SAVES_PER_TASK: Final = 20
"""Versions one task may save (D30 (5)), so that one reply cannot fill the store."""
FIND_FILES_REFUSED: Final = (
    "This task has the network, so it cannot be shown tools made in tasks that read files. Call "
    "start_task with fresh_context=true and search again."
)
MAX_CONTEXT_BITS: Final = 20
"""Lineage writes a context may make while net-tainted (D30 (6)): the bound on what a net task can
learn about versions it may not see, per user approval of the network."""
_BAD_BINDING: Final = "the tool binding is not one this task opened"
_LINEAGE_BOTH: Final = LINEAGE_BOTH_TEXT
_TAINT_CONFLICT: Final = (
    "this task's taint cannot be combined with the tool's: call start_task with "
    "fresh_context=true, then save again"
)
_PROBE_WAIT: Final = timedelta(seconds=15)
_SWEEP_BATCH: Final = 100
UNDO_LOCK_WAIT: Final = timedelta(seconds=90)
"""How long the user's undo waits for another undo before it is refused as busy."""
UNDO_STOP_WAIT: Final = timedelta(seconds=30)
"""How long the user's undo waits for the runs it stopped to be gone."""
_NESTING_MESSAGE: Final = (
    "refused: a write grant may not lie inside a read grant of the same task, and a read grant "
    "may not lie around a write grant: ask for one wider place, or revoke the other first"
)
_UNAVAILABLE_AUDIT: Final = "the audit log is unavailable, so nothing is done"


class Sandbox(Protocol):
    """What the service needs of a sandbox runner (`tumbleweed.sandbox.runner.SandboxRunner`)."""

    async def run(self, policy: SandboxPolicy) -> SandboxResult: ...

    async def limits_plan(self) -> LimitsPlan: ...

    async def aclose(self) -> None: ...


def _denial_message(reason: RateLimitReason) -> str:
    """What the model is told when a request is denied by a rate limit: fixed text (never the
    user's words, never a path)."""
    match reason:
        case "rate_limited":
            return "too many permission requests for this task; wait a while before asking again"
        case "rate_limited_connection":
            return "too many permission requests in all; wait a while before asking"
        case _:
            assert_never(reason)


def _prompt_denial_message(reason: DenialReason) -> str:
    """What the model is told when a prompt was not allowed: fixed text for each reason."""
    match reason:
        case "prompt_timeout":
            return "the user did not answer in time"
        case "prompt_not_shown":
            return "the user could not be asked in time: other questions were waiting first"
        case "no_prompt_ui":
            return "there is nobody to ask here"
        case "prompt_busy":
            return "the user could not be asked just now: too many questions are waiting"
        case "prompt_failed":
            return "the user could not be asked: the prompt did not work"
        case "scope_not_offered":
            return "the answer was not one the prompt offered, so nothing was granted"
        case "user_denied":
            return "the user did not allow it"
        case "request_cancelled" | "cancelled_unshown":
            return "the request was cancelled before the user answered"
        case "task_ended":
            return "the task ended before the user answered"
        case _:
            assert_never(reason)


class _Refuse(Exception):  # noqa: N818  (it is an answer, not a failure)
    """Internal: stop the request and answer `Refused(reason, message)`. Never leaves the module."""

    def __init__(self, reason: RefusalReason, message: str, code: str | None = None) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.code = code or reason  # what the audit log says: more exact than the reason


@final
class _Budget:
    """How many prompts may be asked in a window, on a monotonic clock (a wall clock that jumps
    would free or hold a task by the size of the jump). A prompt is counted when it is asked."""

    def __init__(self, limit: int, window: timedelta) -> None:
        self._limit = limit
        self._window = window.total_seconds()
        self._asked: deque[float] = deque()

    def exhausted(self, now: float) -> bool:
        while self._asked and now - self._asked[0] >= self._window:
            self._asked.popleft()
        return len(self._asked) >= self._limit

    def count(self, now: float) -> None:
        self._asked.append(now)


@dataclass(slots=True)
class _Live:
    """A live task: its policy state, who owns it and what it holds."""

    owner: Owner
    state: TaskState
    workspace: FsIdentity
    # What the task's lineage may still ask: shared with the task that replaces it (a model that
    # starts a new task does not get a new allowance).
    prompts: _Budget
    grants: list[Grant] = field(default_factory=list)
    runs: set[RunId] = field(default_factory=set)
    pending_runs: set[RunId] = field(default_factory=set)  # reserved, not yet authorised
    running: set["asyncio.Future[ResponseBody]"] = field(default_factory=set)
    instances: dict[ToolInstanceId, "_OpenedTool"] = field(default_factory=dict)
    connections: dict[ConnectionId, "_Connection"] = field(default_factory=dict)
    told: dict[tuple[ToolId, NoticeReason], None] = field(default_factory=dict)  # #167, I9
    saves: int = 0  # saves, refinements and reverts this task has made (not inherited)
    root: TaskId | None = None  # the root of its context (None: itself), which holds the bit budget


@dataclass(frozen=True, slots=True)
class _Connection:
    """A connection of a consumer task (D31): which instance's output feeds which instance's input.
    `passes_on` is the taint it handed the task; `crossing` says the user approved it as one
    (`prompt` names the prompt, when the interface had one)."""

    id: ConnectionId
    producer_task: TaskId
    producer: ToolInstanceId
    producer_port: StateKey
    producer_name: str
    consumer: ToolInstanceId
    consumer_port: StateKey
    consumer_name: str
    port_type: PortType
    same_task: bool
    passes_on: frozenset[TaintKind]
    crossing: bool
    prompt: PromptId | None


@dataclass(frozen=True, slots=True)
class _EndedTask:
    """What the broker kept of an ended task so that its tools can feed a later one (D31 (2)): the
    owner it belonged to and the instances it opened. In memory, bounded, per owner."""

    owner: Owner
    instances: dict[ToolInstanceId, "_OpenedTool"]
    fs: bool = False
    """The task had read files. Its taint is final, and fs tasks have a ring of their own (D31
    (2)): their ending must not push a clean or net task's instances out of the record."""


@dataclass(frozen=True, slots=True)
class _Producer:
    task: TaskId
    held: "_OpenedTool"
    taint: frozenset[TaintKind]
    same_task: bool


@dataclass(frozen=True, slots=True)
class _Plan:
    producer: _Producer
    consumer: "_OpenedTool"
    from_port: StateKey
    to_port: StateKey
    port_type: PortType
    merged: frozenset[TaintKind] | None  # None: a crossing


@dataclass(frozen=True, slots=True)
class _InputSource:
    """A producer workspace a run mounts read-only: the connection, its task and the identity the
    broker recorded for the workspace."""

    connection: ConnectionId
    task: TaskId
    identity: FsIdentity


@dataclass(frozen=True, slots=True)
class _OpenedTool:
    """A stored version the broker opened into a task, under the instance it named (D30 (4)):
    what a binding naming that instance must say."""

    tool: ToolId
    version: ToolVersion
    content_hash: ContentHash
    name: str


@dataclass(frozen=True, slots=True)
class _WriteRun:
    """A live run that mounts write grants: where, and the flow that can be stopped (D28, H10)."""

    paths: tuple[StoredPath, ...]
    flow: "asyncio.Task[object]"


@dataclass(frozen=True, slots=True)
class _Planned:
    """A snapshot taken for a run and not yet recorded, and what had to fall back on the way."""

    record: SnapshotRecord
    fallbacks: tuple[tuple[int, BackendKind, SnapshotFault], ...]


def _writes_in_place() -> bool:
    """Whether this host can put a single granted file back in place (Linux: `/proc/self/fd`)."""
    return Path("/proc/self/fd").is_dir()


def _nested(inner: StoredPath, outer: StoredPath) -> bool:
    n = len(outer.components)
    return inner.components[:n] == outer.components


def _pinned(each: StoredSnapshot) -> bool:
    """A safety copy made for a model undo that the user has not undone: in the pin pool."""
    return each.record.kind is SnapshotKind.UNDO and each.record.by_model and not each.undone


def _overlaps(first: Sequence[StoredPath], second: Sequence[StoredPath]) -> bool:
    """Whether any path of `first` is the same as, or inside, or contains, one of `second`."""
    return any(_nested(a, b) or _nested(b, a) for a in first for b in second)


def _covers(grant: StoredPath, target: StoredPath) -> bool:
    """Whether the write grant `grant` still covers `target`: the same object, or inside it."""
    if not _nested(target, grant):
        return False
    return len(target.components) > len(grant.components) or target.identity == grant.identity


@dataclass(slots=True)
class _RunPaths:
    """The descriptors of one run: its workspace and the grants it mounts. Closed after the run."""

    workspace: OpenedPath
    mounts: tuple[OpenedPath, ...]
    inputs: tuple[OpenedPath, ...] = ()
    input_ids: tuple[ConnectionId, ...] = ()

    def close(self) -> None:
        for opened in (self.workspace, *self.mounts, *self.inputs):
            opened.close()


def _close_paths(paths: _RunPaths) -> None:
    paths.close()


def utc_now() -> datetime:
    return datetime.now(UTC)


def _ids(ids: Iterable[GrantId]) -> tuple[GrantId, ...]:
    """The first `MAX_AUDITED_IDS` of some grant IDs, which is all an audit entry holds (the entry
    says how many there were where that matters): an entry can never be too long to build."""
    return tuple(itertools.islice(ids, MAX_AUDITED_IDS))


def _retry_after(failures: int) -> timedelta:
    """How long to leave a workspace that could not be deleted: an hour, doubling, up to a day."""
    return min(timedelta(hours=1) * (1 << max(0, min(failures, 8))), timedelta(days=1))


def _taint_names(taint: frozenset[TaintKind]) -> tuple[Taint, ...]:
    names: list[Taint] = []
    for kind in sorted(taint, key=lambda item: item.value):
        match kind:
            case TaintKind.FS:
                names.append("fs")
            case TaintKind.NET:
                names.append("net")
            case _ as unreachable:
                assert_never(unreachable)
    return tuple(names)


def _why(error: Exception) -> str:
    """A short fixed code for why a request was refused, for the audit log."""
    if isinstance(error, _Refuse):
        return error.code
    if isinstance(error, PathError):
        return error.fault.value
    if isinstance(error, FsTimeoutError):
        return "timeout"
    return "invalid_request"


def _wire_scope(grant: Grant) -> Scope | None:
    match grant:
        case OnceGrant():
            return "once"
        case TaskGrant():
            return "task"
        case ToolGrant():
            return "tool"
        case _ as unreachable:
            assert_never(unreachable)


def _reason_of_fault(fault: PathFault) -> RefusalReason:
    match fault:
        case PathFault.INVALID | PathFault.WRONG_KIND:
            return "invalid_request"
        case PathFault.SYMLINK | PathFault.SPECIAL_FILE | PathFault.IDENTITY_MISMATCH:
            return "unsafe"
        case PathFault.MISSING:
            return "not_found"
        case PathFault.DENIED | PathFault.PROTECTED:
            return "denied"
        case PathFault.TOO_LARGE:
            return "too_large"
        case PathFault.UNSUPPORTED | PathFault.IO:
            return "unavailable"
        case _ as unreachable:
            assert_never(unreachable)


def _reason_of_refusal(refusal: Refusal) -> RefusalReason:
    match refusal:
        case StaticDeny() | TaintConflict():
            return "denied"
        case TaskEnded() | TaskMismatch():
            return "unknown_task"
        case Ungrantable():
            return "not_found"
        case ScopeUnavailable() | BadExpiry():
            return "invalid_request"
        case _ as unreachable:
            assert_never(unreachable)


def _termination(value: Termination) -> Literal["exited", "timed_out", "output_limit"]:
    match value:
        case Termination.EXITED:
            return "exited"
        case Termination.TIMED_OUT:
            return "timed_out"
        case Termination.OUTPUT_LIMIT:
            return "output_limit"
        case _ as unreachable:
            assert_never(unreachable)


def _landlock(value: LandlockState) -> Literal["applied", "unavailable", "unknown"]:
    match value:
        case LandlockState.APPLIED:
            return "applied"
        case LandlockState.UNAVAILABLE:
            return "unavailable"
        case LandlockState.UNKNOWN:
            return "unknown"
        case _ as unreachable:
            assert_never(unreachable)


def _limit(value: LimitKind) -> Literal["memory_total", "pids", "cpu_rate"]:
    match value:
        case LimitKind.MEMORY_TOTAL:
            return "memory_total"
        case LimitKind.PIDS:
            return "pids"
        case LimitKind.CPU_RATE:
            return "cpu_rate"
        case _ as unreachable:
            assert_never(unreachable)


def _encode(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


@final
class BrokerService:
    """The broker's state and behaviour, without the transport. See the module docstring."""

    def __init__(
        self,
        *,
        config: BrokerConfig,
        store: BrokerStore,
        tools: ToolStore,
        audit_log: AuditLog,
        workspaces: Workspaces,
        fs: FsWorker,
        sandbox: Sandbox,
        prompts: PromptInterface,
        notices: NoticeInterface | None = None,
        environ: Mapping[str, str],
        snapshots: SnapshotManager,
        clock: Callable[[], datetime] = utc_now,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._config = config
        self._monotonic = monotonic
        self._owner_prompts: dict[Owner, _Budget] = {}  # one connection's ceiling over its tasks
        # The allowances of tasks that ended, for `prompt_window` and at most `_MAX_ENDED_PER_OWNER`
        # per connection (so that one connection's churn evicts nothing of another's), so that
        # ending a task and then starting one with `previous` does not start over:
        # owner -> task -> (allowance, when it ended).
        self._ended_prompts: dict[Owner, dict[TaskId, tuple[_Budget, float]]] = {}
        self._store = store
        self._tools = tools
        self._audit = audit_log
        self._workspaces = workspaces
        self._fs = fs
        self._sandbox = sandbox
        self._prompts = prompts
        self._notices: NoticeInterface = NoNotices() if notices is None else notices
        self._clock = clock
        self._deny = config.deny_context(environ)
        self._skip_log = SkipLog()  # one for all requests: a skipped directory is logged once
        self._live: dict[TaskId, _Live] = {}
        self._ended: dict[TaskId, _EndedTask] = {}  # D31 (2): ended tasks' instances, per owner
        self._slots = asyncio.Semaphore(config.max_concurrent_runs)
        self._sweeper: asyncio.Task[None] | None = None
        self._starting = 0  # tasks being made: counted against the cap before the first await
        self._creating: set[TaskId] = set()  # their workspaces, which are not orphans
        self._snapshots = snapshots
        self._inflight: set[SnapshotId] = set()  # saved, not yet recorded: not orphans
        self._protected: set[SnapshotId] = set()  # being undone, or the safety copy of an undo
        self._undo_lock = asyncio.Lock()  # one undo at a time in the whole broker
        self._undo_active: tuple[StoredPath, ...] = ()  # the places the undo in progress writes
        self._write_runs: dict[RunId, _WriteRun] = {}  # live runs that mount a write grant
        self._stopped_for_undo: set[RunId] = set()
        self._sweep_lock = asyncio.Lock()
        self._background: set[asyncio.Task[bool | None]] = set()
        self._told_in_session: dict[tuple[Owner, ToolId], None] = {}

    # --- life cycle ----------------------------------------------------------------------------

    async def start(self) -> None:
        """End what a stopped broker left live, remove workspaces nobody owns, sweep retention,
        and start the periodic sweep. Audits the start."""
        now = self._now()
        self._audit.append(
            DaemonStart(
                at=now,
                pid=_pid(),
                require_landlock=self._config.require_landlock,
                require_scope_limits=self._config.require_scope_limits,
            )
        )
        for record in self._store.live_tasks():
            try:
                self._end_stale(record, now)
            except Exception:  # noqa: BLE001  (one task that cannot be ended must not stop the start)
                # Not live in memory, so unusable whatever the database says; tried again at the
                # next start.
                _log.exception("a task left live by a stopped broker could not be ended on record")
        # Orphans and the first sweep can take as long as deleting takes: not before serving.
        self._sweeper = asyncio.get_running_loop().create_task(
            self._sweep_forever(), name="broker-retention-sweep"
        )

    async def close(self) -> None:
        """Stop the sweep and any run, and release the files. The service is not usable after."""
        sweeper, self._sweeper = self._sweeper, None
        if sweeper is not None:
            sweeper.cancel()
            await asyncio.gather(sweeper, return_exceptions=True)
        running = [future for live in self._live.values() for future in live.running]
        for future in running:
            future.cancel()
        await asyncio.gather(*running, return_exceptions=True)
        self._fs.close()
        self._workspaces.close()
        self._snapshots.close()
        self._audit.close()
        self._tools.close()
        self._store.close()

    def _now(self) -> datetime:
        moment = self._clock()
        if moment.utcoffset() is None:
            raise InvalidValueError("the broker's clock must give aware times")
        return moment

    def _end_stale(self, record: TaskRecord, now: datetime) -> None:
        """End a task a previous broker left live. Its grants are revoked and the end audited."""
        live = _Live(
            owner=Owner(-1),
            state=TaskState(task=record.task, taint=record.taint),
            workspace=record.workspace,
            grants=self._store.grants_of(record.task),
            prompts=self._new_budget(self._config.prompts_per_window),
        )
        with self._atomic() as entries:
            self._end_stored(live, TaskEndReason.STARTUP, now, entries)

    # --- retention -----------------------------------------------------------------------------

    async def sweep(self) -> int:
        """Delete the workspaces of tasks that ended more than the retention period ago. Returns
        how many were deleted. A workspace that cannot be deleted is audited and tried again later,
        after a pause that doubles with every failure (an hour, up to a day), so that a few
        undeletable ones cannot hold up the rest."""
        now = self._now()
        cutoff = now - self._config.retention
        deleted = 0
        for record in self._store.workspaces_to_delete(cutoff, now)[:_SWEEP_BATCH]:
            outcome: Literal["deleted", "missing", "failed"]
            reason: str | None = None
            try:
                outcome = await self._fs.call(
                    partial(self._workspaces.delete, record.task),
                    deadline=self._config.delete_timeout,
                )
            except (WorkspaceError, FsTimeoutError) as error:
                outcome, reason = "failed", type(error).__name__
                _log.warning("a workspace could not be deleted: %s", reason)
            if outcome != "failed":
                deleted += 1
            with self._atomic() as entries:
                if outcome != "failed":
                    self._store.mark_workspace_deleted(record.task)
                else:
                    self._store.delete_failed(record.task, now + _retry_after(record.failures))
                entries.append(
                    WorkspaceDeleted(
                        at=self._now(), task=record.task, outcome=outcome, reason=reason
                    )
                )
        await self._sweep_snapshots(now)
        return deleted

    async def _remove_orphans(self) -> None:
        """Delete directories named like a task that the database does not know: a crash between
        making a workspace and recording it leaves one. Other names are left alone."""
        known = self._store.known_tasks()
        for name in await self._fs.call(self._workspaces.names):
            try:
                task = TaskId(name)
            except InvalidValueError:
                continue
            # Judged now, not when the names were listed: a task being made has its workspace
            # before it has a record, and that is not an orphan.
            if task in known or task in self._creating or self._store.task(task) is not None:
                continue
            with contextlib.suppress(WorkspaceError, FsTimeoutError):
                await self._fs.call(
                    partial(self._workspaces.delete, task), deadline=self._config.delete_timeout
                )

    async def _sweep_forever(self) -> None:
        """Remove orphans and sweep at once (in the background, so that `start` is not held up by
        deleting), then every `sweep_interval`."""
        first = True
        while True:
            try:
                if first:
                    await self._remove_orphans()
                await self.sweep()
            except Exception:  # noqa: BLE001  (the sweep outlives anything: it is tried again)
                _log.exception("the retention sweep failed; it is tried again at the next one")
            first = False
            await asyncio.sleep(self._config.sweep_interval.total_seconds())

    # --- one request ---------------------------------------------------------------------------

    async def handle(self, owner: Owner, request: RequestBody) -> ResponseBody:
        """Answer one request of the connection `owner`. Raises only what the IPC layer should
        turn into an `internal` error (a bug) or `RequestRefused` (a request this peer never
        serves)."""
        try:
            return await self._dispatch(owner, request)
        except _Refuse as refusal:
            return Refused(kind="refused", reason=refusal.reason, message=refusal.message)
        except FsTimeoutError:
            return Refused(
                kind="refused", reason="timeout", message="the file system did not answer in time"
            )
        except PathError as error:
            return Refused(
                kind="refused",
                reason=_reason_of_fault(error.fault),
                message=describe_fault(error.fault),
            )
        except AuditError:
            return Refused(kind="refused", reason="unavailable", message=_UNAVAILABLE_AUDIT)
        except StoreError:
            return Refused(
                kind="refused", reason="unavailable", message="the broker's database is unavailable"
            )
        except WorkspaceError:
            return Refused(
                kind="refused", reason="unavailable", message="the workspace is unavailable"
            )
        except ToolNotFoundError:
            return Refused(kind="refused", reason="not_found", message="no such tool or version")
        except ToolConflictError:
            return Refused(
                kind="refused", reason="conflict", message="a tool with that ID is already stored"
            )
        except ToolStoreFullError:
            return Refused(kind="refused", reason="busy", message="the tool store is full")
        except ToolLineageBothError:
            return Refused(kind="refused", reason="denied", message=_LINEAGE_BOTH)
        except ToolTaintConflictError:
            return Refused(kind="refused", reason="denied", message=_TAINT_CONFLICT)
        except ToolVersionExhaustedError:
            return Refused(
                kind="refused", reason="too_large", message="the tool has no version number left"
            )
        except ToolBlobWriteError:
            return Refused(
                kind="refused", reason="unavailable", message="the tool store cannot be written"
            )
        except ToolBlobError:
            return Refused(
                kind="refused",
                reason="unsafe",
                message="the stored tool failed its integrity check and is not used",
            )
        except ToolPackageError:
            return Refused(
                kind="refused",
                reason="invalid_request",
                message="the tool package is not acceptable",
            )
        except InvalidRunError as error:
            return Refused(kind="refused", reason="invalid_request", message=str(error))
        except InvalidValueError:
            # Its text can quote the input; the answer says only that it was not acceptable.
            return Refused(
                kind="refused",
                reason="invalid_request",
                message="the request holds a value that is not acceptable",
            )

    async def _dispatch(self, owner: Owner, request: RequestBody) -> ResponseBody:
        match request:
            case StartTask():
                return await self._start_task(owner, request)
            case EndTask():
                return self._end_task(owner, request)
            case RequestGrant():
                return await self._request_grant(owner, request)
            case RevokeGrant():
                return self._revoke_grant(owner, request)
            case ReadWorkspaceFile():
                return await self._read_workspace_file(owner, request)
            case ReadFile():
                return await self._read_file(owner, request)
            case ListWorkspace():
                return await self._list_workspace(owner, request)
            case ListDir():
                return await self._list_dir(owner, request)
            case RunInSandbox():
                return await self._run_in_sandbox(owner, request)
            case UndoLastChange():
                return await self._undo_last_change(owner, request)
            case UndoSnapshot():
                return await self._undo_snapshot(owner, request)
            case ListSnapshots():
                return self._list_snapshots(request)
            case ListTools():
                return self._list_tools(request)
            case ShowTool():
                return self._show_tool(request)
            case ExportTool():
                return self._export_tool(request)
            case ImportTool():
                return self._import_tool(request)
            case SaveTool():
                return self._save_tool_request(owner, request)
            case RevertTool():
                return self._revert_tool(owner, request)
            case OpenTool():
                return self._open_tool(owner, request)
            case FindTools():
                return self._find_tools(owner, request)
            case ListToolVersions():
                return self._list_tool_versions(request)
            case ListToolGrants():
                return self._list_tool_grants()
            case RevokeToolGrant():
                return self._revoke_tool_grant(request)
            case ConnectTools():
                return await self._connect_tools(owner, request)
            case ListConnections():
                return self._list_connections(owner, request)
            case RemoveConnection():
                return self._remove_connection(owner, request)
            case AnswerPrompt():
                return self._answer_prompt(owner, request)
            case PromptDisplayed():
                return self._prompt_displayed(owner, request)
            case CancelPrompts():
                return self._cancel_prompts(owner, request)
            case ShowPrompt() | ClosePrompt() | ShowNotice() | Ping() | Echo():
                raise RequestRefused(ErrorCode.UNSUPPORTED_REQUEST, "not a broker request")
            case _:
                assert_never(request)

    def connection_closed(self, owner: Owner) -> None:
        """End every task of a connection that has gone (revoking its grants, stopping its runs)."""
        for live in [live for live in self._live.values() if live.owner == owner]:
            try:
                with self._atomic() as entries:
                    self._end_stored(live, TaskEndReason.CONNECTION_CLOSED, self._now(), entries)
            except Exception:  # noqa: BLE001  (whatever it is, the task must still end in memory)
                # The connection is gone whatever happens: the task must not stay usable and its
                # runs must stop. The database still says live, and the next start ends it.
                _log.exception("a task of a closed connection could not be ended on record")
            finally:
                self._apply_ended(live)
        for task in [task for task, kept in self._ended.items() if kept.owner == owner]:
            del self._ended[task]  # nobody can be this owner again: its record is unreachable
        # The connection's allowances go with it (a reconnect starts a new one: #147).
        self._owner_prompts.pop(owner, None)
        self._ended_prompts.pop(owner, None)

    # --- the tool store ------------------------------------------------------------------------

    def _list_tools(self, request: ListTools) -> ResponseBody:
        records = self._tools.find(request.query, request.limit)
        return ToolList(kind="tool_list", tools=tuple(_tool_summary(record) for record in records))

    def _show_tool(self, request: ShowTool) -> ResponseBody:
        opened = self._tools.open(request.tool, request.version)
        return ToolShown(
            kind="tool_shown",
            summary=_tool_summary(opened.record),
            document=opened.canonical.data.decode("utf-8"),
        )

    def _export_tool(self, request: ExportTool) -> ResponseBody:
        """Hand out the bundle of a verified version, once the export is on record: the entry is
        written first, so a bundle that left the broker always has one."""
        opened = self._tools.open(request.tool, request.version)
        bundle = export_bundle(opened.canonical)
        record = opened.record
        with self._atomic() as entries:
            entries.append(
                ToolExportedEntry(
                    at=self._now(),
                    tool=record.tool,
                    version=record.version,
                    hash=record.hash,
                    taint=taint_names(record.taint),
                )
            )
        return ToolBundle(
            kind="tool_bundle", summary=_tool_summary(record), bundle=bundle.decode("utf-8")
        )

    def _import_tool(self, request: ImportTool) -> ResponseBody:
        """Add the tool in a bundle (hostile input) to the store. A bundle that is refused is
        recorded with a closed reason and nothing of its content; one the store already holds,
        byte for byte, changes nothing and is not recorded."""
        try:
            canonical = parse_bundle(request.bundle.encode("utf-8"))
        except UnicodeEncodeError:  # a lone surrogate: not text, so not a bundle
            self._audit_import_refused("invalid")
            raise _Refuse("invalid_request", "the bundle is not acceptable") from None
        except ToolTooLargeError:
            self._audit_import_refused("too_large")
            raise _Refuse("too_large", "the bundle is too large") from None
        except ToolPackageError:
            self._audit_import_refused("invalid")
            raise _Refuse("invalid_request", "the bundle is not acceptable") from None
        now = self._now()
        try:
            with self._atomic() as entries:
                stored = self._tools.import_(canonical, now)
                if stored.created:
                    entries.append(_saved_entry(stored, now, task=None))
        except ToolConflictError:
            self._audit_import_refused("conflict")
            raise
        except ToolStoreFullError:
            self._audit_import_refused("full")
            raise
        except ToolBlobError:
            self._audit_import_refused("integrity", best_effort=True)
            raise
        except (ToolBlobWriteError, StoreError):
            self._audit_import_refused("error", best_effort=True)
            raise
        return ToolImported(
            kind="tool_imported", summary=_tool_summary(stored.record), created=stored.created
        )

    def _audit_import_refused(
        self,
        reason: Literal["invalid", "too_large", "conflict", "full", "integrity", "error"],
        *,
        best_effort: bool = False,
    ) -> None:
        """Record a refused import. With `best_effort` (a failure of the store or the disk, which
        may be why the log cannot be written either) a failure to record is logged, and the
        refusal the caller is about to raise is what the request gets."""
        try:
            with self._atomic() as entries:
                entries.append(ToolImportRefused(at=self._now(), reason=reason))
        except (AuditError, StoreError):
            if not best_effort:
                raise
            _log.error("a refused tool import could not be recorded")

    def save_tool(
        self, owner: Owner, task: TaskId, draft: ToolDraft, *, tool: ToolId | None = None
    ) -> StoredTool:
        """Store `draft` as a new tool, or as the next version of `tool`, saved from `task`.

        The package records the task's taint as the broker has it, read in the same block that
        stores the version (I12), so a grant that arrived a moment ago is in it. Raises
        `UnknownTaskError` if `task` is not a live task of `owner`, `ToolNotFoundError`,
        `ToolStoreFullError`, `ToolPackageError`, `AuditError` and `StoreError` as the store and
        the audit log do. The `SaveTool` request calls it.
        """
        try:
            live = self._owned(owner, task)
        except _Refuse:
            raise UnknownTaskError("no such task") from None
        now = self._now()
        with self._atomic() as entries:
            stored = self._tools.save(draft, tool=tool, taint=live.state.taint, at=now)
            entries.append(_saved_entry(stored, now, task=task))
        return stored

    # --- stored tools in a task (S24, D30) -----------------------------------------------------

    def _context(self, live: _Live, run: RunId, origin: RunOrigin) -> RunContext:
        """The run a request comes from, with the binding **verified** (D30 (2)): the instance
        must be one this task opened, for exactly that tool and hash, and the store must still
        have that version. The trigger is the shell's claim, and means something only with a
        binding that held."""
        trigger: RunTrigger
        match origin.trigger:
            case "model":
                trigger = RunTrigger.MODEL
            case "user_event":
                trigger = RunTrigger.USER_EVENT
            case "connection":
                trigger = RunTrigger.CONNECTION
            case _ as unreachable:
                assert_never(unreachable)
        binding = origin.binding
        if binding is None:
            return RunContext(run=run, trigger=trigger, tool=None)
        opened = live.instances.get(binding.instance)
        if (
            opened is None
            or opened.tool != binding.tool
            or opened.content_hash != binding.content_hash
        ):
            raise _Refuse("invalid_request", _BAD_BINDING, "bad_binding")
        record = self._store.tool_record(opened.tool, opened.version)
        if record is None or record.hash != opened.content_hash:
            raise _Refuse("invalid_request", _BAD_BINDING, "bad_binding")
        if trigger is RunTrigger.CONNECTION:
            # A value that arrived over a connection of this task whose consumer is this instance
            # (D31 (4)); the shell's word for it means nothing otherwise.
            held = None if origin.connection is None else live.connections.get(origin.connection)
            if held is None or held.consumer != binding.instance:
                raise _Refuse("invalid_request", _BAD_BINDING, "bad_binding")
        return RunContext(
            run=run,
            trigger=trigger,
            tool=ToolBinding(
                instance=binding.instance, tool=opened.tool, content_hash=opened.content_hash
            ),
        )

    def _payload_of(
        self,
        live: _Live,
        request: RunInSandbox,
        context: RunContext,
        inputs: Sequence[_Connection] = (),
    ) -> str | None:
        """The payload a run starts with. A run without a binding brings its own (model code, or
        the handlers of a tool that was not opened from the store). A run **with** one brings none:
        the broker reads the stored package, checks the handler is one its spec declares, and
        builds the payload from the stored code (I8, D30 (3))."""
        binding = context.tool
        if binding is None:
            return request.payload
        if request.command != handler_command():
            raise _Refuse(
                "invalid_request",
                "a stored tool runs through the handler shim only",
                "bound_command",
            )
        held = live.instances[binding.instance]  # `_context` checked that it is there
        try:
            opened = self._tools.open(held.tool, held.version)
        except ToolBlobError:
            raise _Refuse(
                "unsafe",
                "the stored tool failed its integrity check and is not used",
                "tool_integrity",
            ) from None
        except ToolNotFoundError:
            raise _Refuse("invalid_request", _BAD_BINDING, "bad_binding") from None
        if opened.record.hash != binding.content_hash:
            raise _Refuse("invalid_request", _BAD_BINDING, "bad_binding")
        try:
            roots = {
                str(c.consumer_port): f"{INPUTS_TARGET}/{c.id}"
                for c in inputs
                if c.port_type in ("image", "file")
            }
            return bound_payload(opened.canonical.package, request.payload, roots)
        except BoundRunError as error:
            raise _Refuse(
                "too_large" if error.fault == "too_large" else "invalid_request",
                "the stored tool's handler run is not acceptable",
                f"bound_{error.fault}",
            ) from None

    def _tell_of_unapplied(
        self,
        live: _Live,
        context: RunContext,
        grants: Sequence[Grant],
        selection: GrantSelection,
        now: datetime,
    ) -> None:
        """Tell the user, once per (tool, reason) in a task, that a grant that exists for this
        tool did not apply to this run (#167). The broker's own selection decides (at the `now`
        it was made), the run is never waited for, and a failure to tell is never the run's. A
        notice the interface did not take is not marked told, so the next run tries again."""
        try:
            notices = tool_grant_notices(grants, selection, context, now=now)
            _tool, name = self._tool_of(live, context)
            for notice in notices:
                key = (notice.tool, notice.reason)
                once = (live.owner, notice.tool)
                per_session = notice.reason is NoticeReason.NOT_USER_TRIGGERED
                if (
                    key in live.told
                    or name is None
                    or (per_session and once in self._told_in_session)
                ):
                    continue
                if not self._notices.notify(live.owner, live.state.task, notice, name):
                    continue
                if per_session:
                    if len(self._told_in_session) >= MAX_SESSION_NOTICES:
                        del self._told_in_session[next(iter(self._told_in_session))]
                    self._told_in_session[once] = None
                if len(live.told) >= MAX_NOTICES_PER_TASK:
                    del live.told[next(iter(live.told))]
                live.told[key] = None
        except Exception:  # noqa: BLE001  (a notice is never the run's failure)
            _log.warning("a notice about a tool grant could not be sent", exc_info=True)

    @staticmethod
    def _tool_of(live: _Live, context: RunContext) -> tuple[ToolId | None, str | None]:
        """The tool a prompt is for and its name (the tool's own text, from the index)."""
        binding = context.tool
        if binding is None:
            return None, None
        held = live.instances.get(binding.instance)
        return binding.tool, None if held is None else held.name

    def _live_tool_grants(self) -> list[Grant]:
        """The stored tool grants in force: an expired one is neither listed nor counted."""
        now = self._now()
        return [grant for grant in self._store.tool_grants() if not grant.is_expired(now)]

    def _tool_grant_count(self) -> int:
        return len(self._live_tool_grants())

    def _offered(self, scopes: frozenset[GrantScope]) -> frozenset[GrantScope]:
        """`scopes` without `tool` once as many tool grants are stored as there may be (I9)."""
        if GrantScope.TOOL in scopes and self._tool_grant_count() >= MAX_TOOL_GRANTS:
            return scopes - {GrantScope.TOOL}
        return scopes

    def _open_tool(self, owner: Owner, request: OpenTool) -> ResponseBody:
        """Open a stored version into a task: the task's taint is checked against the version's
        index taint and raised, in the block that records it, and the instance to show is named.

        A task sees a tool as its newest version within its taint (D30 (6)): with no version that
        is what is opened, and what a task may not see is **not found** for it, the same answer as
        for a tool that does not exist. Only a task that has not read files may name a version
        made in one: it is then marked, as by any other way of learning what that task read."""
        live = self._owned(owner, request.task)
        taint = live.state.taint
        version = request.version
        if version is None:
            seen = self._tools.view_of(request.tool, taint)
            if seen is None:
                self._audit_open_refused(request, "hidden_tool")
                raise self._not_found(taint)
            version = seen.version
        # Whether the task may see the version is decided on the index, before the blob is read.
        indexed = self._store.tool_record(request.tool, version)
        if indexed is None:
            raise self._not_found(taint)
        if len(indexed.taint) > 1:  # fs and net: it opens nowhere, and is nobody's to see
            self._audit_open_refused(request, "both_taints")
            raise self._not_found(taint)
        if TaintKind.NET in taint and TaintKind.FS in indexed.taint:
            self._audit_open_refused(request, "hidden_version")
            raise self._not_found(taint)
        refusal = open_refusal(taint, indexed.taint)
        if refusal is not None:  # a task that has read files, and a version that used the network
            self._audit_open_refused(request, refusal)
            raise _Refuse("denied", OPEN_REFUSAL_TEXT[refusal], f"open_{refusal}")
        try:
            opened = self._tools.open(request.tool, version)
        except ToolNotFoundError:
            raise self._not_found(taint) from None
        record = opened.record
        merged = taint | record.taint
        raised = merged != taint
        instance = ToolInstanceId.new()
        with self._atomic() as entries:
            if raised:
                self._store.set_taint(live.state.task, merged)
            entries.append(
                ToolOpenedEntry(
                    at=self._now(),
                    task=request.task,
                    tool=record.tool,
                    version=record.version,
                    hash=record.hash,
                    instance=instance,
                    taint=taint_names(record.taint),
                    task_taint=taint_names(merged),
                )
            )
        live.state = TaskState(task=live.state.task, taint=merged)
        live.instances[instance] = _OpenedTool(
            tool=record.tool, version=record.version, content_hash=record.hash, name=record.name
        )
        while len(live.instances) > MAX_INSTANCES_PER_TASK:
            forgotten = next(iter(live.instances))
            del live.instances[forgotten]
            for stale in [
                c.id for c in live.connections.values() if forgotten in (c.producer, c.consumer)
            ]:
                del live.connections[stale]  # no listing of a connection to a forgotten tool
        view = self._tools.view_of(record.tool, merged)
        return ToolOpened(
            kind="tool_opened",
            instance=instance,
            summary=_tool_summary(record),
            document=opened.canonical.data.decode("utf-8"),
            taint=taint_names(merged),
            raised=raised,
            newest=record.version if view is None else view.version,
        )

    def _audit_open_refused(
        self,
        request: OpenTool,
        reason: Literal[
            "both_taints", "fs_in_net_task", "net_in_fs_task", "hidden_tool", "hidden_version"
        ],
    ) -> None:
        try:
            self._audit.append(
                ToolOpenRefused(
                    at=self._now(),
                    task=request.task,
                    tool=request.tool,
                    version=request.version,
                    reason=reason,
                )
            )
        except AuditError:
            _log.error("a refused open of a stored tool could not be audited")

    def _find_tools(self, owner: Owner, request: FindTools) -> ResponseBody:
        """The model's search: each tool as the task sees it (D30 (6), I12), best first."""
        live = self._owned(owner, request.task)
        taint = live.state.taint
        raised = False
        if request.include_file_tools and TaintKind.FS not in taint:
            if TaintKind.NET in taint:
                raise _Refuse("denied", FIND_FILES_REFUSED, "find_files_in_net_task")
            taint = taint | {TaintKind.FS}
            raised = True
            with self._atomic() as entries:
                self._store.set_taint(live.state.task, taint)
                entries.append(ToolSearchTainted(at=self._now(), task=request.task))
            live.state = TaskState(task=live.state.task, taint=taint)
        # What the answer holds depends only on versions within the task's own taint, and each
        # tool is matched and ranked on its own text: nothing says what was left out.
        shown = self._tools.find_view(request.query, taint, request.limit)
        return ToolMatches(
            kind="tool_matches",
            tools=tuple(_tool_summary(record) for record in shown),
            task_taint=taint_names(taint),
            raised=raised,
        )

    @staticmethod
    def _not_found(taint: frozenset[TaintKind]) -> Exception:
        """The not-found answer of a task: one text for everything it cannot see (D30 (6)); a task
        that has the network is told how to see more."""
        if TaintKind.NET in taint:
            return _Refuse("not_found", NOT_VISIBLE_NET_TEXT, "not_visible")
        return ToolNotFoundError("no such tool or version")

    def _check_saves(self, live: _Live) -> None:
        """A task saves, refines and reverts at most `MAX_SAVES_PER_TASK` times (I9)."""
        if live.saves >= MAX_SAVES_PER_TASK:
            raise _Refuse("busy", SAVE_CAP_TEXT, "save_cap")

    def _spend_bit(self, live: _Live) -> None:
        """Count a write into a lineage made while the task has the network, before the gate and
        whatever the answer: what such an attempt can tell it about versions it may not see is at
        most a bit (D30 (6)), and a context has `MAX_CONTEXT_BITS` of them. The budget is kept on
        the context's root, shared by every task that continues it, live or ended, and only
        `fresh_context` starts a new one. A task without the network spends nothing: a write
        into a lineage it does not see whole marks it first, and then it carries no bit."""
        if TaintKind.NET not in live.state.taint:
            return
        root = live.root or live.state.task
        if self._store.context_writes(root) >= MAX_CONTEXT_BITS:
            raise _Refuse("busy", BIT_CAP_TEXT, "bit_cap")
        with self._store.transaction():
            self._store.count_context_write(root)

    def _gate_lineage(self, live: _Live, tool: ToolId) -> bool:
        """Before a write into the lineage of `tool` (a refinement or a revert): what the answer
        and the new version's number and taint depend on must be within what the task sees.

        A lineage nobody sees (an import that claims both) is not found. A net task whose lineage
        has a version made in a task that read files is refused with one fixed sentence, and the
        attempt counts toward the task's saves: the one bit that tells it is accepted and metered
        (D30 (6)). A task that has not read files takes the lineage's taint first, audited and
        persisted, as opening one of its versions would: it then is fs-tainted, and may be told
        anything about it."""
        taint = live.state.taint
        versions = self._tools.versions(tool)
        if not versions:
            raise self._not_found(taint)
        hidden = [record for record in versions if not record.taint <= taint]
        if not hidden:
            return False
        if any(len(record.taint) > 1 for record in versions):
            raise self._not_found(taint)
        if TaintKind.NET in taint and any(TaintKind.FS in record.taint for record in hidden):
            if len(hidden) == len(versions):  # nothing of it is the task's to see: not found
                raise self._not_found(taint)
            raise _Refuse("denied", WRITE_HIDDEN_TEXT, "hidden_lineage")
        if taint:
            return False  # a task that has read files, and a net version: the store's own conflict
        merged = frozenset().union(*(record.taint for record in hidden))
        with self._atomic() as entries:
            self._store.set_taint(live.state.task, merged)
            entries.append(ToolWriteTainted(at=self._now(), task=live.state.task, tool=tool))
        live.state = TaskState(task=live.state.task, taint=merged)
        return True

    def _list_tool_versions(self, request: ListToolVersions) -> ResponseBody:
        records = self._tools.versions(request.tool)
        if not records:
            raise ToolNotFoundError("no such tool")
        return ToolVersions(
            kind="tool_versions", versions=tuple(_tool_summary(record) for record in records)
        )

    def _save_tool_request(self, owner: Owner, request: SaveTool) -> ResponseBody:
        """Save the model's draft from the task: the broker parses it again, as strictly as a
        bundle, and takes the taint from its own record of the task."""
        live = self._owned(owner, request.task)
        self._check_saves(live)
        try:
            draft = parse_draft(request.draft.encode("utf-8"))
        except UnicodeEncodeError:  # a lone surrogate: not text, so not a draft
            raise _Refuse("invalid_request", "the tool draft is not acceptable") from None
        if request.tool is not None:
            self._spend_bit(live)  # before the gate, whatever the answer
            raised = self._gate_lineage(live, request.tool)
        else:
            raised = False
        stored = self.save_tool(owner, request.task, draft, tool=request.tool)
        live.saves += 1
        return ToolStored(kind="tool_stored", summary=_tool_summary(stored.record), raised=raised)

    def _revert_tool(self, owner: Owner, request: RevertTool) -> ResponseBody:
        """Save a copy of an older version as the newest (D30 (5)): versions stay immutable and the
        lineage linear. The copy's taint is the task's together with the copied version's."""
        live = self._owned(owner, request.task)
        self._check_saves(live)
        self._spend_bit(live)  # every attempt, before the gate, whatever the answer
        raised = self._gate_lineage(live, request.tool)
        newest = self._store.latest_version(request.tool)
        if newest is None:
            raise self._not_found(live.state.taint)
        if request.version == newest:
            raise _Refuse("invalid_request", "that is already the newest version", "revert_newest")
        try:
            source = self._tools.open(request.tool, request.version)
        except ToolNotFoundError:
            raise self._not_found(live.state.taint) from None
        claim = merged_taint(live.state.taint, source.record.taint)
        if claim is None:
            raise ToolTaintConflictError("the task's taint and the tool's cannot be combined")
        draft = draft_of(source.canonical.package)
        now = self._now()
        with self._atomic() as entries:
            stored = self._tools.save(draft, tool=request.tool, taint=claim, at=now)
            entries.append(
                _saved_entry(stored, now, task=request.task, reverted_from=request.version)
            )
        live.saves += 1
        return ToolStored(kind="tool_stored", summary=_tool_summary(stored.record), raised=raised)

    def _list_tool_grants(self) -> ResponseBody:
        infos: list[ToolGrantInfo] = []
        for grant in self._live_tool_grants():
            if not isinstance(grant, ToolGrant):
                continue
            capability = grant.capability
            access: Literal["fs.read", "net.full"]
            path: str | None
            match capability:
                case FsRead(path=stored):
                    access, path = "fs.read", stored.path
                case NetFull():
                    access, path = "net.full", None
                case FsWrite():
                    continue  # a tool grant is never a write (D30 (8)); not shown, not used
                case _ as unreachable:
                    assert_never(unreachable)
            versions = self._store.tool_versions(grant.tool, MAX_VERSIONS_PER_TOOL)
            bound = next((record for record in versions if record.hash == grant.content_hash), None)
            infos.append(
                ToolGrantInfo(
                    grant=grant.id,
                    tool=grant.tool,
                    tool_name=None if bound is None else bound.name,
                    version=None if bound is None else bound.version,
                    newest=bool(versions) and bound is not None and bound is versions[0],
                    access=access,
                    path=path,
                    issued_at=grant.issued_at,
                    expires_at=grant.expires_at,
                )
            )
        return ToolGrantList(kind="tool_grant_list", grants=tuple(infos[:MAX_TOOL_GRANTS_LISTED]))

    def _revoke_tool_grant(self, request: RevokeToolGrant) -> ResponseBody:
        """Revoke a tool grant: the user's chrome action. Audited in the transaction that revokes
        it; the next run selects its grants again, so it takes effect for that run."""
        found = next(
            (
                g
                for g in self._store.tool_grants()
                if isinstance(g, ToolGrant) and g.id == request.grant
            ),
            None,
        )
        if found is None:
            raise _Refuse("not_found", "no such tool grant")
        now = self._now()
        with self._atomic() as entries:
            if not self._store.revoke_grant(found.id, now):
                raise _Refuse("not_found", "no such tool grant")
            entries.append(
                GrantRevoked(at=now, task=None, grant=found.id, reason="revoked_by_user")
            )
        return Revoked(kind="revoked")

    # --- atomic sections and the end of a task -------------------------------------------------

    @contextmanager
    def _atomic(self) -> Iterator[list[AuditEntry]]:
        """A database transaction whose audit entries are written just before it commits.

        Append the entries to the list the block is given. If one cannot be written, the
        transaction is rolled back and `AuditError` propagates: the act did not happen. If the
        commit itself fails after the entries were written, they would say something that did not
        happen: a `rolled_back` entry follows them, naming their kinds (best effort: if it cannot
        be written either, that is logged).
        """
        entries: list[AuditEntry] = []
        written: list[str] = []
        try:
            with self._store.transaction():
                yield entries
                for entry in entries:
                    self._audit.append(entry)
                    written.append(entry.kind)
        except BaseException:
            if written:
                try:
                    self._audit.append(
                        RolledBack(
                            at=self._now(),
                            entries=tuple(written[:MAX_ROLLED_BACK_KINDS]),
                            count=len(written),
                        )
                    )
                except (AuditError, ValueError):  # a ValidationError is one
                    _log.error("entries were written for an act that was rolled back")
            raise

    def _end_stored(
        self, live: _Live, reason: TaskEndReason, now: datetime, entries: list[AuditEntry]
    ) -> list[GrantId]:
        """Record the end of a task and the revocation of its grants (inside `_atomic`)."""
        task = live.state.task
        revoked = [grant.id for grant in live.grants]
        for grant in revoked:
            self._store.revoke_grant(grant, now)
            entries.append(GrantRevoked(at=now, task=task, grant=grant, reason="task_ended"))
        self._store.end_task(task, now)
        entries.append(
            TaskEndedEntry(
                at=now,
                task=task,
                reason=reason,
                revoked=_ids(revoked),
                revoked_count=len(revoked),
            )
        )
        return revoked

    def _apply_ended(self, live: _Live) -> None:
        """Make an ended task unusable in memory and stop its runs."""
        self._live.pop(live.state.task, None)
        self._prompts.task_ended(live.owner, live.state.task)  # its prompts go; no grant follows
        self._remember_allowance(live)
        self._remember_instances(live)
        live.connections.clear()
        live.state = live.state.end()
        live.grants.clear()
        for future in list(live.running):
            future.cancel()

    def _remember_instances(self, live: _Live) -> None:
        """Keep an ended task's instances for `_MAX_ENDED_WITH_INSTANCES` tasks per owner (the
        oldest is forgotten), so that its tools can feed a task that starts later (D31 (2))."""
        if not live.instances:
            return
        fs = TaintKind.FS in live.state.taint
        self._ended[live.state.task] = _EndedTask(live.owner, dict(live.instances), fs)
        mine = [
            task for task, kept in self._ended.items() if kept.owner == live.owner and kept.fs == fs
        ]
        for task in mine[: max(0, len(mine) - _MAX_ENDED_WITH_INSTANCES)]:
            del self._ended[task]

    def _owned(self, owner: Owner, task: TaskId) -> _Live:
        live = self._live.get(task)
        if live is None or live.owner != owner:
            raise _Refuse("unknown_task", "no such task")
        return live

    def _grants_for(self, live: _Live) -> list[Grant]:
        return [*live.grants, *self._store.tool_grants()]

    # --- tool composition (S25, D31) -----------------------------------------------------------

    def _refuse_connection(
        self,
        live: _Live,
        reason: Literal[
            "unknown_instance",
            "hidden_instance",
            "unknown_port",
            "type_mismatch",
            "computed_input",
            "input_taken",
            "same_instance",
            "cycle",
            "task_cap",
            "instance_cap",
            "fan_out_cap",
            "integrity",
            "crossing_denied",
            "crossing_rate_limited",
            "crossing_unavailable",
            "crossing_cancelled",
        ],
        kind: RefusalReason,
        text: str,
        prompt: PromptId | None = None,
    ) -> _Refuse:
        """Audit a refused `connect_tools` (best effort: the refusal stands) and make the answer:
        the text is fixed, whatever the reason (the audit's reason is not model-visible)."""
        try:
            self._audit.append(
                ConnectionRefused(
                    at=self._now(), task=live.state.task, reason=reason, prompt=prompt
                )
            )
        except AuditError:
            _log.error("a refused connection could not be audited")
        return _Refuse(kind, text)

    def _producer_of(self, owner: Owner, live: _Live, instance: ToolInstanceId) -> _Producer | None:
        """The producer's instance from the broker's own records (D31 (2)): one of the consumer's
        task, or one of an ended task of the same owner. Anything else is not there."""
        held = live.instances.get(instance)
        if held is not None:
            return _Producer(live.state.task, held, live.state.taint, same_task=True)
        for task, ended in self._ended.items():
            kept = ended.instances.get(instance)
            if ended.owner != owner or kept is None:
                continue
            record = self._store.task(task)
            if record is None:
                return None
            return _Producer(task, kept, record.taint, same_task=False)
        return None

    def _package_of(self, live: _Live, held: _OpenedTool) -> ToolPackage:
        """The stored package of an instance, by the hash the broker recorded when it opened it."""
        try:
            opened = self._tools.open(held.tool, held.version)
        except (ToolBlobError, ToolNotFoundError):
            raise self._refuse_connection(live, "integrity", "unsafe", INTEGRITY_TEXT) from None
        if opened.record.hash != held.content_hash:
            raise self._refuse_connection(live, "integrity", "unsafe", INTEGRITY_TEXT)
        return opened.canonical.package

    @staticmethod
    def _is_computed(decl: StateDecl | None) -> bool:
        return isinstance(decl, BoolState | IntState | FloatState | StringState) and (
            decl.computed is not None
        )

    def _gate_connection(self, live: _Live, producer: _Producer) -> bool:
        """The visibility gate of D31 (8): what a task that is not fs-tainted after the call may
        learn. A net-tainted consumer is answered **exactly as for an unknown instance** about a
        producer of an fs-tainted task, before any read of the producer and with no prompt. A clean
        consumer that names one takes the fs taint first (persisted, audited), so that it is
        fs-tainted after the call and no later refusal tells a task that stays clean more. True
        if it took the taint."""
        if producer.same_task or TaintKind.FS not in producer.taint:
            return False
        taint = live.state.taint
        if TaintKind.NET in taint:
            raise self._refuse_connection(
                live, "hidden_instance", "not_found", UNKNOWN_INSTANCE_TEXT
            )
        if TaintKind.FS not in taint:
            merged = taint | {TaintKind.FS}
            with self._atomic() as entries:
                self._store.set_taint(live.state.task, merged)
                entries.append(ConnectionTainted(at=self._now(), task=live.state.task))
            live.state = TaskState(task=live.state.task, taint=merged)
            return True
        return False

    def _plan_connection(self, live: _Live, request: ConnectTools, producer: _Producer) -> _Plan:
        """Everything that can refuse a connection, in the order D31 (3) lists, on the broker's
        current records."""
        consumer = live.instances.get(request.to_instance)
        if consumer is None:
            raise self._refuse_connection(
                live, "unknown_instance", "not_found", UNKNOWN_INSTANCE_TEXT
            )
        source = self._package_of(live, producer.held)
        sink = self._package_of(live, consumer)
        output = port_named(source.manifest.outputs, request.from_port)
        taker = port_named(sink.manifest.inputs, request.to_port)
        if output is None or taker is None:
            raise self._refuse_connection(
                live, "unknown_port", "invalid_request", UNKNOWN_PORT_TEXT
            )
        if output.type != taker.type:
            raise self._refuse_connection(
                live,
                "type_mismatch",
                "invalid_request",
                type_mismatch_text(output.type, taker.type),
            )
        if self._is_computed(sink.ui.declarations().get(taker.name)):
            raise self._refuse_connection(
                live, "computed_input", "invalid_request", COMPUTED_INPUT_TEXT
            )
        connections = tuple(live.connections.values())
        if any(
            c.consumer == request.to_instance and c.consumer_port == taker.name for c in connections
        ):
            raise self._refuse_connection(live, "input_taken", "conflict", INPUT_TAKEN_TEXT)
        if request.from_instance == request.to_instance:
            raise self._refuse_connection(
                live, "same_instance", "invalid_request", SAME_INSTANCE_TEXT
            )
        if makes_cycle(
            (Edge(c.producer, c.consumer) for c in connections),
            request.from_instance,
            request.to_instance,
        ):
            raise self._refuse_connection(live, "cycle", "invalid_request", CYCLE_TEXT)
        config = self._config
        if len(connections) >= config.max_connections_per_task:
            raise self._refuse_connection(live, "task_cap", "busy", TASK_CAP_TEXT)
        for instance in (request.from_instance, request.to_instance):
            touching = sum(1 for c in connections if instance in (c.producer, c.consumer))
            if touching >= config.max_connections_per_instance:
                raise self._refuse_connection(live, "instance_cap", "busy", INSTANCE_CAP_TEXT)
        fan_out = sum(
            1
            for c in connections
            if c.producer == request.from_instance and c.producer_port == output.name
        )
        if fan_out >= config.max_fan_out:
            raise self._refuse_connection(live, "fan_out_cap", "busy", FAN_OUT_TEXT)
        merged = (
            live.state.taint
            if producer.same_task
            else merged_taint(live.state.taint, producer.taint)
        )
        return _Plan(producer, consumer, output.name, taker.name, output.type, merged)

    async def _connect_tools(self, owner: Owner, request: ConnectTools) -> ResponseBody:
        """Connect an output port to an input port (D31 (3), (6), (8)). Synchronous up to the
        prompt, if there is one; everything is read again after it."""
        live = self._owned(owner, request.task)
        producer = self._producer_of(owner, live, request.from_instance)
        if producer is None or request.to_instance not in live.instances:
            raise self._refuse_connection(
                live, "unknown_instance", "not_found", UNKNOWN_INSTANCE_TEXT
            )
        marked = self._gate_connection(live, producer)
        try:
            plan = self._plan_connection(live, request, producer)
        except _Refuse as refusal:
            if not marked:
                raise
            raise _Refuse(
                refusal.reason, f"{refusal.message} {MARKED_TEXT}", refusal.code
            ) from None
        approval: tuple[bool, PromptId | None] = (False, None)
        if plan.merged is None:
            approval = await self._ask_crossing(owner, live, plan)
            if self._live.get(request.task) is not live:
                raise _Refuse("unknown_task", "the task ended")
            producer = self._producer_of(owner, live, request.from_instance)
            if producer is None:
                raise self._refuse_connection(
                    live, "unknown_instance", "not_found", UNKNOWN_INSTANCE_TEXT
                )
            plan = self._plan_connection(live, request, producer)
            if plan.merged is not None:
                approval = (False, None)  # the world changed while the user decided: no crossing
        return self._make_connection(live, request, plan, approval)

    async def _ask_crossing(
        self, owner: Owner, live: _Live, plan: _Plan
    ) -> tuple[bool, PromptId | None]:
        """Ask the user to approve one crossing (D31 (6)): scope `once`, both tools and both
        effects named by the chrome in its own words. Anything but a clear yes refuses."""
        if self._rate_limited(live) is not None:
            raise self._refuse_connection(live, "crossing_rate_limited", "busy", CROSSING_BUSY_TEXT)
        self._count_prompt(live)
        producer_effect: Literal["fs", "net"] = (
            "fs" if TaintKind.FS in plan.producer.taint else "net"
        )
        consumer_effect: Literal["fs", "net"] = "net" if producer_effect == "fs" else "fs"
        prompt = GrantPrompt(
            task=live.state.task,
            run=RunId.new(),
            crossing=CrossingSubject(
                from_name=plan.producer.held.name,
                from_effect=producer_effect,
                to_name=plan.consumer.name,
                to_effect=consumer_effect,
            ),
            scopes=frozenset({GrantScope.ONCE}),
            reason="",
        )
        answer = await self._ask(prompt, owner)
        if isinstance(answer, Allowed) and answer.scope is GrantScope.ONCE:
            return True, answer.prompt
        asked = answer.prompt
        reason = answer.reason if isinstance(answer, Denied) else "user_denied"  # not a clear yes
        match reason:
            case "no_prompt_ui" | "prompt_busy" | "prompt_failed" | "prompt_not_shown":
                # (`prompt_not_shown`: never asked, so "did not approve" would be false)
                raise self._refuse_connection(
                    live, "crossing_unavailable", "denied", CROSSING_UNAVAILABLE_TEXT, asked
                )
            case "request_cancelled" | "cancelled_unshown" | "task_ended":
                # `cancelled_unshown` cannot arrive here (this prompt's run is `RunId.new()`, never
                # remembered as cancelled); it is listed so the match stays exhaustive over
                # `DenialReason`.
                raise self._refuse_connection(
                    live, "crossing_cancelled", "denied", CROSSING_DENIED_TEXT, asked
                )
            case "user_denied" | "prompt_timeout" | "scope_not_offered":
                raise self._refuse_connection(
                    live, "crossing_denied", "denied", CROSSING_DENIED_TEXT, asked
                )
            case _:
                assert_never(reason)

    def _make_connection(
        self,
        live: _Live,
        request: ConnectTools,
        plan: _Plan,
        approval: tuple[bool, PromptId | None],
    ) -> ResponseBody:
        """Record the connection: the taint it passes on is persisted with the audit entry, in one
        transaction, before anything can flow."""
        if self._live.get(live.state.task) is not live:
            raise _Refuse("unknown_task", "the task ended")
        crossing, prompt = approval
        producer = plan.producer
        passes_on: frozenset[TaintKind] = (
            frozenset() if producer.same_task or crossing else producer.taint
        )
        merged = live.state.taint if plan.merged is None else plan.merged
        connection = ConnectionId.new()
        with self._atomic() as entries:
            if merged != live.state.taint:
                self._store.set_taint(live.state.task, merged)
            entries.append(
                ConnectionMade(
                    at=self._now(),
                    task=live.state.task,
                    connection=connection,
                    producer_task=producer.task,
                    from_instance=request.from_instance,
                    from_port=str(plan.from_port),
                    to_instance=request.to_instance,
                    to_port=str(plan.to_port),
                    port_type=plan.port_type,
                    producer_taint=taint_names(producer.taint),
                    passes_on=taint_names(passes_on),
                    task_taint=taint_names(merged),
                    crossing=crossing,
                    prompt=prompt,
                )
            )
        live.state = TaskState(task=live.state.task, taint=merged)
        live.connections[connection] = _Connection(
            id=connection,
            producer_task=producer.task,
            producer=request.from_instance,
            producer_port=plan.from_port,
            producer_name=producer.held.name,
            consumer=request.to_instance,
            consumer_port=plan.to_port,
            consumer_name=plan.consumer.name,
            port_type=plan.port_type,
            same_task=producer.same_task,
            passes_on=passes_on,
            crossing=crossing,
            prompt=prompt,
        )
        return ToolsConnected(
            kind="tools_connected",
            connection=connection,
            port_type=plan.port_type,
            passes_on=taint_names(passes_on),
            crossing=crossing,
        )

    def _list_connections(self, owner: Owner, request: ListConnections) -> ResponseBody:
        live = self._owned(owner, request.task)
        return ConnectionList(
            kind="connection_list",
            connections=tuple(
                ConnectionInfo(
                    connection=c.id,
                    from_instance=c.producer,
                    from_port=c.producer_port,
                    from_name=c.producer_name,
                    to_instance=c.consumer,
                    to_port=c.consumer_port,
                    to_name=c.consumer_name,
                    port_type=c.port_type,
                    same_task=c.same_task,
                    passes_on=taint_names(c.passes_on),
                    crossing=c.crossing,
                )
                for c in live.connections.values()
            ),
        )

    def _remove_connection(self, owner: Owner, request: RemoveConnection) -> ResponseBody:
        """The user's chrome removes a connection. No taint is lowered (D31 (6))."""
        live = self._owned(owner, request.task)
        if request.connection not in live.connections:
            raise _Refuse("not_found", NO_CONNECTION_TEXT)
        with self._atomic() as entries:
            entries.append(
                ConnectionRemovedEntry(
                    at=self._now(), task=live.state.task, connection=request.connection
                )
            )
        del live.connections[request.connection]
        return ConnectionRemoved(kind="connection_removed")

    def _inputs_of(self, live: _Live, context: RunContext) -> tuple[_Connection, ...]:
        """The cross-task connections whose consumer is the instance this run is bound to (D31
        (5)): the only runs that get `/inputs`."""
        binding = context.tool
        if binding is None:
            return ()
        return tuple(
            c
            for c in live.connections.values()
            if not c.same_task
            and c.consumer == binding.instance
            and c.port_type in ("image", "file")  # a text value carries no file: no mount (B2)
        )

    def _input_sources(self, inputs: Sequence[_Connection]) -> tuple[_InputSource, ...]:
        """Where each producer workspace is, by the identity the broker recorded; a workspace that
        is gone refuses the run (retention is not extended)."""
        sources: list[_InputSource] = []
        for connection in inputs:
            record = self._store.task(connection.producer_task)
            if record is None or not record.workspace_present:
                raise _Refuse("not_found", INPUTS_GONE_TEXT, "input_gone")
            sources.append(_InputSource(connection.id, record.task, record.workspace))
        return tuple(sources)

    # --- tasks ---------------------------------------------------------------------------------

    def _previous_state(
        self, owner: Owner, previous: TaskId | None
    ) -> tuple[_Live | None, TaskState | None]:
        """The task that `start_task` replaces, as it is *now*: live and the owner's (its state is
        read here, so what a request on it did a moment ago is in it), or an ended one's record.
        `unknown_task` for any other. Synchronous: callers read it where they record."""
        if previous is None:
            return None, None
        live = self._live.get(previous)
        if live is not None:
            if live.owner != owner:
                raise _Refuse("unknown_task", "no such task")
            return live, live.state
        record = self._store.task(previous)
        if record is None:
            raise _Refuse("unknown_task", "no such task")
        return None, TaskState(task=record.task, taint=record.taint, ended=True)

    async def _start_task(self, owner: Owner, request: StartTask) -> ResponseBody:
        replaced, _ = self._previous_state(owner, request.previous)
        if len(self._live) + self._starting - (replaced is not None) >= self._config.max_live_tasks:
            raise _Refuse("busy", "too many tasks are live")
        task = TaskId.new()
        # Counted against the cap before the first await, so that tasks started together cannot
        # all pass the check; the workspace is not an orphan while it is being made.
        self._starting += 1
        self._creating.add(task)
        try:
            # If this request is cancelled, or gives up, while the directory is being made, the
            # directory is removed when the call finally returns.
            def remove(_identity: FsIdentity) -> None:
                with contextlib.suppress(WorkspaceError):
                    self._workspaces.delete(task)

            identity: FsIdentity = await self._fs.call(
                partial(self._workspaces.create, task), discard=remove
            )
            try:
                return self._record_new_task(owner, request, task, identity)
            except BaseException:
                await self._discard_workspace(task)
                raise
        finally:
            self._starting -= 1
            self._creating.discard(task)

    def _record_new_task(
        self, owner: Owner, request: StartTask, task: TaskId, identity: FsIdentity
    ) -> ResponseBody:
        """Record a task whose workspace exists. There is no `await` from reading the state of
        the task it replaces to recording the new one, so the taint inherited is the taint at the
        moment of recording: a grant that completed while the workspace was being made counts
        (I12)."""
        replaced, previous = self._previous_state(owner, request.previous)
        if len(self._live) - (replaced is not None) >= self._config.max_live_tasks:
            raise _Refuse("busy", "too many tasks are live")
        state = (
            TaskState(task=task)
            if previous is None
            else previous.successor(task, fresh_context=request.fresh_context)
        )
        now = self._now()
        root = self._context_root(request, replaced)
        with self._atomic() as entries:
            if replaced is not None:
                self._end_stored(replaced, TaskEndReason.REPLACED, now, entries)
            self._store.insert_task(
                TaskRecord(
                    task=task,
                    taint=state.taint,
                    created_at=now,
                    ended_at=None,
                    workspace_present=True,
                    workspace=identity,
                    context_root=root,
                )
            )
            entries.append(
                TaskStartedEntry(
                    at=now,
                    task=task,
                    previous=request.previous,
                    fresh_context=request.fresh_context,
                    taint=_taint_names(state.taint),
                )
            )
        if replaced is not None:
            self._apply_ended(replaced)
        budget = (
            replaced.prompts
            if replaced is not None
            else self._ended_allowance(owner, request.previous)
            or self._new_budget(self._config.prompts_per_window)
        )
        self._live[task] = _Live(
            owner=owner, state=state, workspace=identity, prompts=budget, root=root
        )
        return TaskStarted(kind="task_started", task=task, taint=_taint_names(state.taint))

    def _context_root(self, request: StartTask, replaced: "_Live | None") -> TaskId | None:
        """The root of the context a new task is in: the task itself (None) for one started
        with `fresh_context` or with no previous, else the root of the task it continues, live or
        ended, so that every task that continues one context shares its budget (D30 (6)). It is the
        broker's own record, never what the caller says about its current task."""
        if request.previous is None or request.fresh_context:
            return None
        if replaced is not None:
            return replaced.root or replaced.state.task
        record = self._store.task(request.previous)
        return None if record is None else record.context_root or record.task

    async def _discard_workspace(self, task: TaskId) -> None:
        """Remove a workspace whose task could not be recorded. Best effort: a failure leaves an
        orphan that the next start removes."""
        with contextlib.suppress(WorkspaceError, FsTimeoutError):
            await self._fs.call(
                partial(self._workspaces.delete, task), deadline=self._config.delete_timeout
            )

    def _end_task(self, owner: Owner, request: EndTask) -> ResponseBody:
        live = self._owned(owner, request.task)
        with self._atomic() as entries:
            revoked = self._end_stored(live, TaskEndReason.REQUESTED, self._now(), entries)
        self._apply_ended(live)
        return TaskEndedReply(kind="task_ended", revoked_grants=len(revoked))

    # --- grants --------------------------------------------------------------------------------

    def _revoke_grant(self, owner: Owner, request: RevokeGrant) -> ResponseBody:
        live = self._owned(owner, request.task)
        found = next((grant for grant in live.grants if grant.id == request.grant), None)
        if found is None:
            raise _Refuse("not_found", "no such grant")
        with self._atomic() as entries:
            self._store.revoke_grant(found.id, self._now())
            entries.append(
                GrantRevoked(
                    at=self._now(), task=live.state.task, grant=found.id, reason="requested"
                )
            )
        live.grants.remove(found)
        return Revoked(kind="revoked")

    async def _resolve(self, text: str) -> ResolvedPath:
        resolved: ResolvedPath = await self._fs.call(partial(ResolvedPath.resolve, text))
        return resolved

    async def _rules(self) -> DenyRules:
        rules: DenyRules = await self._fs.call(
            partial(DenyRules.build, self._deny, log=self._skip_log)
        )
        return rules

    def _answer_prompt(self, owner: Owner, request: AnswerPrompt) -> ResponseBody:
        """Hand the user's answer to the prompt interface, which takes it only from the connection
        the prompt was sent to, and only once (I5): any other is `unknown_prompt`."""
        decision = request.decision
        answer: PromptAnswer
        match decision:
            case AllowDecision():
                answer = Allowed(scope=GrantScope(decision.scope), picked=decision.picked)
            case DenyDecision():
                answer = Denied(reason=decision.reason)
            case _:
                assert_never(decision)
        if not self._prompts.answer(owner, request.prompt, answer):
            raise _Refuse("unknown_prompt", "no such prompt")
        return PromptAnswered(kind="prompt_answered")

    def _prompt_displayed(self, owner: Owner, request: PromptDisplayed) -> ResponseBody:
        """The shell says a prompt is on screen: it gets its own time from now (#145), once, from
        the connection it was sent to; any other is `unknown_prompt` and changes nothing."""
        if not self._prompts.displayed(owner, request.prompt):
            raise _Refuse("unknown_prompt", "no such prompt")
        return PromptDisplayedAck(kind="prompt_displayed_ack")

    def _cancel_prompts(self, owner: Owner, request: CancelPrompts) -> ResponseBody:
        """The reply that asked for `request.task`'s prompts is over (#189, D35): take them down.
        Only the owner of a live task can; a task of another connection is `unknown_task`, and
        what is cancelled is looked up under the owner, never by the prompt's id alone."""
        self._owned(owner, request.task)
        count = self._prompts.cancel(owner, request.task, request.run)
        return PromptsCancelled(kind="prompts_cancelled", count=min(count, 64))

    def _remember_allowance(self, live: _Live) -> None:
        """Keep an ended task's allowance for `prompt_window`, `_MAX_ENDED_PER_OWNER` per connection
        (the oldest goes first: a lineage whose allowance was evicted starts a fresh per-task
        allowance, still under its connection's ceiling)."""
        now = self._monotonic()
        window = self._config.prompt_window.total_seconds()
        kept = {
            task: entry
            for task, entry in self._ended_prompts.get(live.owner, {}).items()
            if now - entry[1] < window
        }
        while len(kept) >= _MAX_ENDED_PER_OWNER:
            del kept[next(iter(kept))]
        kept[live.state.task] = (live.prompts, now)
        self._ended_prompts[live.owner] = kept

    def _ended_allowance(self, owner: Owner, previous: TaskId | None) -> _Budget | None:
        """The allowance of `previous`, an ended task of `owner`'s that ended within the window."""
        kept = None if previous is None else self._ended_prompts.get(owner, {}).get(previous)
        if kept is None:
            return None
        if self._monotonic() - kept[1] >= self._config.prompt_window.total_seconds():
            return None
        return kept[0]

    def _new_budget(self, limit: int) -> _Budget:
        return _Budget(limit, self._config.prompt_window)

    def _rate_limited(self, live: _Live) -> RateLimitReason | None:
        """Why the task may not be asked now, or None (I5: 5 in 10 minutes, by default): the rest
        are denied without asking, and the model is told which limit it hit. A task that asks for
        permission over and over is the user's attention under attack, or a loop. The allowance is
        the lineage's (a task that replaces another, or one that replaces an ended one within the
        window, has what is left of it) and the connection has a ceiling over all its tasks, so that
        tasks started from nothing do not multiply it. Does not count this one."""
        now = self._monotonic()
        if live.prompts.exhausted(now):
            return "rate_limited"
        if self._owner_budget(live.owner).exhausted(now):
            return "rate_limited_connection"
        return None

    def _count_prompt(self, live: _Live) -> None:
        now = self._monotonic()
        live.prompts.count(now)
        self._owner_budget(live.owner).count(now)

    def _owner_budget(self, owner: Owner) -> _Budget:
        budget = self._owner_prompts.get(owner)
        if budget is None:
            budget = self._owner_prompts[owner] = self._new_budget(
                self._config.owner_prompts_per_window
            )
        return budget

    async def _request_grant(self, owner: Owner, request: RequestGrant) -> ResponseBody:
        context = self._context(self._owned(owner, request.task), request.run, request.origin)
        access = request.access
        if request.origin.trigger == "user_event" and isinstance(access, ReadAccess | WriteAccess):
            # The user's own buttons ask for the picker or the network; a path the requester chose
            # is never offered the tool scope (D30 (8)).
            kind = (
                CapabilityKind.FS_READ
                if isinstance(access, ReadAccess)
                else CapabilityKind.FS_WRITE
            )
            self._audit_denied(request, kind, None, "bound_access")
            raise _Refuse(
                "invalid_request", "a tool's access is asked by picker or network", "bound_access"
            )
        if isinstance(access, PickAccess):
            return await self._request_pick(owner, request, access, context)
        capability, resolved = await self._access_target(access)
        rules = await self._rules()
        asked = AccessRequest(task=request.task, run=context, capability=capability, path=resolved)
        path_text = None if resolved is None else resolved.text
        # From here to the prompt there is no `await`: the decision is made on the state as it is.
        live = self._owned(owner, request.task)
        decision = decide(live.state, self._grants_for(live), asked, rules=rules, now=self._now())
        match decision:
            case Allow(grant=grant_id):
                covering = next((g for g in self._grants_for(live) if g.id == grant_id), None)
                self._audit.append(
                    self._decision(
                        request,
                        capability,
                        path_text,
                        "covered",
                        grant=grant_id,
                        scope=None if covering is None else _wire_scope(covering),
                        reason=None,
                    )
                )
                return GrantOutcome(
                    kind="grant_outcome",
                    granted=True,
                    grant=grant_id,
                    scope=None if covering is None else _wire_scope(covering),
                    message="already covered by a grant",
                )
            case Deny(reason=refusal):
                _log_refusal(refusal)
                return self._denied(request, capability, path_text, refusal.kind, describe(refusal))
            case NeedsPrompt() as needs:
                tool, tool_name = self._tool_of(live, context)
                prompt = GrantPrompt(
                    task=request.task,
                    run=request.run,
                    tool=tool,
                    tool_name=tool_name,
                    capability=needs.capability,
                    scopes=self._offered(needs.scopes),
                    reason=request.reason,
                )
            case _:
                assert_never(decision)
        if self._nests_with_a_grant(live, capability, resolved):
            return self._denied(request, capability, path_text, "grant_nesting", _NESTING_MESSAGE)
        if self._held(live) >= MAX_GRANTS_PER_TASK:  # before asking: nobody is asked in vain
            self._audit_denied(request, capability, path_text, "grant_cap")
            raise _Refuse("busy", "the task holds as many grants as it may")
        if (limit := self._rate_limited(live)) is not None:
            return self._denied(request, capability, path_text, limit, _denial_message(limit))
        self._count_prompt(live)
        answer = await self._ask(prompt, owner)
        if isinstance(answer, Denied):
            return self._denied(
                request, capability, path_text, answer.reason, _prompt_denial_message(answer.reason)
            )
        try:
            return await self._issue_after_prompt(
                owner, request, asked, answer, path_text, GrantOrigin.PROMPT
            )
        except (_Refuse, PathError, FsTimeoutError, InvalidValueError) as error:
            # Whoever asked is told why, and the log says that the user's yes was not acted on.
            self._audit_denied(request, capability, path_text, _why(error))
            raise

    async def _request_pick(
        self, owner: Owner, request: RequestGrant, access: PickAccess, context: RunContext
    ) -> ResponseBody:
        """The trusted picker: the user chooses a file or folder and the choice is the grant (S18).

        Nothing about the path can be decided before the user chooses, so before the prompt there
        are only the checks that do not need it (a net-tainted task can be given no file, the grant
        cap, the rate limit); the choice is then resolved and goes through the same issuance as any
        other grant (the deny rules, the taint rule, the cap).
        """
        capability = CapabilityKind.FS_READ
        live = self._owned(owner, request.task)
        if TaintKind.NET in live.state.taint:  # whatever is picked is `fs`: do not ask in vain
            conflict = TaintConflict(held=TaintKind.NET, wanted=TaintKind.FS)
            return self._denied(request, capability, None, conflict.kind, describe(conflict))
        if self._held(live) >= MAX_GRANTS_PER_TASK:
            self._audit_denied(request, capability, None, "grant_cap")
            raise _Refuse("busy", "the task holds as many grants as it may")
        if (limit := self._rate_limited(live)) is not None:
            return self._denied(request, capability, None, limit, _denial_message(limit))
        self._count_prompt(live)
        tool, tool_name = self._tool_of(live, context)
        prompt = GrantPrompt(
            task=request.task,
            run=request.run,
            pick=access.choose,
            tool=tool,
            tool_name=tool_name,
            scopes=self._offered(
                frozenset({GrantScope.ONCE, GrantScope.TASK, GrantScope.TOOL})
                if context.tool is not None and context.trigger is RunTrigger.USER_EVENT
                else frozenset({GrantScope.ONCE, GrantScope.TASK})
            ),
            reason=request.reason,
        )
        answer = await self._ask(prompt, owner)
        if isinstance(answer, Denied):
            return self._denied(
                request, capability, None, answer.reason, _prompt_denial_message(answer.reason)
            )
        if answer.picked is None:  # a picker prompt is answered with a choice, or denied
            return self._denied(
                request, capability, None, "prompt_failed", _prompt_denial_message("prompt_failed")
            )
        picked_text: str | None = None  # what the audit says the user picked, once it is resolved
        try:
            resolved = await self._resolve(answer.picked)
            picked_text = resolved.text
            asked = AccessRequest(
                task=request.task, run=context, capability=capability, path=resolved
            )
            return await self._issue_after_prompt(
                owner, request, asked, answer, resolved.text, GrantOrigin.PICKER
            )
        except (_Refuse, PathError, FsTimeoutError, InvalidValueError) as error:
            self._audit_denied(request, capability, picked_text, _why(error))
            raise

    async def _issue_after_prompt(
        self,
        owner: Owner,
        request: RequestGrant,
        asked: AccessRequest,
        answer: Allowed,
        path_text: str | None,
        origin: GrantOrigin,
    ) -> ResponseBody:
        capability = asked.capability
        rules = await self._rules()  # rebuilt at issuance (S16): the list may have grown
        live = self._owned(owner, request.task)
        if self._nests_with_a_grant(live, capability, asked.path):  # a picked folder, say
            return self._denied(request, capability, path_text, "grant_nesting", _NESTING_MESSAGE)
        if self._held(live) >= MAX_GRANTS_PER_TASK:
            raise _Refuse("busy", "the task holds as many grants as it may")
        issuance = issue_grant(
            live.state,
            asked,
            scope=answer.scope,
            origin=origin,
            grant_id=GrantId.new(),
            rules=rules,
            now=self._now(),
            expires_at=answer.expires_at,
            grants=self._grants_for(live),
        )
        match issuance:
            case Deny(reason=refusal):
                _log_refusal(refusal)
                return self._denied(request, capability, path_text, refusal.kind, describe(refusal))
            case Issued(grant=grant, task=state):
                scope = _wire_scope(grant)
                if isinstance(grant, ToolGrant) and self._tool_grant_count() >= MAX_TOOL_GRANTS:
                    raise _Refuse("busy", "as many tool grants are held as there may be")
                with self._atomic() as entries:
                    # A tool grant belongs to no task: it outlives this one (D30 (8)).
                    self._store.insert_grant(
                        grant, None if isinstance(grant, ToolGrant) else live.state.task
                    )
                    self._store.set_taint(live.state.task, state.taint)
                    entries.append(
                        self._decision(
                            request,
                            capability,
                            path_text,
                            "granted",
                            grant=grant.id,
                            scope=scope,
                            reason=None,
                            expires_at=grant.expires_at,
                        )
                    )
                if not isinstance(
                    grant, ToolGrant
                ):  # `_grants_for` reads tool grants from the store
                    live.grants.append(grant)
                live.state = state
                return GrantOutcome(
                    kind="grant_outcome",
                    granted=True,
                    grant=grant.id,
                    scope=scope,
                    message="granted by the user",
                    picked=path_text if origin is GrantOrigin.PICKER else None,
                )
            case _:
                assert_never(issuance)

    def _nests_with_a_grant(
        self, live: _Live, capability: CapabilityKind, resolved: ResolvedPath | None
    ) -> bool:
        """Whether a grant of `capability` at `resolved` would sit strictly inside a read grant (for
        a write), or strictly around a write grant (for a read) of the task: every run of the task
        would then be refused (`compose.disjoint_mounts`), so it is refused here, before anyone is
        asked (D28, H14). The same place twice is fine: the write is the one mounted."""
        if resolved is None or capability not in (CapabilityKind.FS_READ, CapabilityKind.FS_WRITE):
            return False
        for grant in self._grants_for(live):
            held = grant.capability
            if capability is CapabilityKind.FS_WRITE and isinstance(held, FsRead):
                if resolved.below(held.path):  # strictly inside: names to follow
                    return True
            elif capability is CapabilityKind.FS_READ and isinstance(held, FsWrite):
                mine = resolved.components
                if (
                    len(held.path.components) > len(mine)
                    and held.path.components[: len(mine)] == mine
                ):
                    return True
        return False

    async def _access_target(
        self, access: ReadAccess | WriteAccess | NetworkAccess
    ) -> tuple[CapabilityKind, ResolvedPath | None]:
        match access:
            case ReadAccess(path=text):
                return CapabilityKind.FS_READ, await self._resolve(text)
            case WriteAccess(path=text):
                return CapabilityKind.FS_WRITE, await self._resolve(text)
            case NetworkAccess():
                return CapabilityKind.NET_FULL, None
            case _ as unreachable:
                assert_never(unreachable)

    async def _ask(self, prompt: GrantPrompt, owner: Owner) -> PromptAnswer:
        """The user's answer, or a denial: a timeout, a failure or an answer that is not allowed
        by what was offered all deny."""
        # The prompt interface keeps the stages (waiting to be shown, then the user's time: #145);
        # this is the cap on the whole of it, which no interface can outlast.
        limit = asyncio.timeout(
            (self._config.prompt_timeout + self._prompts.queue_wait).total_seconds()
        )
        answer: object
        try:
            async with limit:
                answer = await self._prompts.ask(prompt, owner)
        except TimeoutError:
            if limit.expired():
                return Denied(reason="prompt_timeout")
            _log.exception("the prompt interface failed")
            return Denied(reason="prompt_failed")
        except Exception:  # noqa: BLE001  (the prompt is code we do not own: its failure denies)
            _log.exception("the prompt interface failed")
            return Denied(reason="prompt_failed")
        if isinstance(answer, Allowed):
            if answer.scope not in prompt.scopes:
                return Denied(reason="scope_not_offered")
            if (answer.picked is None) != (prompt.pick is None):
                # A choice answers the picker and nothing else: the user did not choose a path for
                # a prompt that named one, and a picker is not answered without a choice.
                return Denied(reason="prompt_failed")
            return answer
        if isinstance(answer, Denied):
            return answer
        # A prompt written wrong can answer anything: only the two answers count.
        return Denied(reason="prompt_failed")  # type: ignore[unreachable]  # the declared type is closed; a prompt may not be

    def _decision(
        self,
        request: RequestGrant,
        capability: CapabilityKind,
        path: str | None,
        outcome: Literal["covered", "granted", "denied"],
        *,
        grant: GrantId | None,
        scope: Scope | None,
        reason: str | None,
        expires_at: datetime | None = None,
    ) -> GrantDecision:
        return GrantDecision(
            at=self._now(),
            task=request.task,
            run=request.run,
            capability=capability.value,
            path=None if path is None else cut(path, 4096),
            outcome=outcome,
            grant=grant,
            scope=scope,
            reason=None if reason is None else cut(reason),
            model_reason=cut(request.reason),
            expires_at=expires_at,
        )

    def _audit_denied(
        self, request: RequestGrant, capability: CapabilityKind, path: str | None, why: str
    ) -> None:
        """Record a denial that is about to be answered with a refusal. The refusal stands if the
        entry cannot be written."""
        try:
            self._audit.append(
                self._decision(
                    request, capability, path, "denied", grant=None, scope=None, reason=why
                )
            )
        except AuditError:
            _log.error("a denied grant could not be audited")

    @staticmethod
    def _held(live: _Live) -> int:
        """The grants a task holds against its cap: not the once grants that are used up."""
        return len(live.grants)  # used-up once grants are dropped when they are used up

    def _denied(
        self,
        request: RequestGrant,
        capability: CapabilityKind,
        path: str | None,
        why: str,
        message: str,
    ) -> ResponseBody:
        self._audit.append(
            self._decision(request, capability, path, "denied", grant=None, scope=None, reason=why)
        )
        return GrantOutcome(
            kind="grant_outcome", granted=False, grant=None, scope=None, message=message
        )

    # --- the task's own workspace --------------------------------------------------------------

    async def _read_workspace_file(self, owner: Owner, request: ReadWorkspaceFile) -> ResponseBody:
        live = self._owned(owner, request.task)
        data: bytes = await self._fs.call(
            partial(
                self._read_in_workspace,
                live.state.task,
                live.workspace,
                request.path,
                request.max_bytes,
            )
        )
        return FileContent(kind="file_content", size=len(data), data=_encode(data))

    def _read_in_workspace(
        self, task: TaskId, identity: FsIdentity, rel: WorkspaceRelPath, max_bytes: int
    ) -> bytes:
        with self._workspaces.open_workspace(task, identity) as root:
            return read_workspace_file(root, rel, max_bytes=ByteCount(max_bytes))

    async def _list_workspace(self, owner: Owner, request: ListWorkspace) -> ResponseBody:
        live = self._owned(owner, request.task)
        listing: Listing = await self._fs.call(
            partial(self._list_in_workspace, live.state.task, live.workspace, request.path)
        )
        return _listing(listing)

    def _list_in_workspace(
        self, task: TaskId, identity: FsIdentity, rel: WorkspaceRelPath | None
    ) -> Listing:
        with self._workspaces.open_workspace(task, identity) as root:
            if rel is None:
                return list_directory(root)
            with open_in_workspace(root, rel, want=FileKind.DIRECTORY) as directory:
                return list_directory(directory)

    # --- files under a grant -------------------------------------------------------------------

    async def _read_file(self, owner: Owner, request: ReadFile) -> ResponseBody:
        allow, stored, rules, resolved = await self._authorise_file(
            owner, request.task, request.run, request.path, "read_file", request.origin
        )
        try:
            data: bytes = await self._fs.call(
                partial(self._read_granted, stored, rules, allow, request.max_bytes)
            )
        except (PathError, FsTimeoutError) as error:
            self._audit_file_refused(request.task, request.run, "read_file", resolved, allow, error)
            raise
        return FileContent(kind="file_content", size=len(data), data=_encode(data))

    @staticmethod
    def _read_granted(stored: StoredPath, rules: DenyRules, allow: Allow, max_bytes: int) -> bytes:
        limit = ByteCount(max_bytes)
        with open_granted(stored, rules=rules) as root:
            if allow.within_grant is None:
                return read_capped(root, limit)
            return read_workspace_file(
                root, allow.within_grant, max_bytes=limit, expect=allow.target
            )

    async def _list_dir(self, owner: Owner, request: ListDir) -> ResponseBody:
        allow, stored, rules, resolved = await self._authorise_file(
            owner, request.task, request.run, request.path, "list_dir", request.origin
        )
        try:
            listing: Listing = await self._fs.call(
                partial(self._list_granted, stored, rules, allow)
            )
        except (PathError, FsTimeoutError) as error:
            self._audit_file_refused(request.task, request.run, "list_dir", resolved, allow, error)
            raise
        return _listing(listing)

    def _audit_file_refused(
        self,
        task: TaskId,
        run: RunId,
        operation: Literal["read_file", "list_dir"],
        resolved: ResolvedPath,
        allow: Allow,
        error: Exception,
    ) -> None:
        """The decision allowed it (and said so) but opening what was granted refused: a swapped
        file, a vanished one, a hung mount. The entry that follows says what became of it."""
        try:
            self._audit.append(
                self._file_entry(
                    task, run, operation, resolved, "refused", allow.grant, False, _why(error)
                )
            )
        except AuditError:
            _log.error("a refused read could not be audited")

    @staticmethod
    def _list_granted(stored: StoredPath, rules: DenyRules, allow: Allow) -> Listing:
        with open_granted(stored, rules=rules) as root:
            if allow.within_grant is None:
                return list_directory(root)
            with open_in_workspace(
                root, allow.within_grant, want=FileKind.DIRECTORY, expect=allow.target
            ) as directory:
                return list_directory(directory)

    async def _authorise_file(
        self,
        owner: Owner,
        task: TaskId,
        run: RunId,
        text: str,
        operation: Literal["read_file", "list_dir"],
        origin: RunOrigin,
    ) -> tuple[Allow, StoredPath, DenyRules, ResolvedPath]:
        """Decide a read or listing under a grant. On success, the consumption of a once grant,
        the task's taint and the audit entry are recorded, and the grant to open is returned."""
        self._owned(owner, task)
        if origin != MODEL_ORIGIN:
            # A read hands its bytes back to the caller, not to a stored tool's sandboxed run: no
            # tool grant serves it, whatever the origin claims (D30 (2)(b)).
            self._audit_bound_read(task, run, operation, text)
            raise _Refuse(
                "invalid_request", "a read or listing is never a stored tool's", "bound_read"
            )
        resolved = await self._resolve(text)
        rules = await self._rules()
        live = self._owned(owner, task)  # the task may have ended while the file system answered
        context = self._context(live, run, origin)
        asked = AccessRequest(
            task=task, run=context, capability=CapabilityKind.FS_READ, path=resolved
        )
        now = self._now()
        decision = decide(live.state, self._grants_for(live), asked, rules=rules, now=now)
        match decision:
            case Allow() as allow:
                stored = self._record_allowed(live, run, resolved, allow, operation, now)
                return allow, stored, rules, resolved
            case Deny(reason=refusal):
                self._audit.append(
                    self._file_entry(
                        task, run, operation, resolved, "refused", None, False, refusal.kind
                    )
                )
                raise _Refuse(_reason_of_refusal(refusal), describe(refusal))
            case NeedsPrompt():
                self._audit.append(
                    self._file_entry(
                        task, run, operation, resolved, "refused", None, False, "not_granted"
                    )
                )
                raise _Refuse("not_granted", "no grant covers that: request access first")
            case _:
                assert_never(decision)

    def _audit_bound_read(
        self, task: TaskId, run: RunId, operation: Literal["read_file", "list_dir"], text: str
    ) -> None:
        try:
            self._audit.append(
                FileAccess(
                    at=self._now(),
                    task=task,
                    run=run,
                    operation=operation,
                    path=cut(text, 4096),
                    outcome="refused",
                    grant=None,
                    consumed=False,
                    reason="bound_read",
                )
            )
        except AuditError:
            _log.error("a refused bound read could not be audited")

    def _file_entry(
        self,
        task: TaskId,
        run: RunId,
        operation: Literal["read_file", "list_dir"],
        resolved: ResolvedPath,
        outcome: Literal["allowed", "refused"],
        grant: GrantId | None,
        consumed: bool,
        reason: str | None,
    ) -> FileAccess:
        return FileAccess(
            at=self._now(),
            task=task,
            run=run,
            operation=operation,
            path=cut(resolved.text, 4096),
            outcome=outcome,
            grant=grant,
            consumed=consumed,
            reason=None if reason is None else cut(reason),
        )

    def _record_allowed(
        self,
        live: _Live,
        run: RunId,
        resolved: ResolvedPath,
        allow: Allow,
        operation: Literal["read_file", "list_dir"],
        now: datetime,
    ) -> StoredPath:
        """Persist what an `Allow` implies before anything is opened (S16): the consumption of a
        once grant, the task's taint and the audit entry. Returns the path to open."""
        grant = next((g for g in self._grants_for(live) if g.id == allow.grant), None)
        if grant is None or not isinstance(grant.capability, FsRead | FsWrite):
            raise _Refuse("not_granted", "no grant covers that: request access first")
        stored = grant.capability.path
        spent: OnceGrant | None = None
        if allow.consumes:
            if not isinstance(grant, OnceGrant):
                raise _Refuse("not_granted", "no grant covers that: request access first")
            spent = grant.consume(run)
        taint = TaskState(task=live.state.task, taint=allow.task_taint)
        with self._atomic() as entries:
            if spent is not None:
                self._store.replace_grant(spent)  # the record says by which run it was used up
                self._store.revoke_grant(spent.id, now)  # and it is over: nothing is left to revoke
            if allow.task_taint != live.state.taint:
                self._store.set_taint(live.state.task, allow.task_taint)
            entries.append(
                self._file_entry(
                    live.state.task,
                    run,
                    operation,
                    resolved,
                    "allowed",
                    grant.id,
                    spent is not None,
                    None,
                )
            )
        if spent is not None:
            live.grants.remove(grant)  # a used-up grant is not held: not counted, not revoked
        live.state = taint
        return stored

    # --- sandbox runs --------------------------------------------------------------------------

    async def _run_in_sandbox(self, owner: Owner, request: RunInSandbox) -> ResponseBody:
        live = self._owned(owner, request.task)
        flow = asyncio.ensure_future(self._run_flow(owner, request))
        live.running.add(flow)
        flow.add_done_callback(live.running.discard)
        try:
            return await flow
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling() > 0:
                raise  # this request itself is being cancelled: the connection is closing
            if request.run in self._stopped_for_undo:
                return Refused(
                    kind="refused",
                    reason="busy",
                    message="the run was stopped because the user undid a change to its files",
                )
            return Refused(
                kind="refused", reason="unknown_task", message="the task ended during the run"
            )
        finally:
            self._stopped_for_undo.discard(request.run)  # whether or not the stop got there

    async def _run_flow(self, owner: Owner, request: RunInSandbox) -> ResponseBody:
        """A run, from the checks to the result. Once the task is known every refusal before the
        run is authorised is recorded as a `sandbox_run` entry with outcome `refused`: a swapped
        grant that is refused is exactly what the log is for."""
        live = self._owned(owner, request.task)  # an unknown task is not a task to record against
        authorised = [False]
        try:
            return await self._run_checked(owner, request, live, authorised)
        except asyncio.CancelledError:
            if not authorised[0]:
                self._audit_refused_run(request, "cancelled")
            raise
        except (_Refuse, PathError, FsTimeoutError, InvalidRunError, InvalidValueError) as error:
            if not authorised[0]:  # after that, the result entry says how it ended
                self._audit_refused_run(request, _why(error))
            raise

    async def _run_checked(
        self, owner: Owner, request: RunInSandbox, live: _Live, authorised: list[bool]
    ) -> ResponseBody:
        config = self._config
        variables, allowlist = sandbox_environment(
            [(pair.name, pair.value) for pair in request.env], path=config.sandbox_path
        )
        # Reserved before the first await: requests that arrive together cannot all pass these
        # checks (a run ID is used once, a task has so many runs).
        if request.run in live.runs or request.run in live.pending_runs:
            raise _Refuse("invalid_request", "that run ID was already used", "run_id_reused")
        if len(live.runs) + len(live.pending_runs) >= config.max_runs_per_task:
            raise _Refuse("exhausted", "the task has used all the runs it may", "run_cap")
        if self._slots.locked():
            raise _Refuse("busy", "too many runs are in progress", "run_slots")
        live.pending_runs.add(request.run)
        try:
            return await self._run_reserved(owner, request, variables, allowlist, authorised)
        finally:
            live.pending_runs.discard(request.run)

    async def _run_reserved(
        self,
        owner: Owner,
        request: RunInSandbox,
        variables: tuple[EnvVar, ...],
        allowlist: frozenset[EnvName],
        authorised: list[bool],
    ) -> ResponseBody:
        async with self._slots:
            await self._require_limits(request)
            rules = await self._rules()
            live = self._owned(owner, request.task)
            context = self._context(live, request.run, request.origin)
            connected = self._inputs_of(live, context)
            payload = self._payload_of(live, request, context, connected)
            grants = self._grants_for(live)
            now = self._now()
            selection = select_grants(live.state, context, grants, rules=rules, now=now)
            self._tell_of_unapplied(live, context, grants, selection, now)
            mounts = disjoint_mounts(
                [
                    Mount(
                        grant.id,
                        grant.capability.path,
                        writable=isinstance(grant.capability, FsWrite),
                    )
                    for grant in selection.applicable
                    if isinstance(grant.capability, FsRead | FsWrite)
                ]
            )
            network = any(isinstance(grant.capability, NetFull) for grant in selection.applicable)
            if network and any(
                isinstance(grant.capability, FsRead | FsWrite) for grant in selection.applicable
            ):
                # I12: the taint rule keeps these apart long before here; this is the last
                # gate, and it holds whatever composed the selection (S20 handlers, S25).
                raise _Refuse(
                    "denied",
                    "a run with the network cannot also be given files",
                    "net_with_files",
                )
            if network and connected:
                # D29 (11): a run that holds the network mounts no file and no input.
                raise _Refuse("denied", NET_WITH_INPUTS_TEXT, "net_with_inputs")
            sources = self._input_sources(connected)
            write_paths = tuple(mount.path for mount in mounts if mount.writable)
            if len(write_paths) > MAX_TARGETS:
                raise InvalidRunError(
                    f"a run may write at most {MAX_TARGETS} places: revoke some write access"
                )
            if write_paths:
                await self._wait_for_runs_on(write_paths)
            if write_paths and _overlaps(write_paths, self._undo_active):
                raise _Refuse(
                    "busy",
                    "an undo of those files is in progress: try again in a moment",
                    "undo_in_progress",
                )
            if write_paths and any(
                _overlaps(write_paths, other.paths) for other in self._write_runs.values()
            ):  # one came in while this waited: no more waiting, this one is refused
                raise _Refuse(
                    "busy",
                    "another run is writing those files right now: try again in a moment",
                    "write_run_in_progress",
                )
            if write_paths:  # seen by an undo of the same places, which stops this run (H10)
                current = asyncio.current_task()
                if current is not None:
                    self._write_runs[request.run] = _WriteRun(write_paths, current)
            try:
                return await self._run_with_paths(
                    owner,
                    request,
                    live,
                    context,
                    selection,
                    mounts,
                    rules,
                    variables,
                    allowlist,
                    authorised,
                    write_paths,
                    network,
                    payload,
                    sources,
                )
            finally:
                self._write_runs.pop(request.run, None)

    async def _run_with_paths(
        self,
        owner: Owner,
        request: RunInSandbox,
        live: _Live,
        context: RunContext,
        selection: GrantSelection,
        mounts: Sequence[Mount],
        rules: DenyRules,
        variables: tuple[EnvVar, ...],
        allowlist: frozenset[EnvName],
        authorised: list[bool],
        write_paths: tuple[StoredPath, ...],
        network: bool,
        payload: str | None,
        sources: tuple[_InputSource, ...],
    ) -> ResponseBody:
        paths: _RunPaths = await self._fs.call(
            partial(
                self._open_run_paths,
                live.state.task,
                live.workspace,
                tuple(mounts),
                rules,
                sources,
            ),
            discard=_close_paths,
        )
        planned: _Planned | None = None
        try:
            if write_paths:
                # I13: nothing that can write starts before its snapshot is recorded (below,
                # in the transaction that authorises the run) or the user accepted no undo.
                planned = await self._snapshot_for_run(owner, request, live, mounts, paths)
            policy, limits = self._policy(
                request, paths, mounts, variables, allowlist, network, payload
            )
            self._authorise_run(
                request, live, context, selection, mounts, rules, planned, paths.input_ids
            )
            authorised[0] = True
        except BaseException:
            paths.close()
            if planned is not None:
                self._forget_unrecorded(planned.record)
            raise
        return await self._run_authorised(request, policy, limits, paths)

    async def _require_limits(self, request: RunInSandbox) -> None:
        """Refuse a run on a host that cannot enforce the limits the target requires (#74)."""
        if not self._config.require_scope_limits:
            return
        try:
            async with asyncio.timeout(_PROBE_WAIT.total_seconds()):
                plan = await self._sandbox.limits_plan()
        except TimeoutError:
            raise _Refuse(
                "timeout", "the host's limits could not be checked in time", "limits_probe_timeout"
            ) from None
        missing = [
            kind for kind in plan.unenforced if kind in (LimitKind.PIDS, LimitKind.MEMORY_TOTAL)
        ]
        if missing:
            raise _Refuse(
                "unavailable",
                "this host cannot enforce the sandbox's process and memory limits",
                "limits_unenforced",
            )

    def _audit_refused_run(self, request: RunInSandbox, reason: str) -> None:
        """Record that a run was refused before it was authorised. The refusal stands, and is
        answered, if the entry cannot be written."""
        try:
            self._audit.append(
                SandboxRun(
                    at=self._now(),
                    task=request.task,
                    run=request.run,
                    outcome="refused",
                    reason=cut(reason),
                    program=cut(request.command[0]),
                    arguments=len(request.command) - 1,
                    env_names=tuple(pair.name for pair in request.env),
                    mounted=(),
                    consumed=(),
                    wall_seconds=request.wall_seconds,
                    require_landlock=self._config.require_landlock,
                )
            )
        except AuditError:
            _log.error("a refused run could not be audited")

    def _open_run_paths(
        self,
        task: TaskId,
        identity: FsIdentity,
        mounts: tuple[Mount, ...],
        rules: DenyRules,
        sources: tuple[_InputSource, ...] = (),
    ) -> _RunPaths:
        """Open the workspace and every granted path by identity, with no symlink followed.
        Any failure closes what was opened and refuses the run (the user is asked again)."""
        opened: list[OpenedPath] = []
        try:
            workspace = self._workspaces.open_workspace(task, identity)
            opened.append(workspace)
            self._require_room(workspace)
            retained: list[OpenedPath] = []
            for source in sources:
                try:
                    # Read-only below (`InputMount`): never a write into another task's workspace.
                    retained.append(self._workspaces.open_workspace(source.task, source.identity))
                except (WorkspaceError, PathError):
                    raise _Refuse("not_found", INPUTS_GONE_TEXT, "input_gone") from None
                opened.append(retained[-1])
            granted: list[OpenedPath] = []
            for mount in mounts:
                try:
                    granted.append(open_granted(mount.path, rules=rules))
                except PathError as error:
                    # Which grant, by its ID (the broker's own, not a path the model can read
                    # back), so the user can be told and asked again (#86).
                    raise _Refuse(
                        _reason_of_fault(error.fault),
                        f"the access granted as {mount.grant} can no longer be used: "
                        f"{describe_fault(error.fault)}",
                        error.fault.value,
                    ) from None
                opened.append(granted[-1])
        except BaseException:
            for each in opened:
                each.close()
            raise
        return _RunPaths(
            workspace=workspace,
            mounts=tuple(granted),
            inputs=tuple(retained),
            input_ids=tuple(source.connection for source in sources),
        )

    def _require_room(self, workspace: OpenedPath) -> None:
        """Refuse a run while the task's workspace holds more than it may (#74's disk box, D28):
        code can write up to 64 MiB a file, a thousand runs, and nothing else bounded the total.
        The check is before a run, so one run can pass the budget by what it writes in its wall
        time (the next is refused), and it counts disk use (`st_blocks`), never following a link."""
        config = self._config
        try:
            usage = measure(
                workspace.fd,
                max_bytes=config.workspace_max_bytes,
                max_files=config.workspace_max_files,
                deadline=time.monotonic() + config.fs_timeout.total_seconds(),
            )
        except SnapshotError:
            raise _Refuse(
                "unavailable", "the task's workspace could not be measured", "workspace_unmeasured"
            ) from None
        if usage.over:
            raise _Refuse(
                "workspace_full",
                "the task's workspace is full: remove files from it or start a new task",
                "workspace_full",
            )

    def _policy(
        self,
        request: RunInSandbox,
        paths: _RunPaths,
        mounts: Sequence[Mount],
        variables: tuple[EnvVar, ...],
        allowlist: frozenset[EnvName],
        network: bool,
        payload: str | None,
    ) -> tuple[SandboxPolicy, SandboxLimits]:
        limits = dataclasses.replace(
            self._config.limits,
            wall_time=timedelta(seconds=request.wall_seconds),
            cpu_time=timedelta(seconds=request.cpu_seconds),
            max_output_bytes=ByteCount(request.max_output_bytes),
        )
        try:
            policy = SandboxPolicy(
                command=request.command,
                workspace=paths.workspace,
                runtime=self._config.runtime,
                limits=limits,
                grants=tuple(
                    GrantMount(
                        source=opened,
                        target=MountPath(mount.path.path),
                        access=GrantAccess.WRITE if mount.writable else GrantAccess.READ,
                    )
                    for mount, opened in zip(mounts, paths.mounts, strict=True)
                ),
                env=variables,
                env_allowlist=allowlist,
                require_landlock=self._config.require_landlock,
                payload=None if payload is None else payload.encode("utf-8"),
                network=network,
                inputs=tuple(
                    InputMount(source=opened, connection=connection)
                    for opened, connection in zip(paths.inputs, paths.input_ids, strict=True)
                ),
            )
            policy.check_descriptors()
        except InvalidValueError:  # InvalidPolicyError is one
            raise _Refuse(
                "invalid_request", "the sandbox policy was refused", "policy_refused"
            ) from None
        return policy, limits

    def _authorise_run(
        self,
        request: RunInSandbox,
        live: _Live,
        context: RunContext,
        selection: GrantSelection,
        mounts: Sequence[Mount],
        rules: DenyRules,
        planned: _Planned | None,
        inputs: tuple[ConnectionId, ...] = (),
    ) -> None:
        """Record that the run is authorised, before it starts: the once grants it uses are
        consumed, the task's taint is raised to what the applied grants imply, the snapshot of
        its writable paths is recorded (I13) and the audit entries are written, in one
        transaction (S16: persist before acting)."""
        if self._live.get(live.state.task) is not live:
            raise _Refuse("unknown_task", "the task ended")
        # Defence in depth, not observable on its own: the reservation made at the start already
        # keeps a second run with this ID, and a run past the cap, from getting here. Re-checked
        # where the run is recorded so that this function is right whatever its caller did.
        if request.run in live.runs:
            raise _Refuse("invalid_request", "that run ID was already used", "run_id_reused")
        if len(live.runs) >= self._config.max_runs_per_task:
            raise _Refuse("exhausted", "the task has used all the runs it may", "run_cap")
        now = self._now()
        again = select_grants(live.state, context, self._grants_for(live), rules=rules, now=now)
        if [g.id for g in again.applicable] != [g.id for g in selection.applicable] or (
            again.task_taint != selection.task_taint
        ):
            raise _Refuse(
                "busy",
                "the grants changed while the run was being set up: try again",
                "grants_changed",
            )
        once = [grant for grant in selection.applicable if isinstance(grant, OnceGrant)]
        spent = [grant.consume(request.run) for grant in once]
        with self._atomic() as entries:
            for grant in spent:
                self._store.replace_grant(grant)
                self._store.revoke_grant(grant.id, now)
            if selection.task_taint != live.state.taint:
                self._store.set_taint(live.state.task, selection.task_taint)
            if planned is not None:
                snapshot = planned.record
                self._store.insert_snapshot(snapshot)
                for index, _backend, fault in planned.fallbacks:
                    entries.append(
                        SnapshotFallback(
                            at=now,
                            snapshot=snapshot.id,
                            index=index,
                            backend="btrfs",
                            reason=fault.value,
                        )
                    )
                if snapshot.no_undo:
                    entries.append(
                        NoUndoAccepted(
                            at=now,
                            snapshot=snapshot.id,
                            task=snapshot.task,
                            run=request.run,
                            paths=_texts(snapshot),
                            cause="user accepted",
                        )
                    )
                else:
                    entries.append(_snapshot_entry(snapshot, now))
            entries.append(
                SandboxRun(
                    at=now,
                    task=live.state.task,
                    run=request.run,
                    outcome="authorised",
                    reason=None,
                    program=cut(request.command[0]),
                    arguments=len(request.command) - 1,
                    env_names=tuple(pair.name for pair in request.env),
                    mounted=_ids(mount.grant for mount in mounts),
                    consumed=_ids(grant.id for grant in spent),
                    wall_seconds=request.wall_seconds,
                    require_landlock=self._config.require_landlock,
                    network=any(
                        isinstance(grant.capability, NetFull) for grant in selection.applicable
                    ),
                    inputs=inputs,
                )
            )
        if planned is not None:
            self._inflight.discard(planned.record.id)
        live.runs.add(request.run)
        for old in once:
            live.grants.remove(old)  # used up by this run
        live.state = TaskState(task=live.state.task, taint=selection.task_taint)

    async def _run_authorised(
        self,
        request: RunInSandbox,
        policy: SandboxPolicy,
        limits: SandboxLimits,
        paths: _RunPaths,
    ) -> ResponseBody:
        outcome: Literal["completed", "failed", "cancelled"] = "cancelled"
        reason: str | None = None
        result: SandboxResult | None = None
        deadline = limits.wall_time + self._config.run_grace
        try:
            async with asyncio.timeout(deadline.total_seconds()):
                result = await self._sandbox.run(policy)
            outcome = "completed"
        except TimeoutError:
            outcome, reason = "failed", "timeout"
            raise _Refuse("timeout", "the sandbox did not finish in time") from None
        except (SandboxUnavailable, SandboxUnsupported):
            outcome, reason = "failed", "unavailable"
            raise _Refuse("unavailable", "this host cannot run the sandbox safely") from None
        except SandboxNetworkError:
            outcome, reason = "failed", "network_unavailable"
            raise _Refuse(
                "unavailable",
                "the sandbox's network could not be set up; the program did not run",
                "network_unavailable",
            ) from None
        except SandboxLaunchError:
            outcome, reason = "failed", "launch_failed"
            raise _Refuse("failed", "the sandbox could not be set up") from None
        except SandboxTeardownError:
            outcome, reason = "failed", "teardown_failed"
            _log.error("a sandbox could not be stopped")
            raise _Refuse("failed", "the sandbox could not be stopped") from None
        except InvalidPolicyError:
            outcome, reason = "failed", "policy_refused"
            raise _Refuse("invalid_request", "the sandbox policy was refused") from None
        finally:
            paths.close()
            self._audit_result(request, outcome, reason, result)
        return RunResult(
            kind="run_result",
            termination=_termination(result.termination),
            exit_code=result.exit_code,
            stdout=_encode(result.stdout),
            stderr=_encode(result.stderr),
            stdout_truncated=result.stdout_truncated,
            stderr_truncated=result.stderr_truncated,
            wall_milliseconds=int(result.wall_time / timedelta(milliseconds=1)),
            unenforced=tuple(_limit(kind) for kind in result.limits.unenforced),
            landlock=_landlock(result.hardening.landlock),
            mounted_grants=len(policy.grants),
            network=policy.network,
        )

    def _audit_result(
        self,
        request: RunInSandbox,
        outcome: Literal["completed", "failed", "cancelled"],
        reason: str | None,
        result: SandboxResult | None,
    ) -> None:
        """The second entry of a run. Its failure is logged: the run has happened either way."""
        try:
            self._audit.append(
                SandboxRunResult(
                    at=self._now(),
                    task=request.task,
                    run=request.run,
                    outcome=outcome,
                    reason=reason,
                    termination=None if result is None else _termination(result.termination),
                    exit_code=None if result is None else result.exit_code,
                    wall_milliseconds=None
                    if result is None
                    else int(result.wall_time / timedelta(milliseconds=1)),
                    unenforced=()
                    if result is None
                    else tuple(_limit(kind) for kind in result.limits.unenforced),
                    landlock=None if result is None else _landlock(result.hardening.landlock),
                )
            )
        except AuditError:
            _log.error("the result of a sandbox run could not be audited")

    # --- snapshots and undo (S21, D28) ---------------------------------------------------------

    async def _snapshot_for_run(
        self,
        owner: Owner,
        request: RunInSandbox,
        live: _Live,
        mounts: Sequence[Mount],
        paths: _RunPaths,
    ) -> _Planned:
        """The snapshot of the writable paths of a run (I13), taken and not yet recorded: the
        record is made in the transaction that authorises the run. If nothing can be saved (a cap,
        no backend, the store full of what must be kept), the user is asked, in a trusted prompt,
        whether this one run may go ahead with no undo; a no, no answer or a prompt that fails
        refuses the run."""
        writable = [
            (mount.path, opened)
            for mount, opened in zip(mounts, paths.mounts, strict=True)
            if mount.writable
        ]
        snapshot = SnapshotId.new()
        self._inflight.add(snapshot)
        try:
            try:
                await self._make_room(
                    live.state.task, SnapshotKind.RUN, [path for path, _ in writable]
                )
                taken = await self._fs.call(
                    partial(self._snapshots.take, snapshot, writable),
                    deadline=self._config.snapshots.timeout + SNAPSHOT_SLACK,
                )
            except (SnapshotError, FsTimeoutError) as error:
                fault = error.fault if isinstance(error, SnapshotError) else SnapshotFault.TIMEOUT
                self._audit_snapshot_refused(request, [path for path, _ in writable], fault.value)
                answer = await self._ask_no_undo(
                    owner,
                    live,
                    request.run,
                    [path for path, _ in writable],
                    fault,
                    "run",
                    live.state.task,
                )
                if answer is not True:
                    raise _Refuse(
                        "no_undo",
                        "the run could change files and a copy for undo could not be saved "
                        f"({describe_snapshot_fault(fault)}); "
                        + (
                            "too many questions were asked just now, so the user was not asked"
                            if answer == "rate_limited"
                            else "the user did not allow running without undo"
                        ),
                        "no_snapshot_" + fault.value,
                    ) from None
                return _Planned(
                    SnapshotRecord(
                        id=snapshot,
                        kind=SnapshotKind.RUN,
                        task=live.state.task,
                        run=request.run,
                        taken_at=self._now(),
                        targets=tuple(
                            SnapshotTarget(path=p, backend=BackendKind.NOOP) for p, _ in writable
                        ),
                        no_undo=True,
                    ),
                    (),
                )
            return _Planned(
                SnapshotRecord(
                    id=snapshot,
                    kind=SnapshotKind.RUN,
                    task=live.state.task,
                    run=request.run,
                    taken_at=self._now(),
                    targets=taken.targets,
                ),
                taken.fallbacks,
            )
        except BaseException:
            self._inflight.discard(snapshot)  # on success `_authorise_run` or the discard does
            raise

    def _audit_snapshot_refused(
        self, request: RunInSandbox, paths: Sequence[StoredPath], reason: str
    ) -> None:
        try:
            self._audit.append(
                SnapshotRefused(
                    at=self._now(),
                    task=request.task,
                    run=request.run,
                    paths=tuple(cut(path.path, 4096) for path in paths[:MAX_AUDITED_IDS]),
                    reason=cut(reason),
                )
            )
        except AuditError:
            _log.error("a refused snapshot could not be audited")

    async def _ask_no_undo(
        self,
        owner: Owner,
        live: _Live | None,
        run: RunId,
        paths: Sequence[StoredPath],
        fault: SnapshotFault,
        purpose: Literal["run", "undo"],
        task: TaskId,
    ) -> bool | Literal["rate_limited"]:
        """Ask the user whether this run (or this undo) may go ahead with no undo. Per run: the
        answer is not kept, and the same limits as any prompt apply (I5): `"rate_limited"` says the
        user was not asked because they had been asked too much."""
        now = self._monotonic()
        budget = self._owner_budget(owner)
        if (live is not None and self._rate_limited(live) is not None) or budget.exhausted(now):
            return "rate_limited"
        if live is not None:
            self._count_prompt(live)
        else:
            budget.count(now)
        prompt = GrantPrompt(
            task=task,
            run=run,
            no_undo=NoUndoSubject(paths=tuple(paths), cause=fault, purpose=purpose),
            scopes=frozenset({GrantScope.ONCE}),
            reason="",
        )
        answer = await self._ask(prompt, owner)
        return isinstance(answer, Allowed) and answer.scope is GrantScope.ONCE

    def _forget_unrecorded(self, snapshot: SnapshotRecord) -> None:
        """A snapshot was taken for a run that did not start: delete its copy (in the background,
        so that a refusal is answered at once). Nothing was recorded, so nothing refers to it."""
        self._inflight.discard(snapshot.id)
        if snapshot.no_undo:
            return
        task = asyncio.get_running_loop().create_task(
            self._delete_saved(snapshot, "discarded"), name=f"snapshot-discard-{snapshot.id}"
        )
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def _delete_saved(
        self,
        snapshot: SnapshotRecord,
        reason: Literal["age", "count", "size", "discarded", "orphan"],
    ) -> bool:
        """Delete what a snapshot saved, audit it, and forget the record if there is one."""
        outcome: Literal["deleted", "failed"] = "deleted"
        try:
            await self._fs.call(
                partial(self._snapshots.delete, snapshot), deadline=self._config.delete_timeout
            )
        except (SnapshotError, FsTimeoutError):
            outcome = "failed"
        try:
            with self._atomic() as entries:
                if outcome == "deleted":
                    self._store.delete_snapshot(snapshot.id)
                entries.append(
                    SnapshotDeleted(
                        at=self._now(), snapshot=snapshot.id, reason=reason, outcome=outcome
                    )
                )
        except (AuditError, StoreError):
            _log.error("a deleted snapshot could not be recorded")
            return False
        return outcome == "deleted"

    def _model_undo_fits(self, size: int, *, taken_now: int = 0) -> bool:
        """Whether the broker-wide pin pool (D28, M1) can hold one more safety copy for a model
        undo: the pinned copies of every task plus this one (`size` before it is taken, or the
        actual `taken_now`, which is not in the store yet) within the pool's bytes and count.
        Pins are outside every task's share, so they never cost a run its room. When it does not
        fit, the model's undo is refused and the user's list, which never pins, still works."""
        settings = self._config.snapshots
        held = [
            each.record.saved_bytes
            for each in self._store.oldest_snapshots(MAX_LIST)
            if _pinned(each)
        ]
        return (
            sum(held) + (taken_now or size) <= settings.pin_pool_bytes
            and len(held) + 1 <= settings.pin_pool_snapshots
        )

    @staticmethod
    def _anchors(stored: Sequence[StoredSnapshot]) -> set[SnapshotId]:
        """The snapshots that make a task's undo possible and are never evicted to make room (D28,
        J1, K2): for each task, per place, its oldest not-undone run (the state before the task
        first touched it), its newest not-undone run (what `undo_last_change` needs), and, per
        place, its newest not-undone safety snapshot of the user's undos (the user's latest edits
        from before an undo; an older one may go under pressure), and **every** not-undone safety
        snapshot made for the model's undo (pinned, D28 L1: the model cannot make the user lose
        edits by churning). Only the age sweep removes an anchor."""
        anchors: set[SnapshotId] = set()
        seen: set[tuple[TaskId, str]] = set()
        newest: dict[TaskId, SnapshotId] = {}
        newest_safety: dict[tuple[TaskId, str], SnapshotId] = {}
        for each in stored:  # oldest first
            record = each.record
            if each.undone:
                continue
            if record.kind is SnapshotKind.UNDO:
                if record.by_model:
                    anchors.add(record.id)  # pinned: the user may have no other way to its edits
                    continue
                for target in record.targets:
                    newest_safety[(record.task, target.path.path)] = record.id
                continue
            if each.superseded or record.no_undo:
                continue
            newest[record.task] = record.id
            for target in record.targets:
                if (record.task, target.path.path) not in seen:
                    seen.add((record.task, target.path.path))
                    anchors.add(record.id)
        anchors.update(newest.values())
        anchors.update(newest_safety.values())
        return anchors

    async def _make_room(
        self,
        task: TaskId,
        kind: SnapshotKind,
        paths: Sequence[StoredPath],
        *,
        pinned: bool = False,
    ) -> None:
        """Before a new snapshot of `kind` of `paths` for `task`: make room under the caps (D28, J1,
        K2). Each task has a share of the store (`SnapshotSettings.task_share_*`) so that one task
        cannot fill it for the others. In this order: (1) snapshots already undone or superseded,
        and any past retention, of any task; (2) while `task` is at its share, its own snapshots
        that are not anchors, oldest first, and if it is still at its share `STORE_FULL` for it
        alone; (3) while the store is full, any task's non-anchors, oldest first. An anchor, a
        snapshot being undone or taken is never deleted. If that is not enough
        `SnapshotError(STORE_FULL)`: the run then asks the user (the undo's safety copy: the chrome
        asks, the model is refused).

        What the new snapshot will take is taken to be what the task's last snapshot of the same
        places took (never more than `max_bytes`). The anchor the new one is about to replace (the
        task's newest run for a run, the newest safety copy of those places for an undo) is left out
        of the share, but is not deleted here: if this snapshot fails and the user accepts no undo,
        the previous run's undo must still be there. So the share is overshot by at most one."""
        settings = self._config.snapshots
        async with self._sweep_lock:
            stored = self._store.oldest_snapshots(MAX_LIST)
            now = self._now()
            keep = self._inflight | self._protected
            anchors = self._anchors(stored)
            where = {path.path for path in paths}
            replaced = self._replaced_by(task, kind, where, stored, anchors)
            # What is being undone is not the share's to count either (L4): it is one more anchor
            # only because it is held for the undo.
            held_out = replaced | self._protected
            incoming = settings.max_bytes
            for each in reversed(stored):
                record = each.record
                if record.task == task and {t.path.path for t in record.targets} == where:
                    if record.saved_bytes > 0:
                        incoming = min(settings.max_bytes, record.saved_bytes)
                    break
            gone: set[SnapshotId] = set()

            def left() -> list[StoredSnapshot]:
                return [each for each in stored if each.record.id not in gone]

            def at_share() -> bool:
                mine = [
                    each.record
                    for each in left()
                    if each.record.task == task
                    and each.record.id not in held_out
                    and not _pinned(each)  # the pin pool's, never the task's share (M1)
                ]
                if pinned:
                    return False  # a pinned copy is the pool's: checked by `_model_undo_fits`
                return (
                    len(mine) >= settings.task_share_snapshots
                    or sum(r.saved_bytes for r in mine) + incoming > settings.task_share_bytes
                )

            def full() -> bool:
                every = [each.record for each in left()]
                return (
                    len(every) >= settings.max_snapshots
                    or sum(r.saved_bytes for r in every) + settings.max_bytes
                    > settings.store_max_bytes
                )

            async def evict(candidates: list[StoredSnapshot], while_: Callable[[], bool]) -> None:
                for each in candidates:
                    if not while_():
                        return
                    record = each.record
                    if record.id in keep or record.id in gone:
                        continue
                    reason: Literal["count", "size"] = (
                        "count" if len(left()) >= settings.max_snapshots else "size"
                    )
                    if await self._delete_saved(record, reason):
                        gone.add(record.id)

            if not (at_share() or full()):
                return
            spent = [
                each
                for each in stored
                if each.undone
                or each.superseded
                or now - each.record.taken_at >= settings.retention
            ]
            await evict(spent, lambda: at_share() or full())
            await evict(
                [
                    each
                    for each in left()
                    if each.record.task == task and each.record.id not in anchors
                ],
                at_share,
            )
            if at_share():
                raise SnapshotError(SnapshotFault.STORE_FULL)  # this task's, and only its
            await evict([each for each in left() if each.record.id not in anchors], full)
            if full():
                raise SnapshotError(SnapshotFault.STORE_FULL)

    @staticmethod
    def _replaced_by(
        task: TaskId,
        kind: SnapshotKind,
        where: set[str],
        stored: Sequence[StoredSnapshot],
        anchors: set[SnapshotId],
    ) -> set[SnapshotId]:
        """The anchors a new snapshot of `kind` of the places `where` is about to take the place of:
        the task's newest run (for a run), the newest safety copy of each of the places (for an
        undo)."""
        newest_run: SnapshotId | None = None
        newest_safety: dict[str, SnapshotId] = {}
        for each in stored:
            record = each.record
            if record.task != task or each.undone or record.id not in anchors:
                continue
            if record.kind is SnapshotKind.RUN:
                newest_run = record.id
            elif not record.by_model:
                for target in record.targets:
                    newest_safety[target.path.path] = record.id
        if kind is SnapshotKind.RUN:
            return set() if newest_run is None else {newest_run}
        return {newest_safety[path] for path in where if path in newest_safety}

    async def _sweep_snapshots(self, now: datetime) -> int:
        """Retention (D28): delete snapshots past `retention` (and undone or superseded ones past
        the store's size cap), and saved copies no record names. Returns how many were deleted.
        The count cap and the rest of the size cap are enforced when room is needed
        (`_make_room`), where the new snapshot's own task pays for it."""
        async with self._sweep_lock:  # the start's sweep, a requested one and `_make_room`
            return await self._sweep_snapshots_locked(now)

    async def _sweep_snapshots_locked(self, now: datetime) -> int:
        settings = self._config.snapshots
        stored = self._store.oldest_snapshots(MAX_LIST)
        total = sum(each.record.saved_bytes for each in stored)
        deleted = 0
        keep = self._inflight | self._protected
        for each in stored:
            record = each.record
            if record.id in keep:
                continue
            over_size = total > settings.store_max_bytes and (each.undone or each.superseded)
            if now - record.taken_at >= settings.retention:
                reason: Literal["age", "size"] = "age"
            elif over_size:
                reason = "size"
            else:
                continue
            if await self._delete_saved(record, reason):
                deleted += 1
                total -= record.saved_bytes
        for orphan in await self._fs.call(self._snapshots.stored_names):
            # Judged now, with no `await` between the judgement and the delete being submitted: a
            # snapshot being taken is in `_inflight` from before its copy exists until its record
            # is, and a record this version cannot read still owns its copy (it is a row).
            if (
                orphan in self._inflight
                or orphan in self._protected
                or self._store.has_snapshot_row(orphan)
            ):
                continue
            try:
                existed = await self._fs.call(
                    partial(self._snapshots.delete_all, orphan),
                    deadline=self._config.delete_timeout,
                )
            except (SnapshotError, FsTimeoutError):
                _log.warning("a saved copy nobody owns could not be deleted")
                continue
            if existed:
                try:
                    self._audit.append(
                        SnapshotDeleted(
                            at=self._now(), snapshot=orphan, reason="orphan", outcome="deleted"
                        )
                    )
                except AuditError:
                    _log.error("the deletion of a saved copy nobody owns could not be audited")
                deleted += 1
        return deleted

    def _list_snapshots(self, request: ListSnapshots) -> ResponseBody:
        infos: list[SnapshotInfo] = []
        live_runs = self._store.newer_run_snapshots(0)  # once, not for each row
        for each in self._store.recent_snapshots(request.limit):
            record = each.record
            blocked = each.undoable and (
                self._overtaken_by(
                    each, tuple(target.path for target in record.targets), newer=live_runs
                )
                is None
            )
            infos.append(
                SnapshotInfo(
                    snapshot=record.id,
                    kind=record.kind.value,
                    task=record.task,
                    taken_at=record.taken_at,
                    paths=tuple(target.path.path for target in record.targets),
                    undoable=each.undoable and not blocked,
                    undone=each.undone,
                    superseded=each.superseded,
                    blocked=blocked,
                )
            )
        return SnapshotList(kind="snapshot_list", snapshots=tuple(infos))

    async def _undo_last_change(self, owner: Owner, request: UndoLastChange) -> ResponseBody:
        """The model's undo: this task's newest write-enabled run that has not been undone, and
        only while the task still holds write access to every place it changed (the user may have
        revoked it, and a model must not touch what it was no longer given)."""
        live = self._owned(owner, request.task)
        found = self._store.latest_run_snapshot(live.state.task)
        if found is None:
            raise _Refuse("not_found", "this task has no change to undo", "nothing_to_undo")
        if not await self._model_may_undo(live, found.record):
            self._audit_undo(
                found.record,
                None,
                "model",
                "refused",
                "write_access_gone",
                tuple(target.path for target in found.record.targets),
            )
            raise _Refuse(
                "not_granted",
                "this task no longer has write access to what that run changed: ask the user to "
                "undo it from the undo list",
                "write_access_gone",
            )
        theirs = tuple(target.path for target in found.record.targets)
        for later in self._store.newer_safety_snapshots(found.seq):
            if not later.record.by_model and _overlaps(
                tuple(target.path for target in later.record.targets), theirs
            ):
                # The user undid something there since: this run's pre-state may hold what they
                # undid (D28, L2: the model's undo never restores a change the user undid).
                self._audit_undo(found.record, None, "model", "refused", "user_undid_since", theirs)
                raise _Refuse(
                    "not_undoable",
                    "the user has undone a change to those places since that run; "
                    "the user can undo it from the undo list",
                    "user_undid_since",
                )
        return await self._undo(owner, found, asked_by="model")

    async def _model_may_undo(self, live: _Live, record: SnapshotRecord) -> bool:
        rules = await self._rules()
        context = RunContext(run=RunId.new(), trigger=RunTrigger.MODEL, tool=None)
        selection = select_grants(
            live.state, context, self._grants_for(live), rules=rules, now=self._now()
        )
        granted = [
            grant.capability.path
            for grant in selection.applicable
            if isinstance(grant.capability, FsWrite)
        ]
        return all(any(_covers(root, target.path) for root in granted) for target in record.targets)

    async def _undo_snapshot(self, owner: Owner, request: UndoSnapshot) -> ResponseBody:
        """The user's undo, from the chrome's list."""
        found = self._store.snapshot(request.snapshot)
        if found is None:
            raise _Refuse(
                "not_found",
                "that change is no longer kept (it was undone and removed, or removed to make "
                "room or after its retention)",
                "no_such_snapshot",
            )
        return await self._undo(owner, found, asked_by="user")

    async def _undo(
        self, owner: Owner, stored: StoredSnapshot, *, asked_by: Literal["model", "user"]
    ) -> ResponseBody:
        """Put `stored` back. One undo at a time in the whole broker (a user's waits for a model's,
        a model's is refused while one runs). In order: refuse what cannot be undone; stop (the
        user) or refuse on (the model) a live run that writes the same places; open every target by
        its stored identity with the deny rules (a target that is gone, replaced or now protected
        refuses the whole undo, nothing done); snapshot what is there now (kind `undo`); restore
        through descriptors; mark the snapshot undone, and later runs on the same places superseded.
        A restore that fails part way is rolled back from that snapshot, and the answer says so.
        Never silently partial."""
        record = stored.record
        paths = tuple(target.path for target in record.targets)

        def refused(reason: str, kind: RefusalReason, message: str) -> _Refuse:
            self._audit_undo(record, None, asked_by, "refused", reason, paths)
            return _Refuse(kind, message, reason)

        if asked_by == "model":
            if self._undo_lock.locked():
                raise refused("busy", "busy", "another undo is in progress: try again in a moment")
            await self._undo_lock.acquire()
        else:
            try:
                await asyncio.wait_for(self._undo_lock.acquire(), UNDO_LOCK_WAIT.total_seconds())
            except TimeoutError:
                raise refused("busy", "busy", "another undo is in progress: try again") from None
        self._undo_active = paths
        self._protected.add(record.id)
        try:
            again = self._store.snapshot(record.id)  # what it is now, after the wait
            if again is None:
                raise refused("gone", "not_found", "that change is no longer kept")
            stored, record = again, again.record
            if record.no_undo:
                raise refused(
                    "no_undo",
                    "not_undoable",
                    "that run was done with no undo, at the user's request",
                )
            if stored.undone:
                raise refused("already_undone", "not_undoable", "that change was already undone")
            if stored.superseded:
                raise refused(
                    "superseded",
                    "not_undoable",
                    "a later undo already put back those places: undo that one instead",
                )
            overtaken = self._overtaken_by(stored, paths)
            if overtaken is None:
                raise refused(
                    "later_change_first",
                    "not_undoable",
                    "a later change to that folder must be undone first",
                )
            plan = self._plan_marks(record, overtaken)
            if plan is None:
                raise refused(
                    "too_many_marks",
                    "not_undoable",
                    "too many later changes overlap that folder: undo the later ones first",
                )
            in_the_way = [run for run in self._write_runs.values() if _overlaps(run.paths, paths)]
            if in_the_way and asked_by == "model":
                raise refused("run_in_progress", "busy", "a run is writing those files right now")
            await self._stop_runs(in_the_way)
            rules = await self._rules()
            opened: list[OpenedPath] = []
            try:
                opened = await self._fs.call(
                    partial(self._open_undo_targets, record, rules), discard=_close_all
                )
            except PathError as error:
                gone = error.fault in {
                    PathFault.MISSING,
                    PathFault.IDENTITY_MISMATCH,
                    PathFault.SYMLINK,
                }
                raise refused(
                    "target_" + error.fault.value,
                    "unsafe" if gone else "denied",
                    "a file or folder that was changed is not there any more, or is not the "
                    "same one: nothing was undone"
                    if gone
                    else "the broker may not open what was changed: nothing was undone",
                ) from None
            try:
                return await self._undo_opened(owner, stored, opened, asked_by, paths, plan)
            finally:
                for each in opened:
                    each.close()
        finally:
            self._undo_active = ()
            self._protected.discard(record.id)
            self._undo_lock.release()

    async def _stop_runs(self, runs: Sequence[_WriteRun]) -> None:
        """Stop the runs that write what is about to be restored (the broker's own stop path: the
        run's flow is cancelled, which ends its sandbox) and wait for them to be gone."""
        flows = [run.flow for run in runs if not run.flow.done()]
        for flow in flows:
            for run_id, each in list(self._write_runs.items()):
                if each.flow is flow:
                    self._stopped_for_undo.add(run_id)
            flow.cancel()
        if flows:
            await asyncio.wait(flows, timeout=UNDO_STOP_WAIT.total_seconds())
        if any(not flow.done() for flow in flows):
            raise _Refuse("busy", "a run writing those files would not stop", "run_would_not_stop")

    async def _wait_for_runs_on(self, paths: tuple[StoredPath, ...]) -> None:
        """A run that writes places another live run writes waits for it (D28, J7): two runs on the
        same folder would each snapshot what the other is changing. At most `write_run_wait`;
        the caller refuses the run if one is still there."""
        flows = [run.flow for run in self._write_runs.values() if _overlaps(paths, run.paths)]
        if flows:
            await asyncio.wait(flows, timeout=self._config.write_run_wait.total_seconds())

    def _open_undo_targets(self, record: SnapshotRecord, rules: DenyRules) -> list[OpenedPath]:
        opened: list[OpenedPath] = []
        try:
            for target in record.targets:
                opened.append(open_granted(target.path, rules=rules))
        except BaseException:
            for each in opened:
                each.close()
            raise
        return opened

    async def _undo_opened(
        self,
        owner: Owner,
        stored: StoredSnapshot,
        opened: list[OpenedPath],
        asked_by: Literal["model", "user"],
        paths: tuple[StoredPath, ...],
        plan: list[MarkChange],
    ) -> ResponseBody:
        record = stored.record
        task = record.task
        if not _writes_in_place() and any(each.kind is FileKind.REGULAR for each in opened):
            # Only Linux can write a granted file in place: say so before anything is done.
            self._audit_undo(record, None, asked_by, "refused", "unsupported_host", paths)
            raise _Refuse(
                "unavailable",
                "this host cannot put a single file back in place",
                "unsupported_host",
            )
        safety = SnapshotId.new()
        self._inflight.add(safety)
        self._protected.add(safety)
        before: SnapshotRecord | None = None
        try:
            try:
                if asked_by == "model" and not self._model_undo_fits(record.saved_bytes):
                    self._audit_undo(record, None, asked_by, "refused", "pin_pool", paths)
                    raise _Refuse(
                        "unavailable",
                        "the user's later edits could not be kept safe for another undo of "
                        "this size: ask the user to undo it from the undo list",
                        "pin_pool",
                    )
                await self._make_room(task, SnapshotKind.UNDO, paths, pinned=asked_by == "model")
                taken = await self._fs.call(
                    partial(
                        self._snapshots.take,
                        safety,
                        [
                            (target.path, each)
                            for target, each in zip(record.targets, opened, strict=True)
                        ],
                    ),
                    deadline=self._config.snapshots.timeout + SNAPSHOT_SLACK,
                )
            except (SnapshotError, FsTimeoutError) as error:
                fault = error.fault if isinstance(error, SnapshotError) else SnapshotFault.TIMEOUT
                self._audit_undo(record, None, asked_by, "refused", "safety_" + fault.value, paths)
                if asked_by == "model":
                    raise _Refuse(
                        "unavailable",
                        "what is there now could not be saved first "
                        f"({describe_snapshot_fault(fault)}), so nothing was undone: ask the user "
                        "to undo it from the undo list, which asks them first",
                        "safety_" + fault.value,
                    ) from None
                answer = await self._ask_no_undo(
                    owner, None, RunId.new(), paths, fault, "undo", task
                )
                if answer is not True:
                    raise _Refuse(
                        "unavailable",
                        "what is there now could not be saved first "
                        f"({describe_snapshot_fault(fault)}), and "
                        + (
                            "the user was not asked just now"
                            if answer == "rate_limited"
                            else "the user did not allow undoing without being able to undo it"
                        )
                        + ": nothing was undone",
                        "safety_" + fault.value,
                    ) from None
            else:
                before = SnapshotRecord(
                    id=safety,
                    kind=SnapshotKind.UNDO,
                    task=task,
                    run=None,
                    taken_at=self._now(),
                    targets=taken.targets,
                    undoes=record.id,
                    by_model=asked_by == "model",
                )
                if asked_by == "model" and not self._model_undo_fits(
                    before.saved_bytes, taken_now=before.saved_bytes
                ):
                    # It grew past what was estimated: not kept, nothing was changed yet.
                    await self._delete_saved(before, "discarded")
                    self._audit_undo(record, None, asked_by, "refused", "pin_pool", paths)
                    raise _Refuse(
                        "unavailable",
                        "the user's later edits could not be kept safe for another undo of "
                        "this size: ask the user to undo it from the undo list",
                        "pin_pool",
                    )
                with self._atomic() as entries:
                    self._store.insert_snapshot(before)
                    entries.append(_snapshot_entry(before, before.taken_at))
        finally:
            self._inflight.discard(safety)
            self._protected.discard(safety)  # only while the undo runs: after it, anchor or age
        try:
            restored = await self._restore(record, opened)
        except (SnapshotError, FsTimeoutError) as error:
            fault = error.fault if isinstance(error, SnapshotError) else SnapshotFault.TIMEOUT
            # The abandoned restore thread ends by its own deadline, a little before the worker's
            # (`SNAPSHOT_SLACK`), so the rollback does not run beside it.
            rolled = before is not None and await self._roll_back(before, opened)
            self._audit_undo(
                record,
                None if before is None else safety,
                asked_by,
                "failed",
                f"{fault.value}; {'rolled back' if rolled else 'not rolled back'}",
                paths,
            )
            raise _Refuse(
                "failed",
                f"the undo did not finish ({describe_snapshot_fault(fault)}); "
                + (
                    "what was there before it was put back"
                    if rolled
                    else "some files may be partly restored"
                    + (": the copy taken just before is in the undo list" if before else "")
                ),
                "restore_" + fault.value,
            ) from None
        written = sum(item.written for item in restored)
        removed = sum(item.removed for item in restored)
        skipped = sum(item.skipped for item in restored)
        try:
            self._record_undone(stored, before, asked_by, paths, written, removed, plan)
        except (AuditError, StoreError):
            _log.error("an undo was done but could not be recorded")
            raise _Refuse(
                "unavailable",
                "the files were put back, but the broker could not record it",
                "undo_unrecorded",
            ) from None
        return UndoResult(
            kind="undo_result",
            snapshot=record.id,
            safety=None if before is None else before.id,
            paths=len(record.targets),
            written=written,
            removed=removed,
            skipped=skipped,
            superseded=sum(1 for c in plan if c.what == "superseded" and c.on and not c.was_on),
        )

    async def _restore(
        self, record: SnapshotRecord, opened: Sequence[OpenedPath]
    ) -> list[RestoreStats]:
        return await self._fs.call(
            partial(self._snapshots.restore, record, opened),
            deadline=self._config.snapshots.timeout + SNAPSHOT_SLACK,
        )

    def _plan_marks(
        self, record: SnapshotRecord, overtaken: list[SnapshotId]
    ) -> list[MarkChange] | None:
        """The net change to the marks an undo of `record` will make, worked out before any file is
        touched (D28, L2, L5): `record` undone, `overtaken` superseded by it, and, if `record` is
        itself a safety snapshot, the inverse of what the undo it was made for changed. Only net
        changes are kept (a mark set and then cleared is not a change), so redo/undo cycles do not
        grow the list. `None` if there would be more than `MAX_NET_MARKS`: the undo is then refused
        rather than ending in a record that cannot be written."""
        undone_marks = self._store.marks_of(record.id) if record.kind is SnapshotKind.UNDO else []
        net = net_marks(record.id, overtaken, undone_marks, self._store.mark_state)
        if len(net) <= MAX_NET_MARKS:
            return net
        # A long redo/undo chain leaves one mark for each safety copy it made (D28, M3). Marks of
        # copies that are gone mean nothing; if that is not enough, the marks of older safety
        # copies go too: they only decide what the list shows for them, and the files are
        # restored from the copies themselves. Run marks (what makes a run undoable or superseded)
        # are never dropped, so the chain never ends in a refusal that no undo lifts.
        kept: list[MarkChange] = []
        for change in net:
            found = None if change.snapshot == record.id else self._store.snapshot(change.snapshot)
            if change.snapshot == record.id or (
                found is not None and found.record.kind is not SnapshotKind.UNDO
            ):
                kept.append(change)
        return kept if len(kept) <= MAX_NET_MARKS else None

    def _overtaken_by(
        self,
        stored: StoredSnapshot,
        paths: tuple[StoredPath, ...],
        newer: Sequence[StoredSnapshot] | None = None,
    ) -> list[SnapshotId] | None:
        """What the undo of `stored` would overtake (D28, J5, K1): each later `run` snapshot, of any
        task, on the same places. A run whose every place lies inside or equals one of these is
        superseded (its changes are inside what this undo puts back). A run that goes wider, or is
        only partly inside, cannot be overtaken without losing what it changed outside, so the
        undo is refused until that run is undone first (`None`), **unless it was done with no
        undo**: nothing could ever put its changes back, so it never blocks an older undo, and
        what this undo overwrites of it is gone either way. More than `MAX_MARK_CHANGES` runs to
        overtake is also `None`: undo the later ones first."""
        found: list[SnapshotId] = []
        later = (
            self._store.newer_run_snapshots(stored.seq)
            if newer is None
            else [each for each in newer if each.seq > stored.seq]
        )
        for each in later:
            theirs = tuple(target.path for target in each.record.targets)
            if each.record.id == stored.record.id or not _overlaps(theirs, paths):
                continue
            if all(any(_nested(mine, outer) for outer in paths) for mine in theirs):
                found.append(each.record.id)
            elif not each.record.no_undo:
                return None
        return found if len(found) <= MAX_MARK_CHANGES else None

    def _record_undone(
        self,
        stored: StoredSnapshot,
        before: SnapshotRecord | None,
        asked_by: Literal["model", "user"],
        paths: tuple[StoredPath, ...],
        written: int,
        removed: int,
        plan: list[MarkChange],
    ) -> None:
        """Record a finished undo, in one transaction: the snapshot is undone and the marks `plan`
        (worked out before any file was touched) are applied. They are kept with the safety
        snapshot, so undoing *that* reverts them in turn."""
        record = stored.record
        with self._atomic() as entries:
            if not self._store.mark_undone(record.id, self._now()):
                raise _Refuse("not_undoable", "that change was already undone", "already_undone")
            self._store.apply_marks(  # (the snapshot itself is marked by the guarded call above)
                [c for c in plan if not (c.what == "undone" and c.snapshot == record.id)],
                self._now(),
            )
            if before is not None:
                self._store.set_marks(before.id, plan)
            entries.append(
                UndoDone(
                    at=self._now(),
                    snapshot=record.id,
                    safety=None if before is None else before.id,
                    task=record.task,
                    asked_by=asked_by,
                    outcome="restored",
                    reason=None if before is not None else "without a copy of what was there",
                    paths=tuple(cut(p.path, 4096) for p in paths[:MAX_AUDITED_IDS]),
                    written=written,
                    removed=removed,
                )
            )

    async def _roll_back(self, before: SnapshotRecord, opened: Sequence[OpenedPath]) -> bool:
        try:
            await self._restore(before, opened)
        except (SnapshotError, FsTimeoutError):
            return False
        return True

    def _audit_undo(
        self,
        record: SnapshotRecord,
        safety: SnapshotId | None,
        asked_by: Literal["model", "user"],
        outcome: Literal["restored", "refused", "failed"],
        reason: str | None,
        paths: Sequence[StoredPath],
    ) -> None:
        try:
            self._audit.append(
                UndoDone(
                    at=self._now(),
                    snapshot=record.id,
                    safety=safety,
                    task=record.task,
                    asked_by=asked_by,
                    outcome=outcome,
                    reason=None if reason is None else cut(reason),
                    paths=tuple(cut(path.path, 4096) for path in paths[:MAX_AUDITED_IDS]),
                )
            )
        except AuditError:
            _log.error("an undo could not be audited")


def _texts(snapshot: SnapshotRecord) -> tuple[str, ...]:
    return tuple(cut(target.path.path, 4096) for target in snapshot.targets[:MAX_AUDITED_IDS])


def _close_all(opened: list[OpenedPath]) -> None:
    for each in opened:
        each.close()


def _snapshot_entry(snapshot: SnapshotRecord, at: datetime) -> SnapshotTaken:
    backends: list[Literal["copy", "btrfs"]] = []
    for target in snapshot.targets:
        if target.backend is BackendKind.COPY and "copy" not in backends:
            backends.append("copy")
        elif target.backend is BackendKind.BTRFS and "btrfs" not in backends:
            backends.append("btrfs")
    return SnapshotTaken(
        at=at,
        snapshot=snapshot.id,
        snapshot_kind=snapshot.kind.value,
        task=snapshot.task,
        run=snapshot.run,
        paths=_texts(snapshot),
        backends=tuple(backends),
        files=sum(target.files for target in snapshot.targets),
        bytes=sum(target.bytes for target in snapshot.targets),
    )


def _tool_summary(record: ToolRecord) -> ToolSummary:
    return ToolSummary(
        claimed_taint=taint_names(record.claimed_taint),
        tool=record.tool,
        version=record.version,
        hash=record.hash,
        name=record.name,
        description=record.description,
        tags=tuple(str(tag) for tag in record.tags),
        taint=taint_names(record.taint),
        origin=record.origin,
        saved_at=record.saved_at,
    )


def _saved_entry(
    stored: StoredTool,
    at: datetime,
    *,
    task: TaskId | None,
    reverted_from: ToolVersion | None = None,
) -> ToolSaved:
    record = stored.record
    return ToolSaved(
        at=at,
        tool=record.tool,
        version=record.version,
        hash=record.hash,
        size=int(record.size),
        taint=taint_names(record.taint),
        claimed_taint=taint_names(record.claimed_taint),
        origin=record.origin,
        task=task,
        reverted_from=reverted_from,
    )


def _listing(listing: Listing) -> DirListing:
    return DirListing(
        kind="dir_listing",
        entries=tuple(
            DirEntry(name=str(entry.name), entry=entry.kind, size=entry.size)
            for entry in listing.entries
        ),
        truncated=listing.truncated,
        skipped=listing.skipped,
    )


def _pid() -> int:
    return os.getpid()
