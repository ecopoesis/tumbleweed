"""The prompt messages are strict and bounded (S18): what the schema refuses reaches no handler."""

import json

import pytest
from pydantic import ValidationError

from tumbleweed.core.ids import PromptId, RunId, TaskId, ToolId
from tumbleweed.ipc.broker_messages import MAX_PATH_CHARS, MAX_REASON_CHARS
from tumbleweed.ipc.prompt_messages import (
    AllowDecision,
    AnswerPrompt,
    CancelPrompts,
    PromptsCancelled,
    ShowPrompt,
)


def show_body(**changes: object) -> dict[str, object]:
    body: dict[str, object] = {
        "kind": "show_prompt",
        "prompt": str(PromptId.new()),
        "task": str(TaskId.new()),
        "tool": None,
        "access": {"kind": "fs.read", "path": "/home/u/Photos"},
        "scopes": ["once", "task"],
        "reason": "to look",
        "expires_in_ms": 1000,
    }
    return {**body, **changes}


def answer_body(decision: dict[str, object]) -> dict[str, object]:
    return {"kind": "answer_prompt", "prompt": str(PromptId.new()), "decision": decision}


def test_a_well_formed_prompt_and_answers_are_accepted() -> None:
    assert isinstance(ShowPrompt.model_validate_json(json.dumps(show_body())), ShowPrompt)
    decisions: list[dict[str, object]] = [
        {"kind": "allow", "scope": "once", "picked": None},
        {"kind": "allow", "scope": "task", "picked": "/home/u/Photos"},
        {"kind": "deny", "reason": "user_denied"},
        {"kind": "deny", "reason": "prompt_timeout"},
    ]
    for decision in decisions:
        parsed = AnswerPrompt.model_validate_json(json.dumps(answer_body(decision)))
        assert isinstance(parsed, AnswerPrompt)


@pytest.mark.parametrize(
    "changes",
    [
        {"scopes": []},
        {"scopes": ["once", "task", "tool", "once"]},
        {"scopes": ["forever"]},
        {"tool_name": ""},
        {"tool_name": "x" * 65},
        {"reason": "x" * (MAX_REASON_CHARS + 1)},
        {"expires_in_ms": 0},
        {"expires_in_ms": 3_600_001},
        {"prompt": "tsk_" + "a" * 26},  # a TaskId is not a PromptId
        {"prompt": "prm_not-an-id"},
        {"access": {"kind": "fs.read", "path": ""}},
        {"access": {"kind": "fs.read", "path": "/" + "a" * MAX_PATH_CHARS}},
        {"access": {"kind": "fs.pick", "choose": "anything"}},
        {"access": {"kind": "shell.exec", "command": "rm"}},
        {"extra": 1},
    ],
)
def test_a_prompt_the_schema_refuses(changes: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        ShowPrompt.model_validate_json(json.dumps(show_body(**changes)))


def test_a_prompt_may_offer_the_tool_scope_and_name_the_tool() -> None:
    show = ShowPrompt.model_validate_json(
        json.dumps(
            show_body(
                scopes=["once", "task", "tool"],
                tool=str(ToolId.new()),
                tool_name="Photo tool",
            )
        )
    )

    assert show.scopes == ("once", "task", "tool")
    assert show.tool_name == "Photo tool"


def test_an_answer_may_choose_the_tool_scope() -> None:
    decision = AnswerPrompt.model_validate_json(
        json.dumps(answer_body({"kind": "allow", "scope": "tool", "picked": None}))
    )

    assert isinstance(decision.decision, AllowDecision)
    assert decision.decision.scope == "tool"


@pytest.mark.parametrize(
    "decision",
    [
        {"kind": "approve", "scope": "task", "picked": None},
        {"kind": "allow", "scope": "forever", "picked": None},
        {"kind": "allow", "scope": "task"},  # picked is required, even if null
        {"kind": "allow", "scope": "task", "picked": ""},
        {"kind": "allow", "scope": "task", "picked": "/" + "a" * MAX_PATH_CHARS},
        {"kind": "allow", "scope": 1, "picked": None},
        {"kind": "deny", "reason": "because"},
        {"kind": "deny", "reason": "user_denied", "scope": "task"},
        {},
    ],
)
def test_an_answer_the_schema_refuses(decision: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        AnswerPrompt.model_validate_json(json.dumps(answer_body(decision)))


def test_the_cancel_names_a_task_and_a_run_and_nothing_else() -> None:
    body = {"kind": "cancel_prompts", "task": str(TaskId.new()), "run": str(RunId.new())}
    assert isinstance(CancelPrompts.model_validate_json(json.dumps(body)), CancelPrompts)
    for bad in (
        {**body, "run": str(TaskId.new())},  # a TaskId is not a RunId
        {**body, "extra": 1},
        {"kind": "cancel_prompts", "task": body["task"]},
    ):
        with pytest.raises(ValidationError):
            CancelPrompts.model_validate_json(json.dumps(bad))
    assert (
        PromptsCancelled.model_validate_json('{"kind": "prompts_cancelled", "count": 2}').count == 2
    )
    with pytest.raises(ValidationError):
        PromptsCancelled.model_validate_json('{"kind": "prompts_cancelled", "count": -1}')
