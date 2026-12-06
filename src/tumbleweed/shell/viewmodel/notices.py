"""The notices the broker sends the user, as a state machine with no GTK (#167, I5).

A notice says that a grant the user gave a stored tool was not applied to a run, and why. The
reason is the broker's closed code; the sentence for it is ours, fixed here, and the only text
that is not ours is the tool's own name, from the broker's index, which is shown plain, capped and
set apart as the tool's words. Nothing is asked and nothing is answered: a notice grants nothing.
At most `MAX_SHOWN` are held, each (tool, reason) once; the oldest goes when a new one comes.
"""

from dataclasses import dataclass
from typing import Final, Protocol, assert_never, final

from tumbleweed.core.ids import TaskId, ToolId
from tumbleweed.ipc.prompt_messages import GrantNoticeReason, ShowNotice
from tumbleweed.shell.viewmodel.prompts import MAX_TITLE_SHOWN, plain_reason

MAX_SHOWN: Final = 4


def notice_text(reason: GrantNoticeReason) -> str:
    """Our own sentence for `reason`. It names no path and nothing the task read."""
    match reason:
        case "new_version":
            return (
                "This version of the tool is not the one you gave access to, so the access was "
                "not used. Give this version access if you want it to have it."
            )
        case "not_user_triggered":
            return (
                "The access you gave this tool is used only when you press its own buttons, so "
                "this run went without it."
            )
        case "taint_conflict":
            return (
                "The access you gave this tool was not used for this run, because this task "
                "cannot hold it together with access it already has. It can be used in a new task."
            )
        case "protected_place":
            return (
                "The access you gave this tool was not used for this run, because the place it "
                "covered is now protected."
            )
        case _ as unreachable:
            assert_never(unreachable)


@final
@dataclass(frozen=True, slots=True)
class NoticeLine:
    """What the widgets draw: the tool's name (plain, capped) and our sentence."""

    task: TaskId
    tool: ToolId
    reason: GrantNoticeReason
    tool_name: str
    text: str


class NoticeView(Protocol):
    def present(self, lines: tuple[NoticeLine, ...]) -> None: ...


@final
class NoticeController:
    def __init__(self, view: NoticeView) -> None:
        self._view = view
        self._lines: list[NoticeLine] = []

    @property
    def lines(self) -> tuple[NoticeLine, ...]:
        return tuple(self._lines)

    def offer(self, notice: ShowNotice) -> bool:
        """Take a notice; False for the same one (task, tool, reason) already shown. Another task's
        notice of the same tool and reason is its own line: it goes when that task ends."""
        if any(
            (line.task, line.tool, line.reason) == (notice.task, notice.tool, notice.reason)
            for line in self._lines
        ):
            return False
        name = plain_reason(notice.tool_name, MAX_TITLE_SHOWN)[0] or "(no name)"
        self._lines.append(
            NoticeLine(
                task=notice.task,
                tool=notice.tool,
                reason=notice.reason,
                tool_name=name,
                text=notice_text(notice.reason),
            )
        )
        del self._lines[:-MAX_SHOWN]
        self._view.present(self.lines)
        return True

    def dismiss(self, task: TaskId, tool: ToolId, reason: GrantNoticeReason) -> None:
        self._lines = [
            line
            for line in self._lines
            if (line.task, line.tool, line.reason) != (task, tool, reason)
        ]
        self._view.present(self.lines)

    def task_ended(self, task: TaskId) -> None:
        """What was said about a run of `task` is no longer news."""
        self._lines = [line for line in self._lines if line.task != task]
        self._view.present(self.lines)

    def clear(self) -> None:
        self._lines = []
        self._view.present(())
