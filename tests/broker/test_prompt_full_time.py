"""A prompt that waited behind another gets its own full time from when it is shown (#145, D25).

`ShellPrompts` by itself, over a bare IPC pair, with small real times: the broker's two stages (a
wait to be shown, then the user's time from the moment the *broker* hears that it is), the absolute
cap, and who may say "shown". `displayed` is what the daemon's handler of `PromptDisplayed` calls.
"""

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator
from datetime import timedelta

import pytest

from tests.broker.fake_shell import FakeShell
from tests.broker.rig import short_directory
from tests.broker.test_shellprompts_direct import _noop, prompt
from tests.ipc.helpers import next_connection
from tumbleweed.broker.grants import GrantScope
from tumbleweed.broker.owner import Owner
from tumbleweed.broker.prompts import Allowed, Denied
from tumbleweed.broker.shellprompts import ShellPrompts
from tumbleweed.core.errors import InvalidValueError
from tumbleweed.core.ids import PromptId
from tumbleweed.ipc.client import connect
from tumbleweed.ipc.messages import Role
from tumbleweed.ipc.server import IpcServer
from tumbleweed.ipc.sockdir import SocketDirectory

TIMEOUT = 0.6  # the user's time once shown
QUEUE = 1.0  # the most it waits to be shown
SLACK = 0.25


@contextlib.asynccontextmanager
async def rig() -> AsyncIterator[tuple[ShellPrompts, FakeShell]]:
    with short_directory() as directory:
        socket = SocketDirectory(directory, create=True).socket_path("direct")
        shell = FakeShell()
        shell.auto_display = False  # it waits behind another prompt: the test says when it is up
        prompts = ShellPrompts(
            timeout=timedelta(seconds=TIMEOUT), queue_wait=timedelta(seconds=QUEUE)
        )
        async with (
            IpcServer(socket, _noop, role=Role.BROKER) as server,
            await connect(socket, shell, role=Role.SHELL),
        ):
            prompts.attach(Owner(1), await next_connection(server))
            yield prompts, shell
            await prompts.close()


def test_a_prompt_shown_late_gets_its_own_full_time_from_when_it_is_shown() -> None:
    async def scenario() -> None:
        async with rig() as (prompts, shell):
            started = time.monotonic()
            asking = asyncio.create_task(prompts.ask(prompt(), Owner(1)))
            shown = await shell.next_prompt()
            await asyncio.sleep(TIMEOUT + 0.2)  # behind another prompt, past the user's time
            assert not asking.done()  # not denied by a clock that began at the send
            assert prompts.displayed(Owner(1), shown.prompt)
            await asyncio.sleep(TIMEOUT - 0.25)  # most of its own time
            assert not asking.done()
            assert prompts.answer(Owner(1), shown.prompt, Allowed(scope=GrantScope.TASK))

            assert isinstance(await asking, Allowed)
            assert time.monotonic() - started > TIMEOUT  # it outlived the time from the send

    asyncio.run(asyncio.wait_for(scenario(), 20))


def test_its_time_is_counted_from_when_the_broker_hears_it_not_from_the_send() -> None:
    async def scenario() -> None:
        async with rig() as (prompts, shell):
            asking = asyncio.create_task(prompts.ask(prompt(), Owner(1)))
            shown = await shell.next_prompt()
            await asyncio.sleep(0.5)
            assert prompts.displayed(Owner(1), shown.prompt)
            heard = time.monotonic()

            answer = await asking

            assert answer == Denied(reason="prompt_timeout")
            assert TIMEOUT - 0.05 <= time.monotonic() - heard <= TIMEOUT + SLACK
            await shell.wait_closed()  # the shell is told to take it down
            assert shell.closed == [shown.prompt]

    asyncio.run(asyncio.wait_for(scenario(), 20))


def test_a_prompt_never_shown_is_denied_not_shown_at_the_queue_wait_and_taken_down() -> None:
    async def scenario() -> None:
        async with rig() as (prompts, shell):
            started = time.monotonic()
            asking = asyncio.create_task(prompts.ask(prompt(), Owner(1)))
            shown = await shell.next_prompt()

            answer = await asking

            assert answer == Denied(reason="prompt_not_shown")
            assert QUEUE - 0.05 <= time.monotonic() - started <= QUEUE + SLACK
            await shell.wait_closed()
            assert shell.closed == [shown.prompt]
            # A late Allow grants nothing (D35): the prompt is gone.
            assert not prompts.answer(Owner(1), shown.prompt, Allowed(scope=GrantScope.TASK))

    asyncio.run(asyncio.wait_for(scenario(), 20))


def test_shown_at_the_last_moment_the_whole_wait_is_still_within_the_cap() -> None:
    async def scenario() -> None:
        async with rig() as (prompts, shell):
            started = time.monotonic()
            asking = asyncio.create_task(prompts.ask(prompt(), Owner(1)))
            shown = await shell.next_prompt()
            await asyncio.sleep(QUEUE - 0.15)
            assert prompts.displayed(Owner(1), shown.prompt)

            answer = await asking

            assert answer == Denied(reason="prompt_timeout")
            assert time.monotonic() - started <= QUEUE + TIMEOUT + SLACK  # the absolute cap

    asyncio.run(asyncio.wait_for(scenario(), 20))


def test_a_second_shown_for_the_same_prompt_does_not_extend_anything() -> None:
    async def scenario() -> None:
        async with rig() as (prompts, shell):
            asking = asyncio.create_task(prompts.ask(prompt(), Owner(1)))
            shown = await shell.next_prompt()
            assert prompts.displayed(Owner(1), shown.prompt)
            heard = time.monotonic()
            await asyncio.sleep(0.35)
            assert not prompts.displayed(Owner(1), shown.prompt)  # once per prompt
            assert not prompts.displayed(Owner(1), shown.prompt)

            assert await asking == Denied(reason="prompt_timeout")
            assert time.monotonic() - heard <= TIMEOUT + SLACK  # not 0.35 s later

    asyncio.run(asyncio.wait_for(scenario(), 20))


def test_a_shown_from_another_connection_or_for_an_unknown_prompt_changes_nothing() -> None:
    async def scenario() -> None:
        async with rig() as (prompts, shell):
            started = time.monotonic()
            asking = asyncio.create_task(prompts.ask(prompt(), Owner(1)))
            shown = await shell.next_prompt()
            await asyncio.sleep(0.2)

            assert not prompts.displayed(Owner(2), shown.prompt)  # not the owner
            assert not prompts.displayed(Owner(1), PromptId.new())  # nothing by that id

            assert await asking == Denied(reason="prompt_not_shown")  # still at the queue wait
            assert time.monotonic() - started <= QUEUE + SLACK

    asyncio.run(asyncio.wait_for(scenario(), 20))


def test_a_shown_after_the_prompt_ended_finds_nothing() -> None:
    async def scenario() -> None:
        async with rig() as (prompts, shell):
            asking = asyncio.create_task(prompts.ask(prompt(), Owner(1)))
            shown = await shell.next_prompt()
            assert prompts.answer(Owner(1), shown.prompt, Denied(reason="user_denied"))
            await asking
            assert not prompts.displayed(Owner(1), shown.prompt)

    asyncio.run(asyncio.wait_for(scenario(), 20))


def test_a_cancel_still_takes_down_a_prompt_that_waits_unshown() -> None:
    async def scenario() -> None:
        async with rig() as (prompts, shell):
            queued = prompt()
            asking = asyncio.create_task(prompts.ask(queued, Owner(1)))
            shown = await shell.next_prompt()

            assert prompts.cancel(Owner(1), queued.task, queued.run) == 1

            assert await asking == Denied(reason="request_cancelled", prompt=shown.prompt)
            await shell.wait_closed()
            assert not prompts.displayed(Owner(1), shown.prompt)  # a late "shown" finds nothing
            assert not prompts.answer(Owner(1), shown.prompt, Allowed(scope=GrantScope.TASK))

    asyncio.run(asyncio.wait_for(scenario(), 20))


def test_a_shown_after_the_queue_wait_but_before_the_callback_runs_changes_nothing() -> None:
    """The loop can be late: the stage's deadline has passed by the clock but its callback has not
    run. The cap rests on `displayed` judging by the clock. Killed by: dropping that check."""

    async def scenario() -> None:
        async with rig() as (prompts, shell):
            loop = asyncio.get_running_loop()
            asking = asyncio.create_task(prompts.ask(prompt(), Owner(1)))
            shown = await shell.next_prompt()
            real = loop.time
            loop.time = lambda: real() + QUEUE + 1  # type: ignore[method-assign]  # a late loop
            try:
                assert not prompts.displayed(Owner(1), shown.prompt)
            finally:
                loop.time = real  # type: ignore[method-assign]
            assert await asking == Denied(reason="prompt_not_shown")

    asyncio.run(asyncio.wait_for(scenario(), 20))


def test_the_queue_wait_must_be_positive_and_bounded() -> None:
    for bad in (timedelta(0), timedelta(seconds=-1), timedelta(hours=2)):
        with pytest.raises(InvalidValueError):
            ShellPrompts(timeout=timedelta(seconds=60), queue_wait=bad)
