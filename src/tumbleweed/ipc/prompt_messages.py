"""The messages of the trusted prompt (S18): the broker asks the shell, the shell answers.

Registered in `tumbleweed.ipc.messages`. A prompt is two requests, one in each direction, so that
nothing waits on the user inside a handler (the user may take minutes; a handler has seconds, #60):

- `ShowPrompt` (broker to shell): what to ask, as a structure. The shell acknowledges at once
  (`PromptShown`) or refuses (`Refused`: `busy`, its queue is full). The access is the broker's
  *resolved* one: a path is canonical text, the one a grant would record, not the model's spelling.
  `reason` is model text, bounded: the shell shows it as quoted and labelled, never as a fact.
- `AnswerPrompt` (shell to broker): the user's decision, under the `PromptId` of the prompt. The
  broker takes it only from the connection it sent that prompt to, once (I5); anything else is
  answered `Refused(unknown_prompt)`.
- `PromptDisplayed` (shell to broker, #145): the prompt has just become the one on screen (it may
  have waited behind others). The broker then gives it its own full time, counted from the moment
  *it* receives this, within an absolute cap from the send. Only the connection the prompt was sent
  to may say it, once per prompt; anything else is answered `Refused(unknown_prompt)`.
- `ClosePrompt` (broker to shell): the prompt is over (the broker's timeout, or the request that
  asked it is gone); the shell takes it down without answering.
- `CancelPrompts` (agent to broker, #189): the reply that asked for a task's prompts ended (timeout,
  cancel, failure), so the prompts of that task and run are taken down and a late answer to them
  is refused. Only the connection that owns the task can cancel its prompts.

A `PromptId` is unguessable (random, `tumbleweed.core.ids`) and single-use. The answer holds no
path the model chose: for a picker (`PickAccess`) it holds the path the *user* picked, as text,
which the broker resolves and checks against policy like any other path.
"""

from typing import Annotated, Final, Literal, final

from pydantic import Field

from tumbleweed.core.ids import PromptId, RunId, TaskId, ToolId
from tumbleweed.ipc.base import IpcMessage, Request, Response
from tumbleweed.ipc.broker_messages import (
    MAX_PATH_CHARS,
    MAX_REASON_CHARS,
    CrossingAccess,
    NoUndoAccess,
    RequestedAccess,
    Scope,
)

MAX_PROMPT_SECONDS: Final = 3600
"""The longest a prompt may be asked to wait (the broker's own ceiling for `prompt_timeout`)."""

PromptedAccess = Annotated[
    RequestedAccess | NoUndoAccess | CrossingAccess, Field(discriminator="kind")
]
"""What a prompt may ask: an access (what a model may request) or, from the broker only, "no undo"
(S21). `RequestedAccess` is itself a union, so this is a plain union of the two."""

DenyReason = Literal[
    "user_denied",  # the user pressed Deny
    "prompt_timeout",  # the shell's own deadline passed with no answer: a timeout is a denial
    "prompt_not_shown",  # it waited behind other prompts and never came up in time (#145)
]


@final
class ShowPrompt(Request):
    """Ask the user. `scopes` are the grant scopes the user may choose from. `expires_in_ms` is
    how long the user has once the prompt is *shown* (counted from when it first is, #145), and
    `queue_ms` how long it may wait unshown behind other prompts: the shell denies when either has
    passed."""

    kind: Literal["show_prompt"]
    prompt: PromptId
    task: TaskId
    tool: ToolId | None
    access: PromptedAccess
    tool_name: Annotated[str, Field(min_length=1, max_length=64)] | None = None
    """The name of `tool` from the broker's index: the tool's own text, to be shown plain, capped
    and as the tool's, never as ours (I5)."""
    scopes: Annotated[tuple[Scope, ...], Field(min_length=1, max_length=3)]
    reason: Annotated[str, Field(max_length=MAX_REASON_CHARS)]
    expires_in_ms: Annotated[int, Field(ge=1, le=MAX_PROMPT_SECONDS * 1000)]
    queue_ms: Annotated[int, Field(ge=1, le=MAX_PROMPT_SECONDS * 1000)]


@final
class PromptShown(Response):
    """The shell has the prompt (shown, or queued behind the one it shows)."""

    kind: Literal["prompt_shown"]


@final
class PromptDisplayed(Request):
    """The shell has put `prompt` on screen for the first time (#145)."""

    kind: Literal["prompt_displayed"]
    prompt: PromptId


@final
class PromptDisplayedAck(Response):
    """The broker took it: the prompt's own time has started."""

    kind: Literal["prompt_displayed_ack"]


@final
class ClosePrompt(Request):
    """The prompt is over; take it down. Answered `PromptClosed` even if it is already gone."""

    kind: Literal["close_prompt"]
    prompt: PromptId


@final
class PromptClosed(Response):
    kind: Literal["prompt_closed"]


@final
class AllowDecision(IpcMessage):
    """The user allowed it, for `scope`. `picked` is what they chose in the picker (a picker prompt
    only: the broker refuses an answer to any other prompt that holds one)."""

    kind: Literal["allow"]
    scope: Scope
    picked: Annotated[str, Field(min_length=1, max_length=MAX_PATH_CHARS)] | None


@final
class DenyDecision(IpcMessage):
    """The user did not allow it, or nobody could be asked."""

    kind: Literal["deny"]
    reason: DenyReason


PromptDecision = Annotated[AllowDecision | DenyDecision, Field(discriminator="kind")]


@final
class AnswerPrompt(Request):
    """The user's decision on `prompt`."""

    kind: Literal["answer_prompt"]
    prompt: PromptId
    decision: PromptDecision


@final
class PromptAnswered(Response):
    """The broker took the answer."""

    kind: Literal["prompt_answered"]


@final
class CancelPrompts(Request):
    """The reply of `run` in `task` is over: take down the prompts it asked, answer them as
    denied (`request_cancelled`) and refuse a late answer. Prompts of other runs of the task are
    left alone, except that a crossing prompt (`connect_tools`, which has no run of the
    requester's) of the task goes with it. Nothing is cancelled for a task the connection does not
    own: that is `unknown_task`."""

    kind: Literal["cancel_prompts"]
    task: TaskId
    run: RunId


@final
class PromptsCancelled(Response):
    """How many prompts were taken down (0 if none was waiting)."""

    kind: Literal["prompts_cancelled"]
    count: Annotated[int, Field(ge=0, le=64)]


# --- notices (#167): the broker tells the user; nothing is asked --------------------------------

GrantNoticeReason = Literal[
    "new_version",  # the tool has a grant, for another version of it
    "not_user_triggered",  # the run was not started by the user's own event
    "taint_conflict",  # I12: withheld because of what the task already holds
    "protected_place",  # the granted place is now on the deny list
]
"""Why a stored tool's grant was not applied to a run. The broker's own reading of its policy; the
shell shows its own fixed sentence for each and nothing the model or the run said."""


@final
class ShowNotice(Request):
    """Tell the user that a grant that exists for `tool` was not applied to a run of `task`.
    Nothing is asked and nothing is answered but `NoticeShown`. `tool_name` is the tool's own text
    from the broker's index: shown plain, capped and as the tool's, never as ours (I5)."""

    kind: Literal["show_notice"]
    task: TaskId
    tool: ToolId
    tool_name: Annotated[str, Field(min_length=1, max_length=64)]
    reason: GrantNoticeReason


@final
class NoticeShown(Response):
    """The shell has the notice (shown, or dropped as a repeat)."""

    kind: Literal["notice_shown"]
