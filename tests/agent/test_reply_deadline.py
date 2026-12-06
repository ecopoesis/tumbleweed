"""The reply deadline stands still while the user decides on a prompt, within a budget (D34, #155).

Time is virtual: the loop below never sleeps, it jumps to the next timer, so a 300 s prompt takes
no real time and every assertion on elapsed time is exact."""

import asyncio
import selectors
from collections.abc import Callable, Coroutine

import pytest
from pydantic import BaseModel, ConfigDict, ValidationError

from tests.agent.support import MODEL, MemoryLog
from tumbleweed.agent.errors import ReplyTimeoutError
from tumbleweed.agent.fake import FakeProvider, FakeToolCall, FakeTurn
from tumbleweed.agent.limits import MAX_PROMPT_WAIT_SECONDS, AgentLimits
from tumbleweed.agent.loop import AgentLoop
from tumbleweed.agent.recorder import InvocationRecorder
from tumbleweed.agent.tools import ToolName, ToolRegistry
from tumbleweed.broker.config import MAX_PROMPT_TIMEOUT, PROMPT_QUEUE_WAIT
from tumbleweed.core.errors import InvalidValueError
from tumbleweed.core.ids import SessionId

PROMPT_TOOL_SECONDS = 500.0  # the tool's own bound: far above everything below


class VirtualLoop(asyncio.SelectorEventLoop):
    """An event loop whose clock moves only when it would otherwise sleep."""

    def __init__(self) -> None:
        super().__init__()
        self.now = 0.0
        # asyncio internals: the loop's selector, whose sleep this loop skips
        real_select = self._selector.select  # type: ignore[attr-defined]  # untyped

        def select(timeout: float | None = None) -> list[tuple[selectors.SelectorKey, int]]:  # type: ignore[explicit-any]  # the loop's selector is untyped
            if timeout is not None and timeout > 0:
                self.now += timeout
            return real_select(0 if timeout is not None else None)  # type: ignore[no-any-return]  # untyped selector

        self._selector.select = select  # type: ignore[attr-defined]  # same

    def time(self) -> float:
        return self.now


class Nothing(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class Rig:
    """A loop with a `decide` tool that waits `seconds` per call (the user deciding on a prompt)
    and a `think` tool that does the same without being a prompt."""

    def __init__(
        self,
        script: list[FakeTurn],
        *,
        waits: list[float],
        reply_timeout: int,
        prompt_wait: int,
        prompt_tool: bool = True,
    ) -> None:
        self.waits = list(waits)
        self.entered: list[float] = []
        self.cancelled = False
        self.registry = ToolRegistry()
        self.registry.register(
            ToolName("decide"),
            "Ask the user.",
            Nothing,
            self._decide,
            timeout_seconds=PROMPT_TOOL_SECONDS,
            waits_for_user=prompt_tool,
        )
        log = MemoryLog()
        self.loop = AgentLoop(
            provider=InvocationRecorder(log, prompt_version="test").record(
                FakeProvider(script), session_id=SessionId.new()
            ),
            registry=self.registry,
            model=MODEL,
            system_prompt="sys",
            limits=AgentLimits(
                reply_timeout_seconds=reply_timeout, prompt_wait_seconds=prompt_wait
            ),
        )

    async def _decide(self, arguments: Nothing) -> str:
        self.entered.append(asyncio.get_running_loop().time())
        try:
            await asyncio.sleep(self.waits.pop(0))
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        return "decided"

    def reply(self) -> asyncio.Task[str]:
        return asyncio.get_running_loop().create_task(self.loop.run((), "hi", lambda _: None))


def ask() -> FakeTurn:
    return FakeTurn(chunks=("asking",), tool_calls=(FakeToolCall("decide", {}),))


def virtual[R](scenario: Callable[[VirtualLoop], Coroutine[object, object, R]]) -> R:
    with asyncio.Runner(loop_factory=VirtualLoop) as runner:
        loop = runner.get_loop()
        assert isinstance(loop, VirtualLoop)
        return runner.run(scenario(loop))


def test_a_prompt_longer_than_the_reply_timeout_does_not_fail_the_reply() -> None:
    rig = Rig([ask(), FakeTurn(chunks=("done",))], waits=[100.0], reply_timeout=10, prompt_wait=300)

    async def scenario(loop: VirtualLoop) -> tuple[str, float]:
        return await rig.reply(), loop.now

    reply, elapsed = virtual(scenario)

    assert reply == "asking\n\ndone"
    assert elapsed == pytest.approx(100.0)  # killed by: no pause (the old behaviour)


def test_a_wait_that_is_not_a_prompt_still_counts_against_the_reply_timeout() -> None:
    rig = Rig(
        [ask(), FakeTurn(chunks=("done",))],
        waits=[100.0],
        reply_timeout=10,
        prompt_wait=300,
        prompt_tool=False,
    )

    async def scenario(loop: VirtualLoop) -> float:
        with pytest.raises(ReplyTimeoutError):
            await rig.reply()
        return loop.now

    assert virtual(scenario) == pytest.approx(10.0)  # killed by: pausing for every tool


def test_the_time_a_prompt_does_not_use_is_not_kept() -> None:
    # Model time after the prompt still has the reply timeout: 3 s of prompt, then a model call
    # that hangs ends the reply at 10 + 3, not at 10 + 3 + the unused rest of the extension.
    rig = Rig(
        [ask(), FakeTurn(chunks=("x",), hang=True)], waits=[3.0], reply_timeout=10, prompt_wait=300
    )

    async def scenario(loop: VirtualLoop) -> float:
        with pytest.raises(ReplyTimeoutError):
            await rig.reply()
        return loop.now

    # killed by: leaving the deadline pushed out by the whole budget after the prompt returns
    assert virtual(scenario) == pytest.approx(13.0)


def test_one_prompt_cannot_hold_a_reply_past_the_budget() -> None:
    rig = Rig([ask()], waits=[10_000.0], reply_timeout=10, prompt_wait=20)

    async def scenario(loop: VirtualLoop) -> tuple[float, bool]:
        with pytest.raises(ReplyTimeoutError, match="longer than 10 seconds"):
            await rig.reply()
        return loop.now, rig.cancelled

    elapsed, cancelled = virtual(scenario)

    assert elapsed == pytest.approx(30.0)  # reply_timeout + prompt_wait; killed by: no budget
    assert cancelled


def test_many_prompts_share_one_budget() -> None:
    # Two 15 s prompts against a 20 s budget: the second is cut off at 5 s of its own.
    rig = Rig([ask(), ask(), ask()], waits=[15.0, 15.0, 15.0], reply_timeout=10, prompt_wait=20)

    async def scenario(loop: VirtualLoop) -> float:
        with pytest.raises(ReplyTimeoutError):
            await rig.reply()
        return loop.now

    # killed by: a budget that is per prompt, or one that is not spent
    assert virtual(scenario) == pytest.approx(30.0)
    assert len(rig.entered) == 2


def test_a_prompt_longer_than_the_budget_is_charged_only_the_budget() -> None:
    # 20 s of prompt against a budget of 5: the deadline moves out by 5, not by the 20 spent.
    rig = Rig(
        [ask(), FakeTurn(chunks=("x",), hang=True)], waits=[20.0], reply_timeout=100, prompt_wait=5
    )

    async def scenario(loop: VirtualLoop) -> float:
        with pytest.raises(ReplyTimeoutError, match=r"not counting 5 seconds"):
            await rig.reply()
        return loop.now

    # killed by: `used = loop.time() - start` without the min with the extension
    assert virtual(scenario) == pytest.approx(105.0)


def test_a_prompt_that_ends_inside_the_tools_bound_but_over_the_budget_is_capped() -> None:
    rig = Rig(
        [ask(), FakeTurn(chunks=("x",), hang=True)], waits=[25.0], reply_timeout=10, prompt_wait=20
    )

    async def scenario(loop: VirtualLoop) -> float:
        with pytest.raises(ReplyTimeoutError):
            await rig.reply()
        return loop.now

    # The prompt outlives the budget (cut at 10 + 20 = 30), so the reply ends there, not later.
    assert virtual(scenario) == pytest.approx(30.0)


def test_a_deadline_that_is_already_due_is_not_extended() -> None:
    rig = Rig([ask()], waits=[10.0], reply_timeout=5, prompt_wait=300)

    async def scenario(loop: VirtualLoop) -> None:
        # Hold the loop's callbacks past the deadline, then let the prompt start: the model's
        # call ends at t=0, but the tool starts only after a blocking step of 6 s.
        original = rig.registry.user_wait_seconds

        def late(name: str) -> float | None:
            loop.now += 6.0  # the deadline (5 s) is due; its callback has not run yet
            return original(name)

        rig.registry.user_wait_seconds = late  # type: ignore[method-assign]  # a test double
        with pytest.raises(ReplyTimeoutError):
            await rig.reply()
        assert loop.now == pytest.approx(6.0)

    virtual(scenario)


def test_a_budget_of_zero_turns_the_pause_off() -> None:
    rig = Rig([ask(), FakeTurn(chunks=("done",))], waits=[100.0], reply_timeout=10, prompt_wait=0)

    async def scenario(loop: VirtualLoop) -> float:
        with pytest.raises(ReplyTimeoutError):
            await rig.reply()
        return loop.now

    assert virtual(scenario) == pytest.approx(10.0)


def test_the_user_can_cancel_the_reply_while_a_prompt_is_pending() -> None:
    rig = Rig([ask()], waits=[10_000.0], reply_timeout=10, prompt_wait=300)

    async def scenario(loop: VirtualLoop) -> tuple[float, bool]:
        task = rig.reply()
        await asyncio.sleep(50)  # well past the reply timeout, inside the pause
        assert not task.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return loop.now, rig.cancelled

    elapsed, cancelled = virtual(scenario)

    assert elapsed == pytest.approx(50.0)
    assert cancelled  # the prompt's wait was cancelled with the reply


def test_the_budget_and_the_tools_own_bound_are_both_limits() -> None:
    # The tool's bound (here 500 s) ends a wait before a big budget does.
    rig = Rig(
        [ask(), FakeTurn(chunks=("done",))], waits=[10_000.0], reply_timeout=10, prompt_wait=1800
    )

    async def scenario(loop: VirtualLoop) -> float:
        assert await rig.reply() == "asking\n\ndone"  # the tool's own timeout is an error result
        return loop.now

    assert virtual(scenario) == pytest.approx(PROMPT_TOOL_SECONDS)


class TestLimitsAndRegistration:
    def test_the_budget_has_a_default_and_a_ceiling(self) -> None:
        assert AgentLimits().prompt_wait_seconds == 600
        AgentLimits(prompt_wait_seconds=MAX_PROMPT_WAIT_SECONDS)
        for value in (-1, MAX_PROMPT_WAIT_SECONDS + 1):
            with pytest.raises(ValidationError):
                AgentLimits(prompt_wait_seconds=value)

    def test_the_default_budget_covers_two_prompts_that_each_waited_to_be_shown(self) -> None:
        """#145, D37: a queued prompt takes up to its queue wait and then its own time. A budget
        that cannot hold two of them lets the reply deadline run again mid-prompt, and D35 takes
        the prompt down: the longer wait would be cosmetic. Killed by: the old default of 300."""
        longest = (MAX_PROMPT_TIMEOUT + PROMPT_QUEUE_WAIT).total_seconds()

        assert AgentLimits().prompt_wait_seconds >= 2 * longest

    def test_a_tool_that_waits_for_the_user_needs_its_own_bound(self) -> None:
        async def handler(arguments: Nothing) -> str:
            return ""

        with pytest.raises(InvalidValueError, match="needs its own timeout"):
            ToolRegistry().register(
                ToolName("decide"),
                "x",
                Nothing,
                handler,
                waits_for_user=True,
            )
