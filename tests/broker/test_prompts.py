"""The prompt types of the broker (S18): what a prompt asks, and the interface that never asks."""

import asyncio
from typing import get_args

import pytest
from pydantic import ValidationError

from tumbleweed.broker.capabilities import NetFull
from tumbleweed.broker.grants import GrantScope
from tumbleweed.broker.owner import Owner
from tumbleweed.broker.prompts import Allowed, AutoDeny, DenialReason, Denied, GrantPrompt
from tumbleweed.broker.service import _prompt_denial_message
from tumbleweed.core.ids import PromptId, RunId, TaskId

SCOPES = frozenset({GrantScope.ONCE, GrantScope.TASK})


def prompt(**fields: object) -> GrantPrompt:
    base: dict[str, object] = {
        "task": TaskId.new(),
        "run": RunId.new(),
        "scopes": SCOPES,
        "reason": "x",
    }
    return GrantPrompt.model_validate({**base, **fields})


class TestWhatAPromptAsks:
    def test_it_asks_for_a_capability(self) -> None:
        assert prompt(capability=NetFull()).pick is None

    def test_or_it_asks_for_a_pick(self) -> None:
        asked = prompt(pick="folder")

        assert asked.capability is None
        assert asked.pick == "folder"

    @pytest.mark.parametrize("fields", [{}, {"capability": NetFull(), "pick": "file"}])
    def test_but_for_exactly_one_of_them(self, fields: dict[str, object]) -> None:
        with pytest.raises(ValidationError):
            prompt(**fields)

    def test_the_reason_and_the_choice_are_bounded(self) -> None:
        with pytest.raises(ValidationError):
            prompt(pick="file", reason="x" * 501)
        with pytest.raises(ValidationError):
            Allowed(scope=GrantScope.TASK, picked="/" + "a" * 4096)
        with pytest.raises(ValidationError):
            Allowed(scope=GrantScope.TASK, picked="")


class TestAutoDeny:
    def test_it_denies_every_prompt_and_takes_no_answer(self) -> None:
        asked = prompt(pick="file")

        answer = asyncio.run(AutoDeny().ask(asked, Owner(1)))

        assert answer == Denied(reason="no_prompt_ui")
        assert not AutoDeny().answer(Owner(1), PromptId.new(), Allowed(scope=GrantScope.TASK))


class TestDenialReasons:
    def test_the_reasons_are_the_closed_set_the_log_has_always_carried(self) -> None:
        assert set(get_args(DenialReason.__value__)) == {
            "user_denied",
            "prompt_timeout",
            "prompt_not_shown",
            "no_prompt_ui",
            "prompt_busy",
            "prompt_failed",
            "scope_not_offered",
            "request_cancelled",
            "cancelled_unshown",
            "task_ended",
        }

    @pytest.mark.parametrize("text", ["rate_limited", "", "Denied", "user_denied ", "x" * 65])
    def test_a_reason_outside_the_set_is_rejected_where_it_is_parsed(self, text: str) -> None:
        with pytest.raises(ValidationError):
            Denied.model_validate_json(f'{{"kind":"denied","reason":"{text}"}}')

    def test_a_reason_keeps_its_serialized_form(self) -> None:
        denial = Denied.model_validate_json('{"kind":"denied","reason":"task_ended"}')

        assert denial.reason == "task_ended"
        assert '"reason":"task_ended"' in denial.model_dump_json()

    def test_each_reason_has_a_text_of_its_own_for_the_model(self) -> None:
        texts = {
            reason: _prompt_denial_message(reason) for reason in get_args(DenialReason.__value__)
        }

        assert len(set(texts.values())) == len(texts) - 1  # the two cancels say the same
        assert texts["request_cancelled"] == texts["cancelled_unshown"]
        assert "the request was denied" not in texts.values()
