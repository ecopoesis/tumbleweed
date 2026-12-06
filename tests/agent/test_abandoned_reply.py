"""A reply that ends while a prompt waits takes the prompt down (#189, D35).

The real chain: a fake model asks for access, the real tools, task session, link and broker daemon
(the real `ShellPrompts`), and a `FakeShell` where the prompt is shown. The reply is then cancelled
by the user, or timed out, or failed, and what the broker did with the prompt is read from the
shell, the database and the audit log. The user's late Allow is sent from the same connection the
real shell would use.
"""

import asyncio
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass

import pytest

from tests.agent.broker_thread import BrokerThread
from tests.agent.support import ManualDispatcher, Rig, make_rig
from tests.broker.fake_shell import FakeShell, answer
from tumbleweed.agent.access import register_access_tools
from tumbleweed.agent.broker_link import BrokerLink
from tumbleweed.agent.fake import FakeToolCall, FakeTurn
from tumbleweed.agent.limits import AgentLimits
from tumbleweed.agent.tasks import TaskSession
from tumbleweed.agent.tools import ToolRegistry
from tumbleweed.broker.audit import GrantDecision
from tumbleweed.broker.client import BrokerClient
from tumbleweed.core.ids import RunId, TaskId
from tumbleweed.ipc.broker_messages import Refused
from tumbleweed.ipc.prompt_messages import (
    AllowDecision,
    PromptAnswered,
    PromptsCancelled,
    ShowPrompt,
)

WAIT = 15.0


def asks_for_the_photos(home: str) -> FakeTurn:
    return FakeTurn(
        tool_calls=(
            FakeToolCall(
                name="request_access",
                input={"kind": "read", "path": home, "reason": "to look"},
            ),
        )
    )


@dataclass
class World:
    broker: BrokerThread
    link: BrokerLink
    shell: FakeShell
    tasks: TaskSession
    registry: ToolRegistry
    dispatcher: ManualDispatcher

    def wait_for(self, condition: Callable[[], bool]) -> None:
        deadline = time.monotonic() + WAIT
        while not condition():
            assert time.monotonic() < deadline, "the condition was not met in time"
            time.sleep(0.01)

    def shown(self) -> ShowPrompt:
        self.wait_for(lambda: bool(self.shell.shown))
        return self.shell.shown[0]

    def late_allow(self, shown: ShowPrompt) -> PromptAnswered | Refused:
        decision = AllowDecision(kind="allow", scope="task", picked=None)

        async def send(client: BrokerClient) -> PromptAnswered | Refused:
            return await answer(client, shown.prompt, decision)

        return asyncio.run(self.link.call(send, deadline=10))

    def grants(self) -> int:
        return len(self.broker.rig.rows("select id from grants"))

    def decisions(self) -> list[tuple[str, str | None]]:
        return [(each.outcome, each.reason) for each in self.broker.rig.audit_of(GrantDecision)]


@contextmanager
def world() -> Iterator[World]:
    broker = BrokerThread(ask_shell=True)
    shell = FakeShell()
    link = broker.link(handler=shell)
    dispatcher = ManualDispatcher()
    tasks = TaskSession(link, dispatcher)
    registry = ToolRegistry()
    register_access_tools(registry, tasks, link)
    try:
        yield World(broker, link, shell, tasks, registry, dispatcher)
    finally:
        broker.stop()


@contextmanager
def reply_asking(w: World, limits: AgentLimits | None = None) -> Iterator[Rig]:
    script = [asks_for_the_photos(str(w.broker.rig.home / "Photos")), FakeTurn(chunks=("done",))]
    with make_rig(
        script, registry=w.registry, dispatcher=w.dispatcher, tasks=w.tasks, limits=limits
    ) as rig:
        rig.controller.send("look at my photos")
        yield rig


def test_a_reply_the_user_cancels_takes_its_prompt_down_and_a_late_allow_grants_nothing() -> None:
    with world() as w, reply_asking(w) as rig:
        shown = w.shown()

        rig.controller.cancel()
        w.wait_for(lambda: w.shell.closed == [shown.prompt])
        late = w.late_allow(shown)

        assert isinstance(late, Refused)
        assert late.reason == "unknown_prompt"
        assert w.grants() == 0
        assert w.decisions() == [("denied", "request_cancelled")]  # not the user's "user_denied"


def test_a_new_session_mid_prompt_takes_the_prompt_down_and_a_late_allow_grants_nothing() -> None:
    with world() as w, reply_asking(w) as rig:
        shown = w.shown()

        rig.controller.cancel()  # what the shell's new_session does first,
        w.tasks.end_session()  # then the lineage ends the task at once
        w.wait_for(lambda: w.shell.closed == [shown.prompt])
        late = w.late_allow(shown)

        assert isinstance(late, Refused)
        assert late.reason == "unknown_prompt"
        assert w.grants() == 0
        assert [outcome for outcome, _ in w.decisions()] == ["denied"]


def test_a_reply_that_times_out_takes_its_prompt_down_and_a_late_allow_grants_nothing() -> None:
    limits = AgentLimits(reply_timeout_seconds=4, prompt_wait_seconds=0)  # no pause: it times out
    with world() as w, reply_asking(w, limits) as rig:
        shown = w.shown()

        w.dispatcher.run_until(lambda: not rig.controller.busy)  # the reply failed by its timeout
        w.wait_for(lambda: w.shell.closed == [shown.prompt])
        late = w.late_allow(shown)

        assert "took longer" in (rig.last_reply()[2] or "")  # it was the timeout, not a cancel
        assert isinstance(late, Refused)
        assert w.grants() == 0
        assert w.decisions() == [("denied", "request_cancelled")]


def test_an_answer_before_the_cancel_is_a_grant_and_a_reply_that_finishes_sends_no_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[object] = []
    real = BrokerClient.cancel_prompts

    async def counting(self: BrokerClient, task: TaskId, run: RunId) -> PromptsCancelled:
        sent.append((task, run))
        return await real(self, task, run)

    monkeypatch.setattr(BrokerClient, "cancel_prompts", counting)
    with world() as w, reply_asking(w) as rig:
        shown = w.shown()
        decision = AllowDecision(kind="allow", scope="task", picked=None)

        async def send(client: BrokerClient) -> object:
            return await answer(client, shown.prompt, decision)

        asyncio.run(w.link.call(send, deadline=10))
        w.dispatcher.run_until(lambda: not rig.controller.busy)

        assert rig.last_reply()[0] == "done"
        assert w.grants() == 1
        assert w.shell.closed == []
        assert sent == []  # a reply that finished has nothing to cancel
        assert w.decisions() == [("granted", None)]


def test_a_chat_that_never_used_the_broker_does_not_connect_to_it_when_cancelled() -> None:
    with world() as w:
        script = [FakeTurn(chunks=("hello",))]
        with make_rig(script, registry=w.registry, dispatcher=w.dispatcher, tasks=w.tasks) as rig:
            rig.controller.send("hi")
            rig.controller.cancel()
            w.dispatcher.drain()

        assert w.tasks.current is None
        # The link starts on its first call: a chat that never needed the broker never made one.
        assert w.link._thread is None  # noqa: SLF001
