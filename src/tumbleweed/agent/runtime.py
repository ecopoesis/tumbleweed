"""The agent's `Responder`: runs the loop on a worker thread and reports to the shell's main thread.

Threading (DECISIONS D2, D9, #47). The agent runs its own asyncio event loop on a daemon worker
thread, and hands every event back to the shell through a `MainThreadDispatcher` that the shell
injects (built on `GLib.idle_add`; this package never imports `gi`). The alternative D2 names,
`gi.events` (asyncio on the GLib main loop), was not chosen: it is PyGObject's asyncio policy, which
Python 3.14 deprecates (#47, and our tests turn warnings into errors), it ties the agent to GTK,
and a slow handler or a stuck DNS lookup would run on the thread that draws the window. With the
worker thread, the main loop does nothing but append text, and the agent is testable with a plain
queue as the dispatcher.

Thread affinity: `start`, `cancel` (the handle's) and `close` belong to the main thread, which is
the one that built the responder; they refuse any other. All state the main thread owns (the active
reply) is touched only there: the worker never reads or writes it, it posts
callbacks that do. Events reach the sink only through `MainThreadDispatcher.post`, so the sink sees
them on the thread that sent the message, as the `Responder` protocol requires (the sink raises
`WrongThreadError` otherwise).

Cancellation: the handle's `cancel` ends the reply at once on the main thread (nothing posted
later is delivered) and cancels the loop's task on the worker, which closes the provider's stream
and records the invocation as cancelled. A reply ends exactly once: finished, failed, or cancelled.

The responder remembers nothing between replies. The conversation so far arrives in each request
(`ReplyRequest.history`, which the shell builds from its transcript: finished exchanges only), and
`tumbleweed.agent.context` decides how much of it the model is sent.
"""

import asyncio
import concurrent.futures
import contextlib
import functools
import logging
import threading
from collections.abc import Awaitable, Callable, Coroutine
from typing import Final, Protocol, final

from tumbleweed.agent.canvas_events import CanvasTurn, frame_turn
from tumbleweed.agent.context import fit_history, history_budget
from tumbleweed.agent.errors import AgentBusyError, AgentError, LimitError, describe_unexpected
from tumbleweed.agent.limits import MAX_USER_TEXT_BYTES, AgentLimits
from tumbleweed.agent.llm import LlmProvider
from tumbleweed.agent.loop import AgentLoop
from tumbleweed.agent.recorder import InvocationRecorder
from tumbleweed.agent.responder import (
    ContextTurn,
    ReplyDelta,
    ReplyEvent,
    ReplyFailed,
    ReplyFinished,
    ReplyHandle,
    ReplyRequest,
    ReplySink,
)
from tumbleweed.agent.tasks import TaskError, TaskSession
from tumbleweed.agent.tools import ToolRegistry
from tumbleweed.core.ids import RunId, SessionId, TaskId
from tumbleweed.core.types import ModelName

logger = logging.getLogger(__name__)

_START_TIMEOUT: Final = 5.0
_STOP_TIMEOUT: Final = 3.0
_INTERNAL_FAILURE = "An internal error stopped the reply."


class MainThreadDispatcher(Protocol):
    """Runs callbacks on the shell's main thread (the shell's implementation: `GLib.idle_add`)."""

    def post(self, callback: Callable[[], None]) -> None:
        """Run `callback` on the main thread soon. Safe to call from any thread, never blocks."""
        ...


@final
class _Worker:
    """An asyncio event loop on a daemon thread, started on first use."""

    def __init__(self) -> None:
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop: asyncio.Event | None = None
        self._ready = threading.Event()

    def ensure_started(self) -> None:
        if self._thread is not None:
            return
        thread = threading.Thread(target=self._main, name="tumbleweed-agent", daemon=True)
        try:
            thread.start()
        except RuntimeError:  # the process cannot make another thread
            raise AgentBusyError("The agent could not start its worker thread.") from None
        self._thread = thread
        if not self._ready.wait(_START_TIMEOUT):
            raise AgentBusyError("The agent could not start its worker thread.")

    def _main(self) -> None:
        async def serve() -> None:
            self._loop = asyncio.get_running_loop()
            self._stop = asyncio.Event()
            self._ready.set()
            await self._stop.wait()

        # asyncio.run cancels whatever is still running when `serve` returns, and awaits it.
        asyncio.run(serve())

    def submit(self, coroutine: Coroutine[None, None, None]) -> concurrent.futures.Future[None]:
        if self._loop is None:
            coroutine.close()
            raise AgentBusyError("The agent's worker thread is not running.")
        try:
            return asyncio.run_coroutine_threadsafe(coroutine, self._loop)
        except RuntimeError:  # the loop has been closed: the worker is gone
            coroutine.close()
            raise AgentBusyError("The agent's worker thread is not running.") from None

    def close(self, cleanup: Callable[[], Awaitable[None]] | None) -> None:
        """Run `cleanup` on the loop, then stop it and wait (bounded) for the thread."""
        loop, stop, thread = self._loop, self._stop, self._thread
        if loop is None or stop is None or thread is None:
            return

        async def run_cleanup() -> None:
            if cleanup is not None:
                await cleanup()

        try:
            asyncio.run_coroutine_threadsafe(run_cleanup(), loop).result(_STOP_TIMEOUT)
        except Exception:  # noqa: BLE001  (cleanup is best effort: the thread is stopped regardless)
            logger.warning("the agent's cleanup did not finish")
        loop.call_soon_threadsafe(stop.set)
        thread.join(_STOP_TIMEOUT)
        if thread.is_alive():
            logger.warning("the agent's worker thread did not stop in time")


@final
class _Run:
    """One reply in flight, owned by the main thread."""

    def __init__(self, sink: ReplySink) -> None:
        self.sink = sink
        self.ended = False
        self.future: concurrent.futures.Future[None] | None = None


@final
class _Handle:
    def __init__(self, responder: "AgentResponder", run: _Run) -> None:
        self._responder = responder
        self._run = run

    def cancel(self) -> None:
        self._responder.cancel_run(self._run)


@final
class AgentResponder:
    """Answers chat messages with the agent loop; see the module docstring."""

    def __init__(
        self,
        *,
        provider: LlmProvider,
        recorder: InvocationRecorder,
        registry: ToolRegistry,
        model: ModelName,
        system_prompt: str,
        limits: AgentLimits,
        dispatcher: MainThreadDispatcher,
        cleanup: Callable[[], Awaitable[None]] | None = None,
        tasks: TaskSession | None = None,
    ) -> None:
        self._tasks = tasks
        self._dispatcher = dispatcher
        self._limits = limits
        self._system_prompt = system_prompt
        # The invocation log names the chat session of the request; a responder used without one
        # (a test, a shell with no history) has a session of its own.
        self._session_id = SessionId.new()
        self._provider = provider
        self._recorder = recorder
        self._registry = registry
        self._model = model
        self._cleanup = cleanup
        self._worker = _Worker()
        self._active: _Run | None = None
        self._closed = False
        self._thread = threading.get_ident()

    @property
    def tool_names(self) -> tuple[str, ...]:
        """The names of the tools the model is offered (for tests and the log)."""
        return tuple(spec.name for spec in self._registry.specs())

    def _check_thread(self) -> None:
        if threading.get_ident() != self._thread:
            raise AgentBusyError("The agent must be used from the thread that created it.")

    def start(self, request: ReplyRequest, sink: ReplySink) -> ReplyHandle:
        self._check_thread()
        if self._closed:
            raise AgentBusyError("The agent has shut down.")
        if self._active is not None:
            raise AgentBusyError("A reply is already in progress.")
        # An event of a canvas tool is sent to the model as data in a frame of ours; what the user
        # typed is sent as it is.
        text = request.text if request.canvas_turn is None else frame_turn(request.canvas_turn)
        if len(text.encode("utf-8", errors="replace")) > MAX_USER_TEXT_BYTES:
            raise LimitError(f"The message is larger than {MAX_USER_TEXT_BYTES // 1024} KiB.")
        self._worker.ensure_started()
        run = _Run(sink)
        self._active = run
        try:
            loop = AgentLoop(
                provider=self._recorder.record(
                    self._provider, session_id=request.session_id or self._session_id
                ),
                registry=self._registry,
                model=self._model,
                system_prompt=self._system_prompt,
                limits=self._limits,
                tasks=self._tasks,
            )
            run.future = self._worker.submit(
                self._drive(run, loop, request.history, text, request.canvas_turn)
            )
        except BaseException:
            self._active = None
            raise
        return _Handle(self, run)

    def cancel_run(self, run: _Run) -> None:
        self._check_thread()
        if run.ended:
            return
        run.ended = True
        if self._active is run:
            self._active = None
        if run.future is not None:
            run.future.cancel()  # cancels the loop's task on the worker thread

    def close(self) -> None:
        """Cancel the reply in flight and stop the worker thread. Idempotent."""
        self._check_thread()
        if self._closed:
            return
        self._closed = True
        if self._active is not None:
            self.cancel_run(self._active)
        self._worker.close(self._cleanup)

    # On the worker thread.

    async def _drive(
        self,
        run: _Run,
        loop: AgentLoop,
        turns: tuple[ContextTurn, ...],
        text: str,
        canvas: CanvasTurn | None,
    ) -> None:
        tasks = self._tasks
        reply_run: RunId | None = None
        finished = False
        try:
            if tasks is not None:
                reply_run = tasks.begin_reply()
                if tasks.unverified:
                    # A restored chat: ask the broker whether the task its turns belong to is
                    # still known, which decides what of them the model may see (D26 (3)).
                    with contextlib.suppress(TaskError):
                        await tasks.ensure()
                tasks.anchor_reply()
                turns = tuple(turn for turn in turns if tasks.visible(turn.task))
            history = fit_history(
                self._system_prompt,
                turns,
                text,
                budget=history_budget(self._limits.max_turn_output_tokens),
            )
            await loop.run(
                history,
                text,
                lambda piece: self._post(run, ReplyDelta(text=piece)),
                typed=canvas is None,
            )
            finished = True
        except AgentError as exc:
            self._post(run, ReplyFailed(reason=str(exc), task=_tag(tasks)))
        except Exception as exc:  # noqa: BLE001  (the worker is a boundary)
            # A bug (everything a provider can do wrong is a ProviderError by now): by type and
            # place only, because its message could hold what a server said.
            logger.error("the reply failed unexpectedly: %s", describe_unexpected(exc))
            self._post(run, ReplyFailed(reason=_INTERNAL_FAILURE, task=_tag(tasks)))
        else:
            self._post(run, ReplyFinished(task=_tag(tasks)))
        finally:
            # A reply that did not finish (cancel, timeout, failure) may leave a prompt of its
            # own waiting at the broker: take it down, so that a late Allow grants nothing (#189).
            if not finished and tasks is not None and reply_run is not None:
                try:
                    tasks.abandon_reply(reply_run)
                except Exception:
                    logger.exception("could not tell the broker that a reply was abandoned")

    def _post(self, run: _Run, event: ReplyEvent) -> None:
        try:
            self._dispatcher.post(functools.partial(self._deliver, run, event))
        except Exception:
            logger.exception("could not hand an event to the main thread")

    # On the main thread, through the dispatcher.

    def _deliver(self, run: _Run, event: ReplyEvent) -> None:
        if run.ended:
            return
        if not isinstance(event, ReplyDelta):
            run.ended = True
            if self._active is run:
                self._active = None
        run.sink.emit(event)


def _tag(tasks: TaskSession | None) -> TaskId | None:
    return None if tasks is None else tasks.reply_tag()


@final
class UnavailableResponder:
    """Fails every message with `reason`, which the chat shows (no key, a bad config file)."""

    def __init__(self, reason: str) -> None:
        self._reason = reason

    def start(self, request: ReplyRequest, sink: ReplySink) -> ReplyHandle:
        raise AgentError(self._reason)
