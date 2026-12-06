"""The prompt interface that asks the shell, over the connection of the task's owner (S18, I5).

`ShellPrompts.ask` sends a `ShowPrompt` with a fresh `PromptId` to the connection that made the
task, and waits for the `AnswerPrompt` the shell sends back. What makes the answer count:

- **Unguessable and single-use.** The `PromptId` is random (`tumbleweed.core.ids`) and is taken out
  of the waiting set by the first answer that counts, so a replay finds nothing.
- **Only from the connection the prompt was sent on.** A prompt waits under the `Owner` it was sent
  to; an answer from another owner, even with the right `PromptId`, is refused and the prompt keeps
  waiting. (`Owner` is one IPC connection: the daemon makes one per connection.)
- **A timeout, a closed connection or any failure is a denial** and never a grant (I10). When the
  broker gives up (its timeout cancels `ask`) it tells the shell to take the prompt down.
- **Two stages of waiting (#145, D37).** The shell shows one prompt at a time, so a prompt may wait
  behind another. `ask` waits up to `queue_wait` for the shell to say the prompt is on screen
  (`displayed`, only from its owner, once), then `timeout` from the moment the broker hears it. A
  shell that never says it gets `Denied(prompt_not_shown)`; one that does gets the user's full time
  from then, and `Denied(prompt_timeout)` after it. The whole wait is at most `queue_wait +
  timeout` from the send, whatever the shell says.
- **A reply that ended takes its prompts with it** (`cancel`, #189, D35): the agent says the run is
  over, the waiting `ask` is answered `Denied(request_cancelled)`, the shell is told to close the
  prompt, and an `AnswerPrompt` that comes after finds nothing. The run is remembered for a while,
  so a prompt asked just after the cancel (its request was still being checked) is denied too, as
  `Denied(cancelled_unshown)`. Every reason is a `DenialReason`.

The shell does the rest of I5: how it is shown and who can answer. (The rate limit is the
service's: `BrokerService._rate_limited`.) Nothing here knows about GTK or voice. A same-user
process that connects to the broker can start tasks of its own and answer their prompts: the broker
cannot tell it from the shell, which is outside the threat model (ARCHITECTURE section 8), and what
it makes is audited as a prompt's decision all the same.
"""

import asyncio
import contextlib
import logging
from collections.abc import Callable
from datetime import timedelta
from typing import Final, Literal, assert_never, final

from pydantic import ValidationError

from tumbleweed.broker.capabilities import FsRead, FsWrite, NetFull
from tumbleweed.broker.config import PROMPT_QUEUE_WAIT, PROMPT_WAIT
from tumbleweed.broker.errors import SnapshotFault
from tumbleweed.broker.grants import GrantScope
from tumbleweed.broker.owner import Owner
from tumbleweed.broker.policy import NoticeReason, ToolNotice
from tumbleweed.broker.prompts import Allowed, Denied, GrantPrompt, PromptAnswer
from tumbleweed.core.errors import InvalidValueError
from tumbleweed.core.ids import PromptId, RunId, TaskId
from tumbleweed.ipc.broker_messages import (
    CrossingAccess,
    NetworkAccess,
    NoUndoAccess,
    PickAccess,
    ReadAccess,
    Scope,
    SnapshotCause,
    WriteAccess,
)
from tumbleweed.ipc.connection import Connection
from tumbleweed.ipc.errors import ErrorCode, IpcError, RemoteError, UnexpectedResponseError
from tumbleweed.ipc.prompt_messages import (
    ClosePrompt,
    GrantNoticeReason,
    NoticeShown,
    PromptClosed,
    PromptedAccess,
    PromptShown,
    ShowNotice,
    ShowPrompt,
)

_log = logging.getLogger(__name__)

_SHOW_TIMEOUT: Final = timedelta(seconds=10)
"""How long the shell has to acknowledge a prompt. It does so at once (the user is not waited for
inside this call), so this is only the bound on a shell that does not answer."""
_CLOSE_TIMEOUT: Final = timedelta(seconds=5)
_NOTICE_TIMEOUT: Final = timedelta(seconds=5)
_MAX_NOTICES_IN_FLIGHT: Final = 4
"""Notices on their way to one connection: one that does not answer cannot pile up tasks."""
_MAX_WAITING: Final = 64
_MAX_WAITING_PER_OWNER: Final = 8
"""The shell holds 8 prompts (`viewmodel.prompts.MAX_QUEUED`); one connection cannot take the
rest of the room from another."""

_CANCELLED_FOR: Final = PROMPT_WAIT.total_seconds()
"""How long a cancelled run is remembered (seconds): the longest a request of the run can still be
on its way to its prompt (`PROMPT_WAIT` bounds the whole request)."""
_MAX_CANCELLED_PER_OWNER: Final = 32

_SCOPES: Final[dict[GrantScope, Scope]] = {
    GrantScope.ONCE: "once",
    GrantScope.TASK: "task",
    GrantScope.TOOL: "tool",
}


@final
class _Waiting:
    def __init__(self, owner: Owner, prompt: GrantPrompt) -> None:
        self.owner = owner
        self.scopes = prompt.scopes
        self.task = prompt.task
        self.run = prompt.run
        self.crossing = prompt.crossing is not None
        self.answer: asyncio.Future[PromptAnswer] = asyncio.get_running_loop().create_future()
        self.displayed = False  # the shell has said it is on screen (once, #145)
        self._limit: asyncio.Timeout | None = None  # the wait in `ask`, moved when it is displayed
        self._started = asyncio.get_running_loop().time()

    def begin(self, limit: "asyncio.Timeout") -> None:
        self._limit = limit

    def show_now(self, queue_wait: float, timeout: float) -> bool:
        """The shell says it is on screen: start the user's time, if the first stage still runs
        (judged by the clock, not by the timeout's callback, which may not have run yet)."""
        limit = self._limit
        now = asyncio.get_running_loop().time()
        if limit is None or limit.expired() or now >= self._started + queue_wait:
            return False
        self.displayed = True
        limit.reschedule(now + timeout)
        return True


def _access_of(prompt: GrantPrompt) -> PromptedAccess:
    """The wire form of what the prompt asks, from its structure (the shell renders from this)."""
    capability = prompt.capability
    if capability is None:
        if prompt.crossing is not None:
            return CrossingAccess(
                kind="crossing",
                from_name=prompt.crossing.from_name,
                from_effect=prompt.crossing.from_effect,
                to_name=prompt.crossing.to_name,
                to_effect=prompt.crossing.to_effect,
            )
        if prompt.no_undo is not None:
            return NoUndoAccess(
                kind="no_undo",
                purpose=prompt.no_undo.purpose,
                paths=tuple(stored.path for stored in prompt.no_undo.paths),
                cause=_cause_of(prompt.no_undo.cause),
            )
        if prompt.pick is None:  # unreachable: `GrantPrompt` holds one subject
            raise ValueError("a prompt with nothing to ask")
        return PickAccess(kind="fs.pick", choose=prompt.pick)
    match capability:
        case FsRead(path=stored):
            return ReadAccess(kind="fs.read", path=stored.path)
        case FsWrite(path=stored):
            return WriteAccess(kind="fs.write", path=stored.path)
        case NetFull():
            return NetworkAccess(kind="net.full")


_CAUSES: Final[dict[SnapshotFault, SnapshotCause]] = {
    SnapshotFault.TOO_MANY_BYTES: "too_many_bytes",
    SnapshotFault.TOO_MANY_FILES: "too_many_files",
    SnapshotFault.TOO_DEEP: "too_deep",
    SnapshotFault.SPECIAL_FILE: "special_file",
    SnapshotFault.UNREADABLE: "unreadable",
    SnapshotFault.UNSUPPORTED: "unsupported",
    SnapshotFault.TIMEOUT: "timeout",
    SnapshotFault.STORE_FULL: "store_full",
}


def _cause_of(fault: SnapshotFault) -> SnapshotCause:
    return _CAUSES.get(fault, "io")


def _scopes_of(prompt: GrantPrompt) -> tuple[Scope, ...]:
    """The scopes the shell can offer, in a fixed order."""
    return tuple(text for scope, text in _SCOPES.items() if scope in prompt.scopes)


def _wire_reason(reason: NoticeReason) -> GrantNoticeReason:
    match reason:
        case NoticeReason.NEW_VERSION:
            return "new_version"
        case NoticeReason.NOT_USER_TRIGGERED:
            return "not_user_triggered"
        case NoticeReason.TAINT_CONFLICT:
            return "taint_conflict"
        case NoticeReason.PROTECTED_PLACE:
            return "protected_place"
        case _ as unreachable:
            assert_never(unreachable)


@final
class ShellPrompts:
    """Asks the shell. The daemon `attach`es each connection when it first speaks and `detach`es it
    when it ends."""

    def __init__(self, *, timeout: timedelta, queue_wait: timedelta = PROMPT_QUEUE_WAIT) -> None:
        if queue_wait <= timedelta(0) or timeout + queue_wait > PROMPT_WAIT:
            raise InvalidValueError(
                f"queue_wait must be positive, and with the timeout at most {PROMPT_WAIT}"
            )
        self._timeout = timeout
        self.queue_wait = queue_wait
        self._connections: dict[Owner, Connection] = {}
        self._waiting: dict[PromptId, _Waiting] = {}
        self._closing: set[asyncio.Task[None]] = set()
        self._notices: dict[Owner, set[asyncio.Task[None]]] = {}
        # Cancelled (task, run)s of each connection, until when (the loop's clock).
        self._cancelled: dict[Owner, dict[tuple[TaskId, RunId], float]] = {}

    def attach(self, owner: Owner, connection: Connection) -> None:
        self._connections[owner] = connection

    def detach(self, owner: Owner) -> None:
        """The connection of `owner` is gone: whoever waits for its user is told no."""
        for notice in self._notices.pop(owner, set()):
            notice.cancel()
        self._connections.pop(owner, None)
        self._cancelled.pop(owner, None)
        for prompt, waiting in list(self._waiting.items()):
            if waiting.owner == owner:
                del self._waiting[prompt]
                if not waiting.answer.done():
                    waiting.answer.set_result(Denied(reason="no_prompt_ui"))

    async def ask(self, prompt: GrantPrompt, owner: Owner, /) -> PromptAnswer:
        connection = self._connections.get(owner)
        scopes = _scopes_of(prompt)
        if connection is None or connection.is_closed or not scopes:
            return Denied(reason="no_prompt_ui")
        if self._is_cancelled(owner, prompt):
            return Denied(reason="cancelled_unshown")
        mine = sum(1 for waiting in self._waiting.values() if waiting.owner == owner)
        if len(self._waiting) >= _MAX_WAITING or mine >= _MAX_WAITING_PER_OWNER:
            return Denied(reason="prompt_busy")
        prompt_id = PromptId.new()
        try:
            show = ShowPrompt(
                kind="show_prompt",
                prompt=prompt_id,
                task=prompt.task,
                tool=prompt.tool,
                tool_name=prompt.tool_name,
                access=_access_of(prompt),
                scopes=scopes,
                reason=prompt.reason,
                expires_in_ms=max(1, int(self._timeout.total_seconds() * 1000)),
                queue_ms=max(1, int(self.queue_wait.total_seconds() * 1000)),
            )
        except ValidationError:
            _log.warning("a prompt could not be put on the wire")
            return Denied(reason="prompt_failed")
        waiting = self._waiting[prompt_id] = _Waiting(owner, prompt)
        shell_may_have_it = True  # until `_show` says it does not (a cancellation in it may have)
        try:
            # Two stages (#145): up to `queue_wait` for the shell to put the prompt on screen, then
            # `timeout` from the moment the broker hears that it did (`displayed`). The second is
            # set once, and only while the first still runs, so the whole wait from here is at most
            # `queue_wait + timeout`, whatever the shell says or does not say.
            limit = asyncio.timeout(self.queue_wait.total_seconds())
            try:
                async with limit:
                    waiting.begin(limit)
                    refused, shell_may_have_it = await self._show(connection, show)
                    if refused is not None:
                        return refused
                    return await waiting.answer
            except TimeoutError:
                if not limit.expired():
                    raise
                return Denied(reason="prompt_timeout" if waiting.displayed else "prompt_not_shown")
        finally:
            if self._waiting.pop(prompt_id, None) is not None and shell_may_have_it:
                # Nobody answered: the broker's timeout, or this request, ended first. The shell
                # still shows the prompt, and must not go on asking a user who is no longer asked.
                self._close_later(connection, prompt_id)

    @staticmethod
    async def _show(connection: Connection, show: ShowPrompt) -> tuple[Denied | None, bool]:
        """Send the prompt: (a denial if the shell would not take it, None if it has it; and
        whether the shell may have the prompt all the same: an answer that was lost or late may have
        followed a prompt that was taken, and then it must be told to take it down)."""
        try:
            await connection.call(show, PromptShown, request_timeout=_SHOW_TIMEOUT)
        except UnexpectedResponseError:
            return Denied(reason="prompt_busy"), False  # `Refused(busy)`: its queue is full
        except RemoteError as error:
            if error.code is ErrorCode.UNSUPPORTED_REQUEST:
                return Denied(reason="no_prompt_ui"), False  # a client that serves no prompts
            _log.warning("the shell failed to take a prompt: %s", error.code)
            return Denied(reason="prompt_failed"), error.code is not ErrorCode.TOO_MANY_REQUESTS
        except IpcError as error:
            _log.warning("a prompt could not be sent: %s", error)
            return Denied(reason="prompt_failed"), True
        return None, True

    def answer(self, owner: Owner, prompt: PromptId, answer: PromptAnswer, /) -> bool:
        """Take an answer: from the connection the prompt was sent to, for a prompt still waiting,
        once. Anything else is refused and leaves the prompt as it was."""
        waiting = self._waiting.get(prompt)
        if waiting is None or waiting.owner != owner or waiting.answer.done():
            return False
        if isinstance(answer, Allowed) and answer.scope not in waiting.scopes:
            answer = Denied(reason="scope_not_offered")
        del self._waiting[prompt]
        if isinstance(answer, Denied):
            answer = Denied(reason=answer.reason, prompt=prompt)
        if isinstance(answer, Allowed):
            # Rebuilt, never copied with an update (CLAUDE.md rule 5): the id is the broker's own.
            answer = Allowed(
                scope=answer.scope,
                expires_at=answer.expires_at,
                picked=answer.picked,
                prompt=prompt,
            )
        waiting.answer.set_result(answer)
        return True

    def displayed(self, owner: Owner, prompt: PromptId, /) -> bool:
        """The shell of `owner` says `prompt` is on screen: the user's time starts now, by the
        broker's clock, not the shell's. Taken once, from the owner, for a prompt still waiting and
        whose first stage has not ended; anything else is refused and changes nothing."""
        waiting = self._waiting.get(prompt)
        if waiting is None or waiting.owner != owner or waiting.answer.done() or waiting.displayed:
            return False
        return waiting.show_now(self.queue_wait.total_seconds(), self._timeout.total_seconds())

    def cancel(self, owner: Owner, task: TaskId, run: RunId, /) -> int:
        """End the prompts of `owner` for `run` of `task` (and its crossing prompts, which have no
        run of the requester's): the waiting `ask` is answered `request_cancelled`, the shell is
        told to take each down, and a later answer finds no prompt. The run is remembered, so that
        a prompt of it asked later is denied. Only `owner`'s own prompts are looked at."""
        now = asyncio.get_running_loop().time()
        kept = {key: until for key, until in self._cancelled.get(owner, {}).items() if until > now}
        while len(kept) >= _MAX_CANCELLED_PER_OWNER:
            del kept[next(iter(kept))]
        kept[(task, run)] = now + _CANCELLED_FOR
        self._cancelled[owner] = kept
        return self._end_waiting(
            owner, lambda w: w.task == task and (w.run == run or w.crossing), "request_cancelled"
        )

    def task_ended(self, owner: Owner, task: TaskId, /) -> int:
        """`task` of `owner` ended (end_task, a new task, a new session): every prompt it has
        waiting, of any run, is answered `task_ended` and taken down at the shell."""
        return self._end_waiting(owner, lambda w: w.task == task, "task_ended")

    def _end_waiting(
        self,
        owner: Owner,
        which: Callable[[_Waiting], bool],
        reason: Literal["request_cancelled", "task_ended"],
    ) -> int:
        connection = self._connections.get(owner)
        count = 0
        for prompt, waiting in list(self._waiting.items()):
            if waiting.owner != owner or waiting.answer.done() or not which(waiting):
                continue
            del self._waiting[prompt]
            waiting.answer.set_result(Denied(reason=reason, prompt=prompt))
            if connection is not None:
                self._close_later(connection, prompt)
            count += 1
        return count

    def _is_cancelled(self, owner: Owner, prompt: GrantPrompt) -> bool:
        until = self._cancelled.get(owner, {}).get((prompt.task, prompt.run))
        return until is not None and until > asyncio.get_running_loop().time()

    def _close_later(self, connection: Connection, prompt: PromptId) -> None:
        task = asyncio.get_running_loop().create_task(
            self._close(connection, prompt), name=f"close-prompt-{prompt}"
        )
        self._closing.add(task)
        task.add_done_callback(self._closing.discard)

    @staticmethod
    async def _close(connection: Connection, prompt: PromptId) -> None:
        # The shell may be gone or slow: its own deadline takes the prompt down then.
        with contextlib.suppress(IpcError):
            await connection.call(
                ClosePrompt(kind="close_prompt", prompt=prompt),
                PromptClosed,
                request_timeout=_CLOSE_TIMEOUT,
            )

    def notify(self, owner: Owner, task: TaskId, notice: ToolNotice, tool_name: str, /) -> bool:
        """Tell the shell of `owner` (#167), in a task of its own: the run it is about does not
        wait for it. Dropped when there is no connection, `tool_name` is not a name the wire
        takes, or `_MAX_NOTICES_IN_FLIGHT` are already on their way to this connection. False
        means it may be offered again (no connection, too many in flight)."""
        connection = self._connections.get(owner)
        if connection is None or connection.is_closed:
            return False
        pending = self._notices.setdefault(owner, set())
        if len(pending) >= _MAX_NOTICES_IN_FLIGHT:
            return False
        try:
            show = ShowNotice(
                kind="show_notice",
                task=task,
                tool=notice.tool,
                tool_name=tool_name,
                reason=_wire_reason(notice.reason),
            )
        except ValidationError:
            _log.warning("a notice could not be put on the wire")
            return True  # no retry can change the name: it counts as told, as dropped for good
        sending = asyncio.get_running_loop().create_task(self._tell(connection, show))
        pending.add(sending)
        sending.add_done_callback(pending.discard)
        return True

    @staticmethod
    async def _tell(connection: Connection, show: ShowNotice) -> None:
        try:
            await connection.call(show, NoticeShown, request_timeout=_NOTICE_TIMEOUT)
        except IpcError as error:
            _log.info("a notice was not taken by the shell: %s", error)

    async def close(self) -> None:
        """Wait for the shell to be told of the prompts that ended (shutdown); the notices still
        on their way are not waited for."""
        for sending in self._notices.values():
            for notice in sending:
                notice.cancel()
        self._notices.clear()
        if self._closing:
            _done, stuck = await asyncio.wait(
                set(self._closing), timeout=_CLOSE_TIMEOUT.total_seconds()
            )
            for task in stuck:
                task.cancel()
