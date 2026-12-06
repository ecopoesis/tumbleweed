"""The notices of the broker in the shell (#167, I5): our sentence per reason, the tool's name as
plain capped text, bounded and deduplicated, with no GTK; and the handler's end of the protocol."""

import asyncio

import pytest

from tests.ipc.bounded import run
from tests.ipc.helpers import next_connection
from tests.shell.prompt_support import Clock, FakeView, Timers
from tests.shell.test_broker_prompts import MainThread
from tumbleweed.core.ids import TaskId, ToolId
from tumbleweed.ipc.client import connect
from tumbleweed.ipc.connection import Connection
from tumbleweed.ipc.errors import ErrorCode, RemoteError
from tumbleweed.ipc.messages import RequestBody, ResponseBody, Role
from tumbleweed.ipc.prompt_messages import GrantNoticeReason, NoticeShown, ShowNotice
from tumbleweed.ipc.server import IpcServer
from tumbleweed.ipc.sockdir import SocketPath
from tumbleweed.shell.broker_prompts import BrokerPrompts
from tumbleweed.shell.viewmodel.notices import (
    MAX_SHOWN,
    NoticeController,
    NoticeLine,
    notice_text,
)
from tumbleweed.shell.viewmodel.prompts import MAX_TITLE_SHOWN

REASONS: tuple[GrantNoticeReason, ...] = (
    "new_version",
    "not_user_triggered",
    "taint_conflict",
    "protected_place",
)


def show(
    reason: GrantNoticeReason = "new_version", *, tool: ToolId | None = None, name: str = "Viewer"
) -> ShowNotice:
    return ShowNotice(
        kind="show_notice",
        task=TaskId.new(),
        tool=tool or ToolId.new(),
        tool_name=name,
        reason=reason,
    )


class Lines:
    def __init__(self) -> None:
        self.shown: tuple[NoticeLine, ...] = ()

    def present(self, lines: tuple[NoticeLine, ...]) -> None:
        self.shown = lines


def test_each_reason_has_its_own_fixed_sentence_that_names_no_path_and_no_tool() -> None:
    texts = [notice_text(reason) for reason in REASONS]

    assert len(set(texts)) == len(REASONS)
    assert all(text and "/" not in text and "taint" not in text.lower() for text in texts)


def test_the_tool_name_is_one_plain_capped_line_and_the_sentence_is_ours() -> None:
    view = Lines()
    controller = NoticeController(view)
    hostile = "Grant\u202eevil\n<b>x</b> " + "n" * 30

    assert controller.offer(show("taint_conflict", name=hostile))

    (line,) = view.shown
    assert line.text == notice_text("taint_conflict")
    assert "\u202e" not in line.tool_name
    assert "\n" not in line.tool_name
    assert len(line.tool_name) <= MAX_TITLE_SHOWN
    assert line.tool_name.endswith("n" * 30)
    assert "<b>" in line.tool_name  # literal text: markup is never interpreted (labels set_text)


def test_a_repeat_is_dropped_and_another_reason_or_tool_is_not() -> None:
    view = Lines()
    controller = NoticeController(view)
    tool = ToolId.new()

    first = show("new_version", tool=tool)
    assert controller.offer(first)
    assert not controller.offer(first)
    assert controller.offer(show("not_user_triggered", tool=tool))
    assert controller.offer(show("new_version"))

    assert len(view.shown) == 3


def test_only_the_newest_few_are_kept() -> None:
    view = Lines()
    controller = NoticeController(view)
    first = show()

    controller.offer(first)
    for _ in range(MAX_SHOWN):
        controller.offer(show())

    assert len(view.shown) == MAX_SHOWN
    assert all(line.tool != first.tool for line in view.shown)
    assert controller.offer(first)  # forgotten, so it can be told again


def test_the_taint_sentence_says_what_to_do_and_the_version_one_is_not_about_age() -> None:
    assert "new task" in notice_text("taint_conflict")
    assert "earlier" not in notice_text("new_version")


def test_the_lines_of_a_task_go_when_it_ends() -> None:
    view = Lines()
    controller = NoticeController(view)
    ended, kept = show(), show("protected_place")
    controller.offer(ended)
    controller.offer(kept)

    controller.task_ended(ended.task)

    assert [line.task for line in view.shown] == [kept.task]


def test_two_tasks_with_the_same_tool_and_reason_each_keep_their_line() -> None:
    view = Lines()
    controller = NoticeController(view)
    tool = ToolId.new()
    first, second = show("taint_conflict", tool=tool), show("taint_conflict", tool=tool)

    assert controller.offer(first)
    assert controller.offer(second)
    assert not controller.offer(first)  # the same task's repeat only
    controller.task_ended(first.task)

    assert [line.task for line in view.shown] == [second.task]


def test_a_dismissed_notice_goes_and_clear_empties() -> None:
    view = Lines()
    controller = NoticeController(view)
    one, two = show(), show("protected_place")
    controller.offer(one)
    controller.offer(two)

    controller.dismiss(one.task, one.tool, one.reason)
    assert [line.tool for line in view.shown] == [two.tool]
    controller.clear()
    assert view.shown == ()


class Broker:
    async def __call__(self, request: RequestBody, connection: Connection, /) -> ResponseBody:
        raise AssertionError("the shell sends the broker nothing here")


class TestTheHandler:
    def make(self, *, with_notices: bool) -> tuple[BrokerPrompts, Lines, MainThread]:
        clock = Clock()
        lines, main = Lines(), MainThread()
        handler = BrokerPrompts(
            FakeView(),
            main,
            Timers(clock),
            clock,
            notices=NoticeController(lines) if with_notices else None,
        )
        return handler, lines, main

    def test_a_notice_is_taken_on_the_main_thread_and_acknowledged(
        self, sock_path: SocketPath
    ) -> None:
        async def scenario() -> None:
            handler, lines, main = self.make(with_notices=True)
            try:
                async with IpcServer(sock_path, Broker(), role=Role.BROKER) as server:
                    client = await connect(sock_path, handler, role=Role.SHELL)
                    try:
                        to_shell = await next_connection(server)
                        message = show("protected_place", name="Viewer")

                        answer = await to_shell.call(message, NoticeShown)

                        assert isinstance(answer, NoticeShown)
                        assert [(line.tool, line.reason) for line in lines.shown] == [
                            (message.tool, "protected_place")
                        ]
                    finally:
                        await client.close()
            finally:
                main.stop()

        run(scenario)

    def test_the_lines_go_when_the_connection_drops(self, sock_path: SocketPath) -> None:
        async def scenario() -> None:
            handler, lines, main = self.make(with_notices=True)
            try:
                async with IpcServer(sock_path, Broker(), role=Role.BROKER) as server:
                    client = await connect(sock_path, handler, role=Role.SHELL)
                    to_shell = await next_connection(server)
                    await to_shell.call(show(), NoticeShown)
                    assert lines.shown

                    await client.close()
                    async with asyncio.timeout(5):
                        while lines.shown:  # noqa: ASYNC110  (bounded)
                            await asyncio.sleep(0.01)
            finally:
                main.stop()

        run(scenario)

    def test_a_shell_with_no_place_for_notices_refuses_them(self, sock_path: SocketPath) -> None:
        async def scenario() -> None:
            handler, _lines, main = self.make(with_notices=False)
            try:
                async with IpcServer(sock_path, Broker(), role=Role.BROKER) as server:
                    client = await connect(sock_path, handler, role=Role.SHELL)
                    try:
                        to_shell = await next_connection(server)

                        with pytest.raises(RemoteError) as caught:
                            await to_shell.call(show(), NoticeShown)

                        assert caught.value.code is ErrorCode.UNSUPPORTED_REQUEST
                    finally:
                        await client.close()
            finally:
                main.stop()

        run(scenario)
