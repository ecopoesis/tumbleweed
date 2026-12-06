"""The prompt interface the broker asks a user through, and the stand-in that denies (S17, S18).

`request_grant` asks the user when no grant covers a request and policy allows one to be made
(`policy.NeedsPrompt`), or when the request is for the trusted picker. Who asks is a
`PromptInterface`: `shellprompts.ShellPrompts` sends the prompt to the shell's chrome (I5) over the
connection of the task's owner; `AutoDeny` refuses every time, for a broker with nobody to ask, so
that nothing can be granted without a user.

A prompt carries the structured capability (what the shell renders), the scopes it may offer, the
tool that asked, if any, and the model's reason as text to be quoted, never believed. A prompt for
the picker has no capability yet: the user's choice is the path. Its answer is a decision by the
user (I2): `Allowed` with one of the offered scopes (and, for the picker, the path the user chose),
or `Denied`. The broker checks the answer against the scopes it offered, re-checks policy when it
issues the grant (`issue_grant`), bounds the wait (`BrokerConfig.prompt_timeout`, a timeout is a
denial) and treats a prompt that raises as a denial.

The answers are a closed union so that adding a kind is a visible edit. The interface is also what
later prompts (an imported tool's taint, #98) extend: with a new subject next to
`capability` and `pick`.
"""

from datetime import timedelta
from typing import Annotated, Final, Literal, Protocol, Self, final

from pydantic import AwareDatetime, Field, model_validator

from tumbleweed.broker.capabilities import Capability
from tumbleweed.broker.errors import SnapshotFault
from tumbleweed.broker.grants import GrantScope
from tumbleweed.broker.model import PolicyModel
from tumbleweed.broker.owner import Owner
from tumbleweed.broker.paths import StoredPath
from tumbleweed.broker.policy import ToolNotice
from tumbleweed.core.ids import PromptId, RunId, TaskId, ToolId

MAX_REASON_CHARS: Final = 500
MAX_PICKED_CHARS: Final = 4096


@final
class NoUndoSubject(PolicyModel):
    """The "no undo" question (S21, I13): `paths` are what the run may change and could not be
    saved, for `cause`. The answer `Allowed` (scope `once`) lets this one run go ahead."""

    paths: Annotated[tuple[StoredPath, ...], Field(min_length=1, max_length=16)]
    cause: SnapshotFault
    purpose: Literal["run", "undo"] = "run"


@final
class CrossingSubject(PolicyModel):
    """The crossing question (S25, D31 (6), I12): connecting `from_name`'s output (a tool of a task
    that is `from_effect`-tainted) to `to_name`'s input (a task that is `to_effect`-tainted) would
    make a task both fs- and net-tainted. The answer `Allowed` (scope `once`) makes this one
    connection, and the consumer's taint is not raised. The names are the tools' own text."""

    from_name: Annotated[str, Field(min_length=1, max_length=64)]
    from_effect: Literal["fs", "net"]
    to_name: Annotated[str, Field(min_length=1, max_length=64)]
    to_effect: Literal["fs", "net"]


@final
class GrantPrompt(PolicyModel):
    """What the user is asked, for `run` of `task` (and `tool`, if a tool's handler asked), with
    the model's `reason`: to allow `capability`, to choose a file or folder (`pick`), or to run
    with no undo (`no_undo`) or to approve a taint crossing (`crossing`); the last two have an empty
    `reason`: there is no model text in them. Exactly one of the four is set."""

    task: TaskId
    run: RunId
    tool: ToolId | None = None
    tool_name: Annotated[str, Field(min_length=1, max_length=64)] | None = None
    """`tool`'s name from the index: the tool's own text (I5), shown plain, capped, the tool's."""
    capability: Capability | None = None
    pick: Literal["file", "folder"] | None = None
    no_undo: NoUndoSubject | None = None
    crossing: CrossingSubject | None = None
    scopes: Annotated[frozenset[GrantScope], Field(min_length=1)]
    reason: Annotated[str, Field(max_length=MAX_REASON_CHARS)]

    @model_validator(mode="after")
    def _one_subject(self) -> Self:
        subjects = [self.capability, self.pick, self.no_undo, self.crossing]
        if sum(subject is not None for subject in subjects) != 1:
            raise ValueError(
                "a prompt asks for one thing: a capability, a pick, no undo or a crossing"
            )
        return self


@final
class Allowed(PolicyModel):
    """The user allowed it, at `scope`, until `expires_at` (never, if null). `picked` is the text of
    the path the user chose, for a picker prompt (and only for one): received text, resolved and
    checked by the broker like any other path, never taken as a decision already made."""

    kind: Literal["allowed"] = "allowed"
    scope: GrantScope
    expires_at: AwareDatetime | None = None
    picked: Annotated[str, Field(min_length=1, max_length=MAX_PICKED_CHARS)] | None = None
    prompt: PromptId | None = None
    """The prompt this answers, stamped by the interface that asked (the audit of a crossing names
    it, D31 (6)); None from an interface with no prompt of its own."""


type DenialReason = Literal[
    "user_denied",  # the user pressed Deny
    "prompt_timeout",  # nobody answered in time
    "prompt_not_shown",  # the prompt waited behind others and was never shown in time (#145)
    "no_prompt_ui",  # nobody could be asked
    "prompt_busy",  # too many questions already wait
    "prompt_failed",  # the prompt did not work, or answered wrongly
    "scope_not_offered",  # an Allow for a scope the prompt did not offer
    "request_cancelled",  # the reply ended while the prompt was shown (D35)
    "cancelled_unshown",  # the reply had ended before the prompt could be shown (D35 (5))
    "task_ended",  # the task ended while the prompt was waiting (D35 (7))
]
"""Why a prompt was not allowed: the closed set the log and the model's fixed texts are keyed by.
The values are the strings the audit has always carried (`cancelled_unshown` and
`prompt_not_shown` were added later)."""


@final
class Denied(PolicyModel):
    """The user refused, or nobody could be asked. `reason` is a short fixed code for the log."""

    kind: Literal["denied"] = "denied"
    reason: DenialReason = "user_denied"
    prompt: PromptId | None = None
    """The prompt the user answered no to, stamped by the interface that asked (D31 (6)); None for a
    denial that was not an answer (a timeout, no prompt interface, a queue that was full)."""


type PromptAnswer = Annotated[Allowed | Denied, Field(discriminator="kind")]


class PromptInterface(Protocol):
    """Asks the user. Implementations must not return `Allowed` unless a person at the keyboard
    or pointer decided so (I10: not by voice, not by a timeout)."""

    queue_wait: timedelta
    """The most a prompt may wait to be shown, on top of the time the user has once it is (#145):
    the broker's absolute cap on one `ask` is `prompt_timeout + queue_wait`."""

    async def ask(self, prompt: GrantPrompt, owner: Owner, /) -> PromptAnswer:
        """Ask on behalf of `owner`'s connection: the one that made the task, and the only one
        whose answer counts."""
        ...

    def displayed(self, owner: Owner, prompt: PromptId, /) -> bool:
        """The shell `owner` says `prompt` is now on screen: it gets its own full time, counted
        from now. True only for a prompt asked of `owner` and still waiting, the first time; any
        other (another connection's, repeated, answered, closed, unknown) is False and changes
        nothing."""
        ...

    def answer(self, owner: Owner, prompt: PromptId, answer: PromptAnswer, /) -> bool:
        """Take the answer `owner` sent to `prompt`. True if that prompt was asked of `owner` and
        was still waiting; False for any other (another connection's, answered, closed, unknown)."""
        ...

    def cancel(self, owner: Owner, task: TaskId, run: RunId, /) -> int:
        """The reply of `run` in `task` is over: end the prompts asked of `owner` for it (the
        waiting `ask` returns `Denied(request_cancelled)`, the shell is told to take each down) and
        refuse the answers that come late; a prompt asked just after is denied as
        `cancelled_unshown`. Returns how many were waiting. Never touches another owner's prompts or
        another task's (#189)."""
        ...

    def task_ended(self, owner: Owner, task: TaskId, /) -> int:
        """`task` of `owner` ended: end every prompt it has waiting, of any run, as `cancel` does
        (the answer is `Denied(task_ended)`). Returns how many were waiting."""
        ...


@final
class AutoDeny:
    """The prompt interface with nobody to ask: everything is denied, so no grant is ever made."""

    queue_wait = timedelta(0)

    async def ask(self, prompt: GrantPrompt, owner: Owner, /) -> PromptAnswer:
        return Denied(reason="no_prompt_ui")

    def displayed(self, owner: Owner, prompt: PromptId, /) -> bool:
        return False

    def answer(self, owner: Owner, prompt: PromptId, answer: PromptAnswer, /) -> bool:
        return False

    def cancel(self, owner: Owner, task: TaskId, run: RunId, /) -> int:
        return 0

    def task_ended(self, owner: Owner, task: TaskId, /) -> int:
        return 0


class NoticeInterface(Protocol):
    """Tells the user something the broker decided (#167). Nothing is asked and nothing waits."""

    def notify(self, owner: Owner, task: TaskId, notice: ToolNotice, tool_name: str, /) -> bool:
        """Tell the user of `owner`'s connection that a grant of the tool was not applied.
        Never blocks, never raises. True if the notice was taken for sending; False if it was
        dropped (no shell, too many in flight, a name the wire refuses), and then it may be
        offered again. It must not delay or fail the run it is about."""
        ...


@final
class NoNotices:
    """The notice interface with nobody to tell."""

    def notify(self, owner: Owner, task: TaskId, notice: ToolNotice, tool_name: str, /) -> bool:
        return False
