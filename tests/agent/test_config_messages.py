"""What a config error may say: never a key name of the user's (it may be a pasted secret), and
where it comes from (the file or the environment).

The names a message may hold are the model's own fields; everything else is "an unknown key in
[table]". The secret-looking name here is what #207 is about."""

import logging
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from tests.agent.support import ManualDispatcher
from tests.agent.test_factory import chat, environ_for
from tumbleweed.agent.config import parse_config
from tumbleweed.agent.errors import ConfigError
from tumbleweed.agent.factory import AgentSetup, build_agent

type AgentFactory = Callable[[dict[str, str]], tuple[AgentSetup, ManualDispatcher]]

CANARY = "sk-ant-TESTSECRET0123456789abcdef"


@pytest.fixture
def agents() -> Iterator[AgentFactory]:
    built: list[AgentSetup] = []

    def build(environ: dict[str, str]) -> tuple[AgentSetup, ManualDispatcher]:
        dispatcher = ManualDispatcher()
        agent = build_agent(environ, dispatcher)
        built.append(agent)
        return agent, dispatcher

    yield build
    for agent in built:
        agent.close()


def refused(text: str, **env: str) -> str:
    with pytest.raises(ConfigError) as raised:
        parse_config(text, env, source="/cfg/config.toml")
    return str(raised.value)


@pytest.fixture
def home(tmp_path: Path) -> Path:
    (tmp_path / "config" / "tumbleweed").mkdir(parents=True, mode=0o700)
    return tmp_path


HOSTILE_AGENT_CONFIGS = [
    pytest.param(f"[agent]\n{CANARY} = 1\n", "[agent]", id="key-in-agent"),
    pytest.param(f'[agent]\n"{CANARY}" = 1\n', "[agent]", id="quoted-key-in-agent"),
    pytest.param(f"[agent.{CANARY}]\nx = 1\n", "[agent]", id="table-in-agent"),
    pytest.param(f"[agent.models]\n{CANARY} = 1\n", "[agent.models]", id="key-in-models"),
    pytest.param(f"[agent.limits]\n{CANARY} = 1\n", "[agent.limits]", id="key-in-limits"),
    pytest.param(f"[{CANARY}]\nx = 1\n", "at the top level", id="top-level-table"),
    pytest.param(f"[agent]\nresponder = 'echo'\n{CANARY}.x = 1\n", "[agent]", id="dotted-key"),
]


class TestNoKeyNameIsEchoed:
    @pytest.mark.parametrize(("text", "where"), HOSTILE_AGENT_CONFIGS)
    def test_the_message_says_where_and_never_the_name(self, text: str, where: str) -> None:
        # Mutant: the old `_problems`, which printed pydantic's loc (the user's key) verbatim.
        message = refused(text)

        assert CANARY not in message
        assert "an unknown key" in message
        assert where in message

    @pytest.mark.parametrize(("text", "where"), HOSTILE_AGENT_CONFIGS)
    def test_the_chat_error_and_every_log_record_are_clean(
        self,
        home: Path,
        agents: AgentFactory,
        caplog: pytest.LogCaptureFixture,
        text: str,
        where: str,
    ) -> None:
        # Mutant: any path from the config text to the chat or the log that names the key.
        path = home / "config" / "tumbleweed" / "config.toml"
        path.write_text(text)
        path.chmod(0o600)

        with caplog.at_level(logging.DEBUG):
            agent, dispatcher = agents(environ_for(home))
            message = chat(agent, dispatcher).messages[1]

        assert message.error is not None
        assert "an unknown key" in message.error
        assert CANARY not in message.error
        assert CANARY not in caplog.text
        assert all(CANARY not in record.getMessage() for record in caplog.records)

    def test_a_real_typo_says_which_table_and_what_is_allowed(self) -> None:
        # Mutant: a message that drops the table, or lists nothing, for an unknown key.
        message = refused('[agent]\nrespnder = "echo"\n')

        assert "[agent]" in message
        assert "responder" in message
        assert "base_url" in message
        assert "respnder" not in message

    def test_a_typo_in_a_nested_table_names_that_table(self) -> None:
        message = refused("[agent.models]\nchatt = 'x'\n")

        assert "an unknown key in [agent.models]" in message
        assert "known keys: chat)" in message
        assert "chatt" not in message

    def test_a_top_level_typo_lists_the_tables(self) -> None:
        message = refused("[agnet]\nx = 1\n")

        assert "agent, voice" in message
        assert "agnet" not in message

    def test_a_known_field_with_a_bad_value_is_still_named(self) -> None:
        # The fix must not blank out the useful part: known names stay (mutant: print nothing).
        message = refused("[agent.models]\nchat = 5\n")

        assert "agent.models.chat" in message

    def test_a_problem_is_not_repeated_for_every_unknown_key(self) -> None:
        message = refused("[agent]\na = 1\nb = 2\nc = 3\n")

        assert message.count("an unknown key") == 1


class TestTomlParserMessages:
    @pytest.mark.parametrize(
        "text",
        [
            f"[agent.{CANARY}]\n[agent.{CANARY}]\n",
            f"[agent]\n{CANARY} = 1\n[agent.{CANARY}.x]\n",
            f"[agent]\nx = {{ {CANARY} = 1, {CANARY} = 2 }}\n",
            f"[agent]\n{CANARY} = 1\n{CANARY} = 2\n",
            f"[agent]\nx = 1\n[agent.x.{CANARY}]\n",
        ],
    )
    def test_a_repeated_name_is_not_quoted_back(self, text: str) -> None:
        # Mutant: `str(exc)`, which tomllib fills with "Cannot declare ('agent', '<name>') twice".
        message = refused(text)

        assert "not valid TOML" in message
        assert CANARY not in message
        assert "(at line" in message  # the position is kept: that is what finds the mistake

    def test_other_parser_messages_are_kept(self) -> None:
        # Mutant: a blanket replacement of every parser message.
        assert "Expected '='" in refused("this is not toml\n")


class TestWhereAProblemIs:
    def test_a_bad_override_is_blamed_on_the_environment_not_the_file(self) -> None:
        # Mutant: `(in {source})` after every problem, naming the file for the environment's.
        message = refused("", TUMBLEWEED_BASE_URL="http://evil.example.com/")

        assert "TUMBLEWEED_BASE_URL" in message
        assert message.endswith("(in the environment)")
        assert "/cfg/config.toml" not in message
        assert "evil.example.com" not in message  # the variable's name, never its value

    def test_every_override_names_its_variable(self) -> None:
        assert "TUMBLEWEED_RESPONDER" in refused("", TUMBLEWEED_RESPONDER="nonsense")
        assert "TUMBLEWEED_MODEL" in refused("", TUMBLEWEED_MODEL="x" * 500)
        assert "TUMBLEWEED_KEY_FILE" in refused("", TUMBLEWEED_KEY_FILE="relative")

    def test_a_file_problem_is_still_blamed_on_the_file(self) -> None:
        message = refused("[agent]\nbase_url = 'ftp://x'\n")

        assert message.endswith("(in /cfg/config.toml)")
        assert "environment" not in message

    def test_both_are_told_apart_when_both_are_wrong(self) -> None:
        # The environment replaces the file's value of the same key, so use two different keys.
        message = refused("[agent]\nkey_file = 'relative'\n", TUMBLEWEED_RESPONDER="nonsense")

        file_part, env_part = message.split("; ", 1)
        assert "(in /cfg/config.toml)" in file_part
        assert "key_file" in file_part
        assert "TUMBLEWEED_RESPONDER" in env_part
        assert env_part.endswith("(in the environment)")

    def test_an_empty_override_is_not_blamed(self) -> None:
        # An empty variable is ignored by `_env_overrides`, so a file problem is the file's.
        message = refused("[agent]\nbase_url = 'ftp://x'\n", TUMBLEWEED_BASE_URL="")

        assert "TUMBLEWEED_BASE_URL" not in message

    def test_a_value_that_cannot_be_used_reads_plainly(self) -> None:
        # Mutant: the old "holds a value that cannot be used (in the environment)" wording, and
        # a source of "the environment" for a file's problem.
        message = refused("[agent]\nwhen = 1979-05-27\n")

        assert message == (
            "A config value has a type that cannot be used, such as a date (in /cfg/config.toml)."
        )
