"""A reply that ends takes its prompts down, and a late Allow grants nothing (#189, D35).

A real daemon with the real `ShellPrompts`; the shell is a `FakeShell`. The agent's side of the
cancel is `BrokerClient.cancel_prompts`; what makes the agent send it is tested in
`tests/agent/test_abandoned_reply.py`.
"""

import asyncio

import pytest

from tests.broker.fake_shell import FakeShell, allow, deny
from tests.broker.rig import running, until
from tests.ipc.bounded import run
from tumbleweed.broker.audit import GrantDecision
from tumbleweed.broker.client import BrokerClient, BrokerRefused
from tumbleweed.core.ids import RunId, TaskId
from tumbleweed.ipc.broker_messages import GrantOutcome, Refused


async def task_of(client: BrokerClient) -> TaskId:
    return (await client.start_task()).task


async def asking(
    client: BrokerClient, task: TaskId, work: RunId, path: str
) -> "asyncio.Task[GrantOutcome]":
    return asyncio.create_task(client.request_read(task, work, path, "to look"))


def test_a_cancel_takes_the_prompt_down_and_the_request_is_denied_as_cancelled() -> None:
    async def scenario() -> None:
        async with running(ask_shell=True) as rig:
            shell = FakeShell()
            client = await rig.client(handler=shell)
            task, work = await task_of(client), RunId.new()

            pending = await asking(client, task, work, str(rig.home / "Photos"))
            shown = await shell.next_prompt()
            cancelled = await client.cancel_prompts(task, work)
            outcome = await pending
            await shell.wait_closed()

            assert cancelled.count == 1
            assert shell.closed == [shown.prompt]
            assert not outcome.granted
            (entry,) = rig.audit_of(GrantDecision)
            assert (entry.outcome, entry.reason) == ("denied", "request_cancelled")  # not the user
            assert rig.rows("select count(*) from grants") == [(0,)]

    run(scenario)


def test_an_allow_that_comes_after_the_cancel_grants_nothing() -> None:
    async def scenario() -> None:
        async with running(ask_shell=True) as rig:
            shell = FakeShell()
            client = await rig.client(handler=shell)
            task, work = await task_of(client), RunId.new()

            pending = await asking(client, task, work, str(rig.home / "Photos"))
            shown = await shell.next_prompt()
            await client.cancel_prompts(task, work)
            await pending
            late = await allow(client, shown, scope="task")

            assert isinstance(late, Refused)
            assert late.reason == "unknown_prompt"
            assert rig.rows("select count(*) from grants") == [(0,)]
            assert [entry.outcome for entry in rig.audit_of(GrantDecision)] == ["denied"]

    run(scenario)


def test_the_answer_before_the_cancel_is_a_grant_and_the_cancel_does_not_take_it_back() -> None:
    async def scenario() -> None:
        async with running(ask_shell=True) as rig:
            shell = FakeShell()
            client = await rig.client(handler=shell)
            task, work = await task_of(client), RunId.new()

            pending = await asking(client, task, work, str(rig.home / "Photos"))
            shown = await shell.next_prompt()
            await allow(client, shown, scope="task")
            outcome = await pending
            cancelled = await client.cancel_prompts(task, work)

            assert outcome.granted
            assert cancelled.count == 0
            assert shell.closed == []
            assert rig.rows("select count(*) from grants") == [(1,)]
            assert [entry.outcome for entry in rig.audit_of(GrantDecision)] == ["granted"]

    run(scenario)


def test_a_cancel_naming_another_connections_task_is_refused_and_its_prompt_stays() -> None:
    async def scenario() -> None:
        async with running(ask_shell=True) as rig:
            shell = FakeShell()
            client = await rig.client(handler=shell)
            intruder = await rig.client(handler=FakeShell())
            task, work = await task_of(client), RunId.new()

            pending = await asking(client, task, work, str(rig.home / "Photos"))
            shown = await shell.next_prompt()
            with pytest.raises(BrokerRefused) as refusal:
                await intruder.cancel_prompts(task, work)
            assert refusal.value.reason == "unknown_task"
            await asyncio.sleep(0.05)

            assert not pending.done()
            assert shell.closed == []
            await deny(client, shown)
            assert not (await pending).granted

    run(scenario)


def test_a_cancel_for_another_run_or_another_task_leaves_the_prompt_waiting() -> None:
    async def scenario() -> None:
        async with running(ask_shell=True) as rig:
            shell = FakeShell()
            client = await rig.client(handler=shell)
            task, work = await task_of(client), RunId.new()
            elsewhere = await task_of(client)

            pending = await asking(client, task, work, str(rig.home / "Photos"))
            shown = await shell.next_prompt()
            assert (await client.cancel_prompts(task, RunId.new())).count == 0
            assert (await client.cancel_prompts(elsewhere, work)).count == 0
            await asyncio.sleep(0.05)

            assert not pending.done()
            assert shell.closed == []
            await allow(client, shown, scope="once")
            assert (await pending).granted

    run(scenario)


def test_a_cancel_that_arrives_before_the_prompt_is_asked_denies_it_when_it_comes() -> None:
    async def scenario() -> None:
        async with running(ask_shell=True) as rig:
            shell = FakeShell()
            client = await rig.client(handler=shell)
            task, work = await task_of(client), RunId.new()

            assert (await client.cancel_prompts(task, work)).count == 0
            outcome = await client.request_read(task, work, str(rig.home / "Photos"), "to look")

            assert not outcome.granted
            assert shell.shown == []  # the user was never asked
            (entry,) = rig.audit_of(GrantDecision)
            assert entry.reason == "request_cancelled"
            # The next reply of the task is asked as usual.
            again = await asking(client, task, RunId.new(), str(rig.home / "Photos"))
            await deny(client, await shell.next_prompt())
            assert not (await again).granted

    run(scenario)


def test_a_connection_that_ends_while_a_prompt_waits_leaves_no_grant() -> None:
    async def scenario() -> None:
        async with running(ask_shell=True) as rig:
            shell = FakeShell()
            client = await rig.client(handler=shell)
            task, work = await task_of(client), RunId.new()

            pending = await asking(client, task, work, str(rig.home / "Photos"))
            await shell.next_prompt()
            await client.connection.close()
            await asyncio.gather(pending, return_exceptions=True)
            await until(
                lambda: rig.rows("select count(*) from tasks where state = 'live'") == [(0,)]
            )

            assert rig.rows("select count(*) from grants") == [(0,)]
            assert all(entry.outcome != "granted" for entry in rig.audit_of(GrantDecision))

    run(scenario)


def test_ending_the_task_mid_prompt_takes_the_prompt_down_and_a_late_allow_grants_nothing() -> None:
    async def scenario() -> None:
        async with running(ask_shell=True) as rig:
            shell = FakeShell()
            client = await rig.client(handler=shell)
            task = await task_of(client)

            pending = await asking(client, task, RunId.new(), str(rig.home / "Photos"))
            shown = await shell.next_prompt()
            await client.end_task(task)
            outcome = await pending
            await shell.wait_closed()
            late = await allow(client, shown, scope="task")

            assert shell.closed == [shown.prompt]
            assert not outcome.granted
            assert isinstance(late, Refused)
            assert late.reason == "unknown_prompt"
            assert rig.rows("select count(*) from grants") == [(0,)]
            assert [(e.outcome, e.reason) for e in rig.audit_of(GrantDecision)] == [
                ("denied", "task_ended")
            ]

    run(scenario)


def test_another_connections_task_ending_leaves_this_connections_prompt_alone() -> None:
    async def scenario() -> None:
        async with running(ask_shell=True) as rig:
            shell = FakeShell()
            client = await rig.client(handler=shell)
            other = await rig.client(handler=FakeShell())
            task = await task_of(client)
            theirs = await task_of(other)

            pending = await asking(client, task, RunId.new(), str(rig.home / "Photos"))
            shown = await shell.next_prompt()
            await other.end_task(theirs)
            await asyncio.sleep(0.05)

            assert not pending.done()
            assert shell.closed == []
            await allow(client, shown, scope="once")
            assert (await pending).granted

    run(scenario)


def test_a_cancelled_or_ended_crossing_is_refused_and_audited_as_such() -> None:
    from tests.broker.test_connection_prompts import setup_crossing, shown_prompt
    from tumbleweed.broker.audit import ConnectionRefused

    async def scenario() -> None:
        async with running(ask_shell=True) as rig:
            shell = FakeShell()
            client = await rig.client(handler=shell)
            task, producer, sink = await setup_crossing(rig, client, shell)

            pending = asyncio.create_task(client.connect_tools(task, producer, "out", sink, "src"))
            shown = await shown_prompt(shell)
            await client.cancel_prompts(task, RunId.new())  # the reply's run is not the prompt's
            with pytest.raises(BrokerRefused):
                await pending
            late = await allow(client, shown, scope="once")

            assert shell.closed == [shown.prompt]
            assert isinstance(late, Refused)
            (entry,) = rig.audit_of(ConnectionRefused)
            assert entry.reason == "crossing_cancelled"
            assert entry.prompt == shown.prompt

    run(scenario)


def test_a_crossing_whose_task_ends_mid_prompt_is_audited_as_cancelled() -> None:
    from tests.broker.test_connection_prompts import setup_crossing, shown_prompt
    from tumbleweed.broker.audit import ConnectionRefused

    async def scenario() -> None:
        async with running(ask_shell=True) as rig:
            shell = FakeShell()
            client = await rig.client(handler=shell)
            task, producer, sink = await setup_crossing(rig, client, shell)

            pending = asyncio.create_task(client.connect_tools(task, producer, "out", sink, "src"))
            shown = await shown_prompt(shell)
            await client.end_task(task)
            with pytest.raises(BrokerRefused):
                await pending
            late = await allow(client, shown, scope="once")

            assert shell.closed == [shown.prompt]
            assert isinstance(late, Refused)
            (entry,) = rig.audit_of(ConnectionRefused)
            assert entry.reason == "crossing_cancelled"

    run(scenario)
