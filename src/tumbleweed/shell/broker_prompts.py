"""What the broker asks the shell: show a prompt, take it down; and the user's answer back (S18).

`BrokerPrompts` is the `RequestHandler` of the shell's end of the broker connection. The broker's
requests arrive on the connection's event loop, which is not the GTK main thread, so each is
marshalled there (`MainThreadDispatcher`) and handled by the `PromptController`; the handler
answers the request as soon as the controller has taken the prompt, and never waits for the user
(a person may take minutes, a handler has seconds). The user's answer is a request of its own,
`AnswerPrompt`, sent back on the connection the prompt arrived on, from the main thread through that
connection's loop. An answer that cannot be sent (the connection ended, the broker refused it
because it had given up) is only logged: the broker denies what it was not answered.

The handler does not decide anything about who may answer: the broker accepts an answer only from
the connection it sent the prompt on, once (`tumbleweed.broker.shellprompts`), and the controller
accepts one only from a click on the prompt that is shown (`tumbleweed.shell.viewmodel.prompts`).
"""

import asyncio
import contextlib
import logging
import threading
import time
from collections.abc import Callable
from datetime import timedelta
from functools import partial
from typing import TYPE_CHECKING, Final, final

from tumbleweed.agent.canvas_events import Scheduler
from tumbleweed.agent.runtime import MainThreadDispatcher
from tumbleweed.core.ids import PromptId, TaskId
from tumbleweed.ipc.broker_messages import Refused
from tumbleweed.ipc.connection import Connection
from tumbleweed.ipc.errors import ErrorCode, IpcError, RequestRefused
from tumbleweed.ipc.messages import RequestBody, Response, ResponseBody
from tumbleweed.ipc.prompt_messages import (
    AnswerPrompt,
    ClosePrompt,
    NoticeShown,
    PromptClosed,
    PromptDecision,
    PromptDisplayed,
    PromptShown,
    ShowNotice,
    ShowPrompt,
)
from tumbleweed.shell.viewmodel.notices import NoticeController
from tumbleweed.shell.viewmodel.prompts import PromptController, PromptView, card_of

if TYPE_CHECKING:
    import concurrent.futures

_log = logging.getLogger(__name__)

_ANSWER_TIMEOUT: Final = timedelta(seconds=10)


async def on_main_thread[T](dispatcher: MainThreadDispatcher, work: Callable[[], T]) -> T:
    """Run `work` on the GTK main thread and wait for what it returns (or raises).

    If the caller is cancelled first the work is skipped when its turn comes, so that a request
    that was given up on does not put a prompt on the screen.
    """
    loop = asyncio.get_running_loop()
    done: asyncio.Future[T] = loop.create_future()

    def deliver(settle: Callable[[], None]) -> None:
        if not done.cancelled():
            settle()

    def run() -> None:
        if done.cancelled():
            return
        try:
            result = work()
        except BaseException as error:  # noqa: BLE001  (handed to the awaiting handler, not lost)
            loop.call_soon_threadsafe(deliver, partial(done.set_exception, error))
        else:
            loop.call_soon_threadsafe(deliver, partial(done.set_result, result))

    dispatcher.post(run)
    return await done


def _log_failure(sent: "concurrent.futures.Future[None]") -> None:
    """A send (an answer, or "it is shown") that failed unforeseen is logged, not lost."""
    if not sent.cancelled() and (error := sent.exception()) is not None:
        _log.error("sending to the broker about a prompt failed", exc_info=error)


@final
class BrokerPrompts:
    """The request handler of the shell's end of the broker connection, with its controller."""

    def __init__(
        self,
        view: PromptView,
        dispatcher: MainThreadDispatcher,
        scheduler: Scheduler,
        clock: Callable[[], float] = time.monotonic,
        titles: Callable[[TaskId], str | None] = lambda _task: None,
        notices: NoticeController | None = None,
    ) -> None:
        self._titles = titles
        self._notices = notices
        self.controller = PromptController(
            view, self._answered, scheduler, clock, on_shown=self._displayed
        )
        self._dispatcher = dispatcher
        # Where each prompt came from, so that its answer goes back on that connection. Main thread.
        self._routes: dict[PromptId, tuple[Connection, asyncio.AbstractEventLoop]] = {}
        self._sending: set[concurrent.futures.Future[None]] = set()
        self._closed = False
        # One watcher per connection that has sent a prompt, on that connection's loop: when the
        # connection ends, its prompts are taken down (nobody is left to answer them). Under a
        # lock: they are made on the loops' threads and cancelled by `close` on the main one.
        self._watchers: dict[Connection, tuple[asyncio.Task[None], asyncio.AbstractEventLoop]] = {}
        self._lock = threading.Lock()

    async def __call__(self, request: RequestBody, connection: Connection, /) -> ResponseBody:
        match request:
            case ShowPrompt():
                loop = asyncio.get_running_loop()
                self._watch(connection, loop)
                taken = await on_main_thread(
                    self._dispatcher, lambda: self._show(request, connection, loop)
                )
                if not taken:
                    return Refused(
                        kind="refused",
                        reason="busy",
                        message="the shell cannot show another prompt",
                    )
                return PromptShown(kind="prompt_shown")
            case ClosePrompt():
                await on_main_thread(self._dispatcher, lambda: self._withdraw(request.prompt))
                return PromptClosed(kind="prompt_closed")
            case ShowNotice():
                if self._notices is None:
                    raise RequestRefused(ErrorCode.UNSUPPORTED_REQUEST, "no place for a notice")
                notices = self._notices
                self._watch(connection, asyncio.get_running_loop())
                await on_main_thread(self._dispatcher, lambda: self._notice(notices, request))
                return NoticeShown(kind="notice_shown")
            case _:
                # The connection's role has already refused what the shell never serves.
                raise RequestRefused(ErrorCode.UNSUPPORTED_REQUEST, "not a shell request")

    def close(self) -> None:
        """The window is closing: take every prompt down, and take no more. Main thread."""
        self._closed = True
        self.controller.close()
        self._routes.clear()
        with self._lock:
            watchers, self._watchers = list(self._watchers.values()), {}
        for task, loop in watchers:
            with contextlib.suppress(RuntimeError):  # the loop is gone: so is the task
                loop.call_soon_threadsafe(task.cancel)

    def _watch(self, connection: Connection, loop: asyncio.AbstractEventLoop) -> None:
        """On the connection's loop: see to it that its prompts do not outlive it."""
        with self._lock:
            if self._closed or connection in self._watchers:
                return
            task = loop.create_task(self._lost_when_closed(connection), name="prompt-watch")
            self._watchers[connection] = (task, loop)

    async def _lost_when_closed(self, connection: Connection) -> None:
        try:
            await connection.wait_closed()
        finally:
            # Also when this task is cancelled (the connection's loop being torn down): then the
            # connection is going too, and its prompts must not stay behind.
            with self._lock:
                self._watchers.pop(connection, None)
            self._dispatcher.post(lambda: self._lost(connection))

    def _lost(self, connection: Connection) -> None:
        """Main thread: the connection ended, so what it asked of the user is not asked any more
        (an Allow now would answer nobody; the broker denied it when the connection went)."""
        gone = [prompt for prompt, (owner, _loop) in self._routes.items() if owner is connection]
        for prompt in gone:
            self._withdraw(prompt)
        if self._notices is not None:
            self._notices.clear()  # nobody is left to be told about, and nothing to act on

    # --- on the main thread ----------------------------------------------------------------

    def _show(
        self, request: ShowPrompt, connection: Connection, loop: asyncio.AbstractEventLoop
    ) -> bool:
        if self._closed or connection.is_closed:
            return False
        card = card_of(request, self._titles(request.task))
        if card.prompt in self._routes:
            return False  # a repeated id: the live prompt keeps its route
        # The route first: `offer` may show the prompt at once, and `_displayed` needs it.
        self._routes[card.prompt] = (connection, loop)
        if not self.controller.offer(card, request.expires_in_ms / 1000, request.queue_ms / 1000):
            self._routes.pop(card.prompt, None)
            return False
        return True

    def _notice(self, notices: NoticeController, request: ShowNotice) -> None:
        if not self._closed:
            notices.offer(request)

    def _withdraw(self, prompt: PromptId) -> None:
        self._routes.pop(prompt, None)
        self.controller.withdraw(prompt)

    def _displayed(self, prompt: PromptId, /) -> None:
        """The prompt just came up (it may have waited): tell the broker, which then gives it its
        own full time (#145). Only logged if it cannot be sent: the broker's cap bounds the wait."""
        route = self._routes.get(prompt)
        if route is None:
            return
        connection, loop = route
        request = PromptDisplayed(kind="prompt_displayed", prompt=prompt)
        try:
            sent = asyncio.run_coroutine_threadsafe(self._send(connection, request), loop)
        except RuntimeError:
            _log.warning("a prompt could not be reported shown: the connection's loop is closed")
            return
        self._sending.add(sent)
        sent.add_done_callback(self._sending.discard)
        sent.add_done_callback(_log_failure)

    def _answered(self, prompt: PromptId, decision: PromptDecision, /) -> None:
        route = self._routes.pop(prompt, None)
        if route is None:
            return
        connection, loop = route
        request = AnswerPrompt(kind="answer_prompt", prompt=prompt, decision=decision)
        try:
            sent = asyncio.run_coroutine_threadsafe(self._send(connection, request), loop)
        except RuntimeError:
            _log.warning("an answer could not be sent: the connection's loop is closed")
            return
        self._sending.add(sent)
        sent.add_done_callback(self._sending.discard)
        sent.add_done_callback(_log_failure)

    @staticmethod
    async def _send(connection: Connection, request: AnswerPrompt | PromptDisplayed) -> None:
        try:
            response = await connection.call(request, Response, request_timeout=_ANSWER_TIMEOUT)
        except IpcError as error:
            _log.warning("a message about a prompt could not be sent: %s", type(error).__name__)
            return
        if isinstance(response, Refused):
            _log.info("the broker did not take a message about a prompt: %s", response.reason)
