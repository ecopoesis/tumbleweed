"""The user is told when a grant that exists for a stored tool is not applied to a run (#167).

What is proved: each reason fires from the broker's own selection, once per (tool, reason) in a
task, and only when a grant for that tool exists and was withheld; a run with no verified binding
(`run_code`, a forged binding) names no tool and tells nothing; a sink that fails never fails the
run; and `ShellPrompts.notify` never waits for the shell and holds a bounded number in flight.
"""

import asyncio
from datetime import timedelta

import pytest

from tests.broker.fake_shell import FakeShell
from tests.broker.rig import running, short_directory
from tests.broker.stored import draft_text, origin_of, run_tool
from tests.broker.test_tool_runs import grant_for_tool, opened_tool
from tests.ipc.bounded import run
from tests.ipc.helpers import next_connection
from tests.tools.support import draft
from tumbleweed.broker import service, shellprompts
from tumbleweed.broker.client import BrokerRefused
from tumbleweed.broker.owner import Owner
from tumbleweed.broker.policy import NoticeReason, ToolNotice
from tumbleweed.broker.shellprompts import ShellPrompts
from tumbleweed.core.ids import RunId, TaskId, ToolId, ToolInstanceId
from tumbleweed.ipc.broker_messages import MODEL_ORIGIN
from tumbleweed.ipc.client import connect
from tumbleweed.ipc.connection import Connection
from tumbleweed.ipc.messages import RequestBody, ResponseBody, Role, serves
from tumbleweed.ipc.prompt_messages import NoticeShown, ShowNotice
from tumbleweed.ipc.server import IpcServer
from tumbleweed.ipc.sockdir import SocketDirectory
from tumbleweed.shell.viewmodel.notices import notice_text


class Recording:
    """A notice sink that keeps what it was told."""

    def __init__(self) -> None:
        self.told: list[tuple[Owner, TaskId, ToolId, NoticeReason, str]] = []
        self.explode = False
        self.drop = False  # refuse notices, as a full or absent shell does

    def notify(self, owner: Owner, task: TaskId, notice: ToolNotice, tool_name: str, /) -> bool:
        if self.explode:
            raise RuntimeError("the sink broke")
        if self.drop:
            return False
        self.told.append((owner, task, notice.tool, notice.reason, tool_name))
        return True

    def reasons(self) -> list[NoticeReason]:
        return [reason for _o, _t, _tool, reason, _n in self.told]


class TestWhenItFires:
    def test_a_new_version_is_told_once_with_the_brokers_name_of_the_tool(self) -> None:
        async def scenario() -> None:
            sink = Recording()
            async with running(notices=sink) as rig:
                client = await rig.client()
                task, first = await opened_tool(client)
                await grant_for_tool(rig, client, task, first)
                saver = (await client.start_task()).task
                await client.save_tool(
                    saver, draft_text(draft(name="Refined")), tool=first.summary.tool
                )
                second_task = (await client.start_task()).task
                second = await client.open_tool(second_task, first.summary.tool)

                await run_tool(client, second_task, origin_of(second))
                await run_tool(client, second_task, origin_of(second))
                await run_tool(client, task, origin_of(first))  # granted: nothing to tell

                ((_owner, told_task, tool, reason, name),) = sink.told
                assert (told_task, tool, reason) == (
                    second_task,
                    first.summary.tool,
                    NoticeReason.NEW_VERSION,
                )
                assert name == second.summary.name

        run(scenario)

    def test_an_older_version_still_open_is_told_when_a_newer_one_holds_the_grant(self) -> None:
        async def scenario() -> None:
            sink = Recording()
            async with running(notices=sink) as rig:
                client = await rig.client()
                task, first = await opened_tool(client)  # keeps version 1 open
                saver = (await client.start_task()).task
                await client.save_tool(
                    saver, draft_text(draft(name="Refined")), tool=first.summary.tool
                )
                newer_task = (await client.start_task()).task
                newer = await client.open_tool(newer_task, first.summary.tool)
                await grant_for_tool(rig, client, newer_task, newer)

                await run_tool(client, task, origin_of(first))

                assert newer.summary.version == 2
                assert sink.reasons() == [NoticeReason.NEW_VERSION]
                assert notice_text("new_version")  # neutral: true for an older version too
                assert "earlier" not in notice_text("new_version")
                assert "newer" not in notice_text("new_version")

        run(scenario)

    def test_a_run_a_connection_started_is_told_once_per_connection_not_per_task(self) -> None:
        async def scenario() -> None:
            sink = Recording()
            async with running(notices=sink) as rig:
                client = await rig.client()
                task, opened = await opened_tool(client)
                await grant_for_tool(rig, client, task, opened)
                other = (await client.start_task()).task
                again = await client.open_tool(other, opened.summary.tool)

                await run_tool(client, task, origin_of(opened, trigger="model"))
                await run_tool(client, other, origin_of(again, trigger="model"))

                assert sink.reasons() == [NoticeReason.NOT_USER_TRIGGERED]

        run(scenario)

    def test_a_run_the_user_did_not_start_is_told_but_run_code_is_not(self) -> None:
        async def scenario() -> None:
            sink = Recording()
            async with running(notices=sink) as rig:
                client = await rig.client()
                task, opened = await opened_tool(client)
                await grant_for_tool(rig, client, task, opened)

                await run_tool(client, task, MODEL_ORIGIN, payload="print(1)", command=("python3",))
                assert sink.told == []  # no binding: no tool to name, so no notice (#167)
                await run_tool(client, task, origin_of(opened, trigger="model"))

                assert sink.reasons() == [NoticeReason.NOT_USER_TRIGGERED]
                assert sink.told[0][2] == opened.summary.tool

        run(scenario)

    def test_a_grant_withheld_for_a_taint_conflict_is_told(self) -> None:
        async def scenario() -> None:
            sink = Recording()
            async with running(notices=sink) as rig:
                client = await rig.client()
                task, opened = await opened_tool(client)
                await grant_for_tool(rig, client, task, opened)
                network = (await client.start_task()).task
                again = await client.open_tool(network, opened.summary.tool)
                rig.prompts.allow("task")
                assert (await client.request_network(network, RunId.new(), "x")).granted

                await run_tool(client, network, origin_of(again))

                assert sink.reasons() == [NoticeReason.TAINT_CONFLICT]

        run(scenario)

    def test_nothing_is_told_for_a_tool_with_no_grant_or_a_grant_that_applied(self) -> None:
        async def scenario() -> None:
            sink = Recording()
            async with running(notices=sink) as rig:
                client = await rig.client()
                task, opened = await opened_tool(client)

                await run_tool(client, task, origin_of(opened))  # no grant: no nagging
                await run_tool(client, task, origin_of(opened, trigger="model"))
                assert sink.told == []
                await grant_for_tool(rig, client, task, opened)
                await run_tool(client, task, origin_of(opened))  # applied
                assert sink.told == []

        run(scenario)

    def test_a_forged_binding_is_refused_and_tells_nothing(self) -> None:
        async def scenario() -> None:
            sink = Recording()
            async with running(notices=sink) as rig:
                client = await rig.client()
                task, opened = await opened_tool(client)
                await grant_for_tool(rig, client, task, opened)

                for forged in (
                    origin_of(opened, instance=ToolInstanceId.new()),
                    origin_of(opened, tool=ToolId.new()),
                ):
                    with pytest.raises(BrokerRefused):
                        await run_tool(client, task, forged)

                assert sink.told == []

        run(scenario)

    def test_a_notice_the_sink_dropped_is_offered_again_by_the_next_run(self) -> None:
        async def scenario() -> None:
            sink = Recording()
            async with running(notices=sink) as rig:
                client = await rig.client()
                task, opened = await opened_tool(client)
                await grant_for_tool(rig, client, task, opened)
                again = origin_of(opened, trigger="model")

                sink.drop = True
                await run_tool(client, task, again)
                assert sink.told == []
                sink.drop = False
                await run_tool(client, task, again)
                await run_tool(client, task, again)

                assert sink.reasons() == [NoticeReason.NOT_USER_TRIGGERED]

        run(scenario)

    def test_a_sink_that_fails_does_not_fail_the_run(self) -> None:
        async def scenario() -> None:
            sink = Recording()
            sink.explode = True
            async with running(notices=sink) as rig:
                client = await rig.client()
                task, opened = await opened_tool(client)
                await grant_for_tool(rig, client, task, opened)

                result = await run_tool(client, task, origin_of(opened, trigger="model"))

                assert result.termination == "exited"
                assert len(rig.sandbox.policies) == 1

        run(scenario)

    def test_a_connection_remembers_a_bounded_number_and_forgets_the_oldest_first(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def scenario() -> None:
            monkeypatch.setattr(service, "MAX_SESSION_NOTICES", 1)
            sink = Recording()
            async with running(notices=sink) as rig:
                client = await rig.client()
                task_a, a = await opened_tool(client)
                await grant_for_tool(rig, client, task_a, a)
                task_b, b = await opened_tool(client)
                await grant_for_tool(rig, client, task_b, b)
                later = (await client.start_task()).task
                a_again = await client.open_tool(later, a.summary.tool)

                await run_tool(client, task_a, origin_of(a, trigger="model"))
                await run_tool(client, task_b, origin_of(b, trigger="model"))  # evicts a's key
                await run_tool(client, later, origin_of(a_again, trigger="model"))

                assert [tool for _o, _t, tool, _r, _n in sink.told] == [
                    a.summary.tool,
                    b.summary.tool,
                    a.summary.tool,
                ]

        run(scenario)

    def test_a_task_remembers_a_bounded_number_of_what_it_told(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def scenario() -> None:
            monkeypatch.setattr(service, "MAX_NOTICES_PER_TASK", 1)
            sink = Recording()
            async with running(notices=sink) as rig:
                client = await rig.client()
                task, opened = await opened_tool(client)
                await grant_for_tool(rig, client, task, opened)
                network = (await client.start_task()).task
                again = await client.open_tool(network, opened.summary.tool)
                rig.prompts.allow("task")
                assert (await client.request_network(network, RunId.new(), "x")).granted

                await run_tool(client, network, origin_of(again))  # taint conflict
                await run_tool(client, network, origin_of(again, trigger="model"))  # not user
                await run_tool(client, network, origin_of(again))  # the first was forgotten

                assert sink.reasons() == [
                    NoticeReason.TAINT_CONFLICT,
                    NoticeReason.NOT_USER_TRIGGERED,
                    NoticeReason.TAINT_CONFLICT,
                ]

        run(scenario)


async def _noop(request: RequestBody, connection: Connection, /) -> ResponseBody:
    raise AssertionError("the broker end serves nothing here")


def notice(reason: NoticeReason = NoticeReason.NEW_VERSION) -> ToolNotice:
    return ToolNotice(tool=ToolId.new(), reason=reason)


class TestShellPromptsNotify:
    def test_a_notice_reaches_the_shell_as_a_show_notice_with_our_fields_only(self) -> None:
        async def scenario() -> None:
            with short_directory() as directory:
                socket = SocketDirectory(directory, create=True).socket_path("direct")
                shell = FakeShell()
                prompts = ShellPrompts(timeout=timedelta(seconds=60))
                async with (
                    IpcServer(socket, _noop, role=Role.BROKER) as server,
                    await connect(socket, shell, role=Role.SHELL),
                ):
                    prompts.attach(Owner(1), await next_connection(server))
                    task, told = TaskId.new(), notice(NoticeReason.PROTECTED_PLACE)

                    assert prompts.notify(Owner(1), task, told, "My tool")
                    async with asyncio.timeout(5):
                        while not shell.notices:  # noqa: ASYNC110  (bounded)
                            await asyncio.sleep(0.01)

                    (shown,) = shell.notices
                    assert (shown.task, shown.tool, shown.tool_name) == (task, told.tool, "My tool")
                    assert shown.reason == "protected_place"

        asyncio.run(asyncio.wait_for(scenario(), 20))

    def test_a_shell_that_never_answers_is_not_waited_for_and_holds_a_bounded_number(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def scenario() -> None:
            monkeypatch.setattr(shellprompts, "_NOTICE_TIMEOUT", timedelta(milliseconds=300))
            with short_directory() as directory:
                socket = SocketDirectory(directory, create=True).socket_path("direct")
                shell = FakeShell()
                shell.hang_notices = True
                prompts = ShellPrompts(timeout=timedelta(seconds=60))
                async with (
                    IpcServer(socket, _noop, role=Role.BROKER) as server,
                    await connect(socket, shell, role=Role.SHELL),
                ):
                    prompts.attach(Owner(1), await next_connection(server))

                    before = asyncio.get_running_loop().time()
                    taken = [
                        prompts.notify(Owner(1), TaskId.new(), notice(), "x") for _ in range(10)
                    ]
                    assert taken == [True] * 4 + [False] * 6  # the rest may be offered again
                    assert asyncio.get_running_loop().time() - before < 0.2  # not awaited

                    await asyncio.sleep(0.1)
                    assert len(shell.notices) == 4
                    await asyncio.sleep(0.5)  # their timeouts pass: room again
                    prompts.notify(Owner(1), TaskId.new(), notice(), "x")
                    await asyncio.sleep(0.1)
                    assert len(shell.notices) == 4 + 1

        asyncio.run(asyncio.wait_for(scenario(), 20))

    def test_detaching_cancels_the_notices_on_their_way_and_leaves_nothing_behind(self) -> None:
        async def scenario() -> None:
            with short_directory() as directory:
                socket = SocketDirectory(directory, create=True).socket_path("direct")
                shell = FakeShell()
                shell.hang_notices = True
                prompts = ShellPrompts(timeout=timedelta(seconds=60))
                async with (
                    IpcServer(socket, _noop, role=Role.BROKER) as server,
                    await connect(socket, shell, role=Role.SHELL),
                ):
                    prompts.attach(Owner(1), await next_connection(server))
                    prompts.notify(Owner(1), TaskId.new(), notice(), "x")
                    await asyncio.sleep(0.1)
                    tasks = [t for t in asyncio.all_tasks() if "_tell" in repr(t.get_coro())]
                    assert len(tasks) == 1

                    prompts.detach(Owner(1))
                    await asyncio.sleep(0.05)
                    prompts.notify(Owner(1), TaskId.new(), notice(), "x")  # after: dropped

                    assert tasks[0].cancelled()
                    assert [t for t in asyncio.all_tasks() if "_tell" in repr(t.get_coro())] == []

        asyncio.run(asyncio.wait_for(scenario(), 20))

    def test_closing_cancels_the_notices_on_their_way(self) -> None:
        async def scenario() -> None:
            with short_directory() as directory:
                socket = SocketDirectory(directory, create=True).socket_path("direct")
                shell = FakeShell()
                shell.hang_notices = True
                prompts = ShellPrompts(timeout=timedelta(seconds=60))
                async with (
                    IpcServer(socket, _noop, role=Role.BROKER) as server,
                    await connect(socket, shell, role=Role.SHELL),
                ):
                    prompts.attach(Owner(1), await next_connection(server))
                    prompts.notify(Owner(1), TaskId.new(), notice(), "x")
                    await asyncio.sleep(0.1)
                    tasks = [t for t in asyncio.all_tasks() if "_tell" in repr(t.get_coro())]
                    assert len(tasks) == 1

                    await prompts.close()
                    await asyncio.sleep(0.05)

                    assert tasks[0].cancelled()

        asyncio.run(asyncio.wait_for(scenario(), 20))

    def test_no_connection_a_closed_one_and_a_name_the_wire_refuses_drop_the_notice(self) -> None:
        async def scenario() -> None:
            prompts = ShellPrompts(timeout=timedelta(seconds=60))
            assert not prompts.notify(Owner(9), TaskId.new(), notice(), "x")  # never attached
            with short_directory() as directory:
                socket = SocketDirectory(directory, create=True).socket_path("direct")
                shell = FakeShell()
                async with (
                    IpcServer(socket, _noop, role=Role.BROKER) as server,
                    await connect(socket, shell, role=Role.SHELL),
                ):
                    prompts.attach(Owner(1), await next_connection(server))
                    prompts.notify(Owner(1), TaskId.new(), notice(), "")  # no name: not on the wire
                    prompts.notify(Owner(1), TaskId.new(), notice(), "n" * 65)
                    await asyncio.sleep(0.2)
                    assert shell.notices == []

        asyncio.run(asyncio.wait_for(scenario(), 20))


class TestNobodyButTheBrokerSendsOne:
    def test_a_notice_sent_to_the_broker_is_refused_and_tells_nothing(self) -> None:
        async def scenario() -> None:
            sink = Recording()
            async with running(notices=sink) as rig:
                client = await rig.client()
                forged = ShowNotice(
                    kind="show_notice",
                    task=TaskId.new(),
                    tool=ToolId.new(),
                    tool_name="x",
                    reason="new_version",
                )

                with pytest.raises(TypeError):  # the shell's end never sends it
                    await client.connection.call(forged, NoticeShown)

                assert ShowNotice not in serves(Role.BROKER)  # and the broker's end refuses it
                assert ShowNotice in serves(Role.SHELL)
                assert sink.told == []

        run(scenario)
