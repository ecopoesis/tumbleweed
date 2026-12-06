"""The notice strip in a real GTK tree (#167, I5): plain labels only, hidden when empty."""

import pytest

from tests.shell.gtk_support import Shell, labels_in
from tumbleweed.core.ids import TaskId, ToolId
from tumbleweed.ipc.prompt_messages import ShowNotice
from tumbleweed.shell.notice_chrome import NoticeBanner
from tumbleweed.shell.viewmodel.notices import notice_text

pytestmark = pytest.mark.gtk


def show(name: str) -> ShowNotice:
    return ShowNotice(
        kind="show_notice",
        task=TaskId.new(),
        tool=ToolId.new(),
        tool_name=name,
        reason="new_version",
    )


def test_hidden_until_a_notice_and_the_tool_name_is_literal_text() -> None:
    banner = NoticeBanner()
    assert not banner.get_visible()

    banner.controller.offer(show("<b>Photo</b> &amp; viewer"))

    assert banner.get_visible()
    texts = [label.get_text() for label in labels_in(banner)]
    assert notice_text("new_version") in texts
    assert "<b>Photo</b> &amp; viewer" in texts
    assert all(not label.get_use_markup() for label in labels_in(banner))


def test_dismissing_the_last_notice_hides_the_strip() -> None:
    banner = NoticeBanner()
    message = show("Viewer")
    banner.controller.offer(message)

    banner.controller.dismiss(message.task, message.tool, message.reason)

    assert not banner.get_visible()
    assert labels_in(banner) == []


def test_a_notice_goes_when_the_window_is_told_its_task_ended(echo_shell: Shell) -> None:
    window = echo_shell.window
    ended, other = show("Viewer"), show("Viewer")
    window.notice_banner.controller.offer(ended)
    window.notice_banner.controller.offer(other)
    assert len(window.notice_banner.controller.lines) == 2

    # The window's own task watch is what the task session tells (`TaskSession.subscribe`).
    window._task_watch.task_ended(ended.task)  # noqa: SLF001  (the observer under test)

    assert [line.task for line in window.notice_banner.controller.lines] == [other.task]
