"""Every wait of a caller that covers a broker prompt outlasts the broker's worst case (#60, #145).

The broker's worst case for a prompt is the wait to be shown plus the user's time, with the file
system calls around it; a caller that gives up earlier lets a late Allow make a grant (or start a
write run with no undo) that nobody waits for. Computed from the constants, so a clock that does not
include the queue wait fails here.
"""

from datetime import timedelta

from tumbleweed.agent import access, code, composition, tool_access
from tumbleweed.broker import client
from tumbleweed.broker.config import (
    FS_CALLS_PER_PROMPT,
    MAX_PROMPT_TIMEOUT,
    PROMPT_QUEUE_WAIT,
    PROMPT_SLACK,
    PROMPT_WAIT,
    RUN_SETUP_WAIT,
    UNDO_WAIT,
)

PROMPT_WORST = MAX_PROMPT_TIMEOUT + PROMPT_QUEUE_WAIT  # the cap of one prompt from its send


def seconds(value: timedelta) -> float:
    return value.total_seconds()


def test_the_grant_request_waits_outlast_the_prompts_cap_and_the_calls_around_it() -> None:
    # Config validation keeps prompt + queue + fs calls + slack within PROMPT_WAIT, so PROMPT_WAIT
    # is the broker's worst for a grant request, and every caller waits at least that.
    assert PROMPT_WAIT >= PROMPT_WORST + PROMPT_SLACK
    assert seconds(PROMPT_WAIT) > seconds(PROMPT_WORST)
    assert seconds(PROMPT_WAIT) < access._PROMPT_SECONDS  # noqa: SLF001
    assert seconds(PROMPT_WAIT) < composition._PROMPT_SECONDS  # noqa: SLF001
    assert seconds(PROMPT_WAIT) < tool_access._SECONDS  # noqa: SLF001


def test_the_run_setup_and_undo_waits_hold_a_whole_prompt() -> None:
    assert RUN_SETUP_WAIT > PROMPT_WORST
    assert UNDO_WAIT > PROMPT_WORST
    assert seconds(RUN_SETUP_WAIT) < code._SETUP_SECONDS  # noqa: SLF001
    assert seconds(UNDO_WAIT) <= access._UNDO_SECONDS  # noqa: SLF001
    assert client._RUN_SETUP > RUN_SETUP_WAIT  # noqa: SLF001
    assert client._UNDO_WAIT >= UNDO_WAIT  # noqa: SLF001


def test_the_prompt_wait_is_not_the_old_one() -> None:
    """Killed by: PROMPT_WAIT left at the time before the queue wait existed."""
    assert FS_CALLS_PER_PROMPT >= 1
    assert PROMPT_WAIT >= MAX_PROMPT_TIMEOUT + PROMPT_QUEUE_WAIT
