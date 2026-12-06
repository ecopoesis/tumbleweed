"""The agent loop: one user message in, one reply out, with tools in between.

`AgentLoop.run` calls the model through the recorded provider (the chokepoint, which is the only
kind of provider it accepts), streams the text it gets to `on_text`, and when the model asks for
tools runs them through the registry and calls the model again with the results, until it stops
asking. It runs on the agent's own thread (see `tumbleweed.agent.runtime`); `on_text` is called
there and must hand the text over to the main thread itself.

Only a model that says it is done (`end_turn`, `stop_sequence`) ends a reply successfully. A
refusal, a cut-off (the token limit, the context window), an unknown reason and a stream that ended
without one all fail the reply with a message that says which; what was streamed stays on screen,
but nothing of a failed reply is remembered, because the caller commits only a returned reply.

Model text is untrusted: NUL and lone surrogates in it become U+FFFD here, once, before anything
counts, shows or stores it (the transcript's own rule, so that byte counts agree), and an empty
delta is not passed on.

Limits (I9), each ending the reply with a `LimitError` whose message says which:

- `max_iterations` model calls (each tool round trip is one more);
- `max_turn_output_tokens` output tokens over all the calls (each call is asked for no more than
  what is left, so the provider enforces it too). Thinking tokens count and produce no text, so
  this limit is about cost and time, not about size;
- `MAX_REPLY_BYTES` of reply text, checked before each delta is passed on: the hard guarantee that
  a reply fits a transcript message (no number of tokens bounds bytes);
- the reply timeout, around the whole run, tool calls included. The time a tool spends waiting for
  the user on a trusted prompt (`waits_for_user`) does not count, up to `prompt_wait_seconds` in
  all (D34); the user can cancel the reply at any time.
"""

import asyncio
import contextlib
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, assert_never, final

from tumbleweed.agent.errors import (
    LimitError,
    ProviderError,
    ProviderRefusedError,
    ReplyTimeoutError,
)
from tumbleweed.agent.limits import MAX_REPLY_BYTES, MAX_TOOL_CALLS_PER_ITERATION, AgentLimits
from tumbleweed.agent.llm import (
    LlmDone,
    LlmMessage,
    LlmRequest,
    StopReason,
    TextBlock,
    TextDelta,
    ToolResultBlock,
    ToolUseBlock,
    sanitize_text,
)
from tumbleweed.agent.recorder import RecordedProvider
from tumbleweed.agent.tools import ToolRegistry
from tumbleweed.core.types import ModelName, TokenCount

if TYPE_CHECKING:
    from tumbleweed.agent.tasks import TaskSession

_PARAGRAPH_BREAK = "\n\n"
EARLIER_TASK_RESULT = "[This tool result belongs to an earlier task and is not available.]"
"""What a tool result of an earlier task becomes once a task has started (D26 (4))."""
NOT_RUN = "[Not run: this call was written before the fresh start of a new task.]"
EVENT_NOTE = (
    "[The user's last action was in a tool of an earlier task; that event is not available.]"
)


def _event_note() -> LlmMessage:
    return LlmMessage(role="user", content=(TextBlock(text=EVENT_NOTE),))


@dataclass(frozen=True)
class _Switch:
    """A task started during a round of tool calls: the index of the last start, and whether any
    start in the round was a fresh one."""

    last_index: int
    fresh: bool


def _scrubbed(message: LlmMessage, before: int | None = None) -> LlmMessage:
    """`message` with its tool results (those before index `before`, if given) replaced."""
    blocks = tuple(
        ToolResultBlock(tool_use_id=block.tool_use_id, content=EARLIER_TASK_RESULT)
        if isinstance(block, ToolResultBlock) and (before is None or index < before)
        else block
        for index, block in enumerate(message.content)
    )
    return LlmMessage(role=message.role, content=blocks)


@final
class _PromptPause:
    """Holds a reply's deadline still while a tool waits for the user, within a budget (D34).

    The deadline is moved out by the most the wait may last at its start, and back to what was
    really used when it ends, so a reply never outlives `reply_timeout` plus the budget."""

    def __init__(self, deadline: asyncio.Timeout, budget: float) -> None:
        self._deadline = deadline
        self._budget = budget
        self._start_budget = budget

    @property
    def spent(self) -> float:
        """Seconds the deadline has stood still so far."""
        return self._start_budget - self._budget

    @contextlib.contextmanager
    def waiting(self, bound: float | None) -> Iterator[None]:
        when = self._deadline.when()
        if bound is None or when is None or self._budget <= 0:
            yield
            return
        loop = asyncio.get_running_loop()
        start = loop.time()
        if when <= start:  # already due, only its callback has not run: nothing to extend
            yield
            return
        extra = min(self._budget, bound)
        self._deadline.reschedule(when + extra)
        try:
            yield
        finally:
            used = min(loop.time() - start, extra)
            self._budget -= used
            if not self._deadline.expired():
                self._deadline.reschedule(when + used)


@final
class AgentLoop:
    def __init__(
        self,
        *,
        provider: RecordedProvider,
        registry: ToolRegistry,
        model: ModelName,
        system_prompt: str,
        limits: AgentLimits,
        tasks: "TaskSession | None" = None,
    ) -> None:
        self._tasks = tasks
        raw: object = provider  # the annotation is for the checker; callers can pass anything
        if not isinstance(raw, RecordedProvider):
            raise TypeError("the loop calls the model only through a RecordedProvider")
        self._provider = provider
        self._registry = registry
        self._model = model
        self._system = system_prompt
        self._limits = limits

    async def run(
        self,
        history: tuple[LlmMessage, ...],
        user_text: str,
        on_text: Callable[[str], None],
        *,
        typed: bool = True,
    ) -> str:
        """Answer `user_text` after `history`; the reply's text. Raises `AgentError`s.

        `typed` says the user wrote `user_text`; a message the shell wrote from a canvas event is
        not kept across a fresh start (D26 (4))."""
        deadline = asyncio.timeout(self._limits.reply_timeout_seconds)
        pause = _PromptPause(deadline, self._limits.prompt_wait_seconds)
        try:
            async with deadline:
                return await self._run(history, user_text, on_text, deadline, pause, typed)
        except TimeoutError:
            if not deadline.expired():
                raise
            waited = round(pause.spent)
            note = (
                f" (not counting {waited} seconds spent waiting for you on prompts)"
                if waited
                else ""
            )
            raise ReplyTimeoutError(
                f"The reply took longer than {self._limits.reply_timeout_seconds} seconds{note} "
                "and was stopped."
            ) from None

    async def _run(
        self,
        history: tuple[LlmMessage, ...],
        user_text: str,
        on_text: Callable[[str], None],
        deadline: asyncio.Timeout,
        pause: _PromptPause,
        typed: bool,
    ) -> str:
        turn = LlmMessage(role="user", content=(TextBlock(text=user_text),))
        messages = [*history, turn]
        parts: list[str] = []
        emitted = 0
        budget = int(self._limits.max_turn_output_tokens)
        for _ in range(self._limits.max_iterations):
            if budget < 1:
                raise self._out_of_tokens()
            request = LlmRequest(
                model=self._model,
                system=self._system,
                messages=tuple(messages),
                tools=self._registry.specs(),
                max_tokens=TokenCount(budget),
            )
            gap = _PARAGRAPH_BREAK if parts else ""
            done: LlmDone | None = None
            events = self._provider.stream(request, timed_out=deadline.expired)
            async with contextlib.aclosing(events):
                async for event in events:
                    if isinstance(event, TextDelta):
                        delta = sanitize_text(event.text)
                        if not delta:
                            continue
                        text, gap = gap + delta, ""
                        emitted += len(text.encode("utf-8"))
                        if emitted > MAX_REPLY_BYTES:
                            raise LimitError(
                                f"The reply reached the {MAX_REPLY_BYTES // 1024} KiB size limit "
                                "and was cut off."
                            )
                        parts.append(text)
                        on_text(text)
                    elif isinstance(event, LlmDone):
                        done = event
            if done is None:
                raise ProviderError("The model provider's answer ended unexpectedly.")
            budget -= done.usage.output_tokens
            match done.stop_reason:
                case StopReason.TOOL_USE:
                    calls = [block for block in done.content if isinstance(block, ToolUseBlock)]
                    if not calls:
                        raise ProviderError("The model asked for a tool but named none.")
                    assistant = LlmMessage(role="assistant", content=done.content)
                    results, switch = await self._run_tools(calls, pause)
                    if switch is None:
                        messages.extend((assistant, results))
                    else:
                        messages[:] = self._rescoped(
                            messages, turn if typed else _event_note(), assistant, results, switch
                        )
                case StopReason.PAUSE_TURN:
                    messages.append(LlmMessage(role="assistant", content=done.content))
                case StopReason.MAX_TOKENS:
                    raise self._out_of_tokens()
                case StopReason.CONTEXT_WINDOW_EXCEEDED:
                    raise LimitError("The conversation no longer fits the model's context window.")
                case StopReason.REFUSAL:
                    raise ProviderRefusedError("The model declined to answer.")
                case StopReason.OTHER:
                    raise ProviderError("The model stopped for a reason that is not understood.")
                case StopReason.END_TURN | StopReason.STOP_SEQUENCE:
                    reply = "".join(parts)
                    if not reply.strip():
                        raise ProviderError("The model sent an empty reply.")
                    return reply
                case _ as unreachable:
                    assert_never(unreachable)
        raise LimitError(
            f"The reply needed more than {self._limits.max_iterations} model calls and was stopped."
        )

    def _out_of_tokens(self) -> LimitError:
        # Every call is asked for what is left of the reply's budget, so a cut-off by the model's
        # own token limit is the budget: the config's `max_turn_output_tokens` is what to raise.
        return LimitError(
            f"The reply used its limit of {self._limits.max_turn_output_tokens} output tokens "
            "(thinking included) and was cut off. `max_turn_output_tokens` in the config raises it."
        )

    @staticmethod
    def _rescoped(
        messages: list[LlmMessage],
        turn: LlmMessage,
        assistant: LlmMessage,
        results: LlmMessage,
        switch: _Switch,
    ) -> list[LlmMessage]:
        """The messages for the next call after a task started (D26 (4)): no tool result of an
        earlier task survives. After a fresh start nothing else the earlier context held does
        either: not the history, not the reply's earlier messages, not the text and thinking of the
        message that made the call, and not the inputs of its calls (they are the model's, written
        from that context: the title, a reason, a path); only the user's message of this turn
        (`turn`) and the calls' ids and results stay."""
        results = _scrubbed(results, switch.last_index)
        if switch.fresh:
            calls = tuple(
                ToolUseBlock(id=block.id, name=block.name, input={})
                for block in assistant.content
                if isinstance(block, ToolUseBlock)
            )
            return [turn, LlmMessage(role="assistant", content=calls), results]
        return [*(_scrubbed(message) for message in messages), assistant, results]

    async def _run_tools(
        self, calls: list[ToolUseBlock], pause: _PromptPause
    ) -> tuple[LlmMessage, _Switch | None]:
        results: list[ToolResultBlock] = []
        switch: _Switch | None = None
        for index, call in enumerate(calls):
            if index >= MAX_TOOL_CALLS_PER_ITERATION:
                results.append(
                    ToolResultBlock(
                        tool_use_id=call.id,
                        content="Too many tool calls at once "
                        f"(at most {MAX_TOOL_CALLS_PER_ITERATION}).",
                        is_error=True,
                    )
                )
                continue
            if switch is not None and switch.fresh:
                # Written in the earlier context, it would run in the new, clean task.
                results.append(ToolResultBlock(tool_use_id=call.id, content=NOT_RUN, is_error=True))
                continue
            generation = None if self._tasks is None else self._tasks.generation
            with pause.waiting(self._registry.user_wait_seconds(call.name)):
                outcome = await self._registry.call(call.name, call.input)
            if self._tasks is not None and self._tasks.generation != generation:
                fresh = self._tasks.last_switch_fresh or (switch is not None and switch.fresh)
                switch = _Switch(index, fresh)
            results.append(
                ToolResultBlock(
                    tool_use_id=call.id, content=outcome.text, is_error=outcome.is_error
                )
            )
        return LlmMessage(role="user", content=tuple(results)), switch
