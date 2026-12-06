"""`ShellPrompts.cancel` by itself (#189, D35): whose prompts it takes down, and what a late answer
finds. Over a bare IPC pair."""

import asyncio
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Final, final

import pytest

from tests.broker.fake_shell import FakeShell
from tests.broker.rig import short_directory
from tests.ipc.helpers import next_connection
from tumbleweed.broker import shellprompts
from tumbleweed.broker.capabilities import NetFull
from tumbleweed.broker.grants import GrantScope
from tumbleweed.broker.owner import Owner
from tumbleweed.broker.prompts import Allowed, CrossingSubject, Denied, GrantPrompt, PromptAnswer
from tumbleweed.broker.shellprompts import ShellPrompts
from tumbleweed.core.ids import RunId, TaskId
from tumbleweed.ipc.client import connect
from tumbleweed.ipc.connection import Connection
from tumbleweed.ipc.messages import RequestBody, ResponseBody, Role
from tumbleweed.ipc.server import IpcServer
from tumbleweed.ipc.sockdir import SocketDirectory

CANCELLED: Final = "request_cancelled"
MINE = Owner(1)
OTHER = Owner(2)


def net(task: TaskId, run: RunId) -> GrantPrompt:
    return GrantPrompt(
        task=task,
        run=run,
        capability=NetFull(),
        scopes=frozenset({GrantScope.ONCE, GrantScope.TASK}),
        reason="x",
    )


def crossing(task: TaskId) -> GrantPrompt:
    return GrantPrompt(
        task=task,
        run=RunId.new(),  # the broker's own: the requester's run is not in a connect_tools request
        crossing=CrossingSubject(from_name="a", from_effect="fs", to_name="b", to_effect="net"),
        scopes=frozenset({GrantScope.ONCE}),
        reason="",
    )


async def _noop(request: RequestBody, connection: Connection, /) -> ResponseBody:
    raise AssertionError("the broker end serves nothing in these tests")


@final
class Bench:
    """Two owners on one connection, which is enough: the owner is what separates them."""

    def __init__(self, shell: FakeShell, prompts: ShellPrompts, connection: Connection) -> None:
        self.shell = shell
        self.prompts = prompts
        self.connection = connection

    async def asking(
        self, prompt: GrantPrompt, owner: Owner = MINE
    ) -> "asyncio.Task[PromptAnswer]":
        pending = asyncio.create_task(self.prompts.ask(prompt, owner))
        await self.shell.next_prompt()
        return pending


@asynccontextmanager
async def bench() -> AsyncIterator[Bench]:
    with short_directory() as directory:
        socket = SocketDirectory(directory, create=True).socket_path("direct")
        shell = FakeShell()
        prompts = ShellPrompts(timeout=timedelta(seconds=60))
        async with (
            IpcServer(socket, _noop, role=Role.BROKER) as server,
            await connect(socket, shell, role=Role.SHELL),
        ):
            connection = await next_connection(server)
            prompts.attach(MINE, connection)
            prompts.attach(OTHER, connection)
            yield Bench(shell, prompts, connection)
            await prompts.close()


def run(scenario: Callable[[Bench], Coroutine[object, object, None]]) -> None:
    async def go() -> None:
        async with bench() as made:
            await scenario(made)

    asyncio.run(asyncio.wait_for(go(), 20))


def test_a_cancel_answers_the_waiting_ask_and_tells_the_shell_to_take_the_prompt_down() -> None:
    async def scenario(b: Bench) -> None:
        task, work = TaskId.new(), RunId.new()
        pending = await b.asking(net(task, work))
        (shown,) = b.shell.shown

        assert b.prompts.cancel(MINE, task, work) == 1
        answer = await asyncio.wait_for(pending, 5)
        await b.shell.wait_closed()

        assert answer == Denied(reason=CANCELLED, prompt=shown.prompt)
        assert b.shell.closed == [shown.prompt]

    run(scenario)


def test_an_answer_after_the_cancel_finds_no_prompt() -> None:
    async def scenario(b: Bench) -> None:
        task, work = TaskId.new(), RunId.new()
        pending = await b.asking(net(task, work))
        (shown,) = b.shell.shown
        b.prompts.cancel(MINE, task, work)
        await pending

        late = b.prompts.answer(MINE, shown.prompt, Allowed(scope=GrantScope.TASK))

        assert late is False

    run(scenario)


def test_a_cancel_of_another_connection_leaves_the_prompt_waiting_and_answerable() -> None:
    async def scenario(b: Bench) -> None:
        task, work = TaskId.new(), RunId.new()
        pending = await b.asking(net(task, work))
        (shown,) = b.shell.shown

        assert b.prompts.cancel(OTHER, task, work) == 0
        await asyncio.sleep(0.05)

        assert not pending.done()
        assert b.shell.closed == []
        assert b.prompts.answer(MINE, shown.prompt, Allowed(scope=GrantScope.ONCE))
        assert isinstance(await pending, Allowed)

    run(scenario)


def test_a_cancel_of_one_task_or_one_run_leaves_the_others_prompts_alone() -> None:
    async def scenario(b: Bench) -> None:
        task, work = TaskId.new(), RunId.new()
        other_task = await b.asking(net(TaskId.new(), work))  # same run id, another task
        other_run = await b.asking(net(task, RunId.new()))  # same task, another run
        mine = await b.asking(net(task, work))
        theirs, same_task, wanted = (shown.prompt for shown in b.shell.shown)

        assert b.prompts.cancel(MINE, task, work) == 1
        assert (await asyncio.wait_for(mine, 5)).kind == "denied"
        await asyncio.sleep(0.05)

        assert not other_task.done()
        assert not other_run.done()
        assert b.shell.closed == [wanted]
        for each in (theirs, same_task):
            assert b.prompts.answer(MINE, each, Allowed(scope=GrantScope.ONCE))

    run(scenario)


def test_a_crossing_prompt_of_the_task_goes_with_the_cancel_and_another_tasks_does_not() -> None:
    async def scenario(b: Bench) -> None:
        task = TaskId.new()
        ask_crossing = await b.asking(crossing(task))
        elsewhere = await b.asking(crossing(TaskId.new()))

        assert b.prompts.cancel(MINE, task, RunId.new()) == 1

        answer = await asyncio.wait_for(ask_crossing, 5)
        assert isinstance(answer, Denied)
        assert answer.reason == CANCELLED
        assert not elsewhere.done()

    run(scenario)


def test_a_prompt_asked_after_the_cancel_for_the_same_run_is_denied_and_never_shown() -> None:
    async def scenario(b: Bench) -> None:
        task, work = TaskId.new(), RunId.new()

        assert b.prompts.cancel(MINE, task, work) == 0
        answer = await b.prompts.ask(net(task, work), MINE)
        later = await b.asking(net(task, RunId.new()))  # the next reply is asked as usual

        assert answer == Denied(reason="cancelled_unshown")
        assert len(b.shell.shown) == 1  # only the later one
        assert not later.done()

    run(scenario)


def test_a_cancel_of_one_connection_does_not_deny_the_same_run_asked_by_another() -> None:
    async def scenario(b: Bench) -> None:
        task, work = TaskId.new(), RunId.new()
        b.prompts.cancel(OTHER, task, work)

        pending = await b.asking(net(task, work), MINE)

        assert not pending.done()

    run(scenario)


def test_a_task_ending_takes_down_its_prompts_of_every_run_and_no_other_tasks_or_owners() -> None:
    async def scenario(b: Bench) -> None:
        task = TaskId.new()
        first = await b.asking(net(task, RunId.new()))
        second = await b.asking(crossing(task))
        elsewhere = await b.asking(net(TaskId.new(), RunId.new()))
        theirs = await b.asking(net(task, RunId.new()), OTHER)

        assert b.prompts.task_ended(MINE, task) == 2

        for each in (first, second):
            answer = await asyncio.wait_for(each, 5)
            assert isinstance(answer, Denied)
            assert answer.reason == "task_ended"
        await asyncio.sleep(0.05)
        assert not elsewhere.done()
        assert not theirs.done()

    run(scenario)


def test_the_memory_of_cancelled_runs_is_bounded_per_owner_and_the_oldest_goes_first() -> None:
    async def scenario(b: Bench) -> None:
        task = TaskId.new()
        runs = [RunId.new() for _ in range(33)]  # one more than the 32 an owner may have kept
        for each in runs:
            b.prompts.cancel(MINE, task, each)

        assert await b.prompts.ask(net(task, runs[-1]), MINE) == Denied(
            reason="cancelled_unshown"
        )  # kept
        oldest = await b.asking(net(task, runs[0]))  # forgotten: asked as usual
        assert not oldest.done()

    run(scenario)


def test_detaching_an_owner_forgets_its_cancelled_runs() -> None:
    async def scenario(b: Bench) -> None:
        task, work = TaskId.new(), RunId.new()
        b.prompts.cancel(MINE, task, work)

        b.prompts.detach(MINE)
        b.prompts.attach(MINE, b.connection)  # a new connection, which gets the same number here
        pending = await b.asking(net(task, work))

        assert not pending.done()

    run(scenario)


def test_a_cancelled_run_is_forgotten_after_its_time(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario(b: Bench) -> None:
        monkeypatch.setattr(shellprompts, "_CANCELLED_FOR", 0.05)
        task, work = TaskId.new(), RunId.new()
        probe = net(task, work)
        b.prompts.cancel(MINE, task, work)

        async with asyncio.timeout(10):  # bounded: it is the loop's clock that ends the memory
            while b.prompts._is_cancelled(MINE, probe):  # noqa: SLF001, ASYNC110  (no event: a clock)
                await asyncio.sleep(0.01)
        pending = await b.asking(probe)

        assert not pending.done()

    run(scenario)
