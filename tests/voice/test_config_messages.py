"""What a `[voice]` config error may say: the reason first (the log cuts at 300 characters), the
source last, never a key name of the user's (it may be a pasted secret), and a bad override blamed
on the environment (see tests/agent/test_config_messages.py for the same of `[agent]`)."""

import logging
from pathlib import Path

import pytest

from tests.voice.support import ManualDispatcher, environ_for, write_config
from tumbleweed.agent import config as agent_config
from tumbleweed.agent.errors import ConfigError
from tumbleweed.voice.factory import build_voice

CANARY = "sk-ant-TESTSECRET0123456789abcdef"
SOURCE = "/cfg/config.toml"

HOSTILE_VOICE_CONFIGS = [
    pytest.param(f"[voice]\n{CANARY} = 1\n", "[voice]", id="key-in-voice"),
    pytest.param(f"[voice.{CANARY}]\nx = 1\n", "[voice]", id="table-in-voice"),
    pytest.param(f"[voice.limits]\n{CANARY} = 1\n", "[voice.limits]", id="key-in-limits"),
]
HOSTILE_SUBTABLE_CONFIGS = [
    pytest.param(f"[voice.tts]\n{CANARY} = 1\n", "[voice.tts]", id="key-in-tts"),
    pytest.param(f"[voice.tts.{CANARY}]\nx = 1\n", "[voice.tts]", id="table-in-tts"),
    pytest.param(f"[voice.vad]\n{CANARY} = 1\n", "[voice.vad]", id="key-in-vad"),
    pytest.param(f"[voice.wake]\n{CANARY} = 1\n", "[voice.wake]", id="key-in-wake"),
    pytest.param(f"[voice.vad.{CANARY}]\nx = 1\n", "[voice.vad]", id="table-in-vad"),
]


@pytest.fixture
def home(tmp_path: Path) -> Path:
    (tmp_path / "config" / "tumbleweed").mkdir(parents=True, mode=0o700)
    return tmp_path


def refused(text: str, **env: str) -> str:
    with pytest.raises(ConfigError) as raised:
        agent_config.parse_voice_config(text, env, source=SOURCE)
    return str(raised.value)


class TestNoKeyNameIsEchoed:
    @pytest.mark.parametrize(("text", "where"), HOSTILE_VOICE_CONFIGS)
    def test_voice_off_says_where_and_never_the_name(
        self, home: Path, caplog: pytest.LogCaptureFixture, text: str, where: str
    ) -> None:
        # Mutant: the old `_problems`, which printed pydantic's loc (the user's key) verbatim.
        write_config(home, text)

        with caplog.at_level(logging.DEBUG):
            setup = build_voice(environ_for(home), ManualDispatcher())

        assert setup is None
        assert "an unknown key" in caplog.text
        assert where in caplog.text
        assert CANARY not in caplog.text
        assert CANARY not in refused(text)

    @pytest.mark.parametrize(("text", "where"), HOSTILE_SUBTABLE_CONFIGS)
    def test_a_subtable_that_is_switched_off_logs_where_and_never_the_name(
        self, caplog: pytest.LogCaptureFixture, text: str, where: str
    ) -> None:
        # Mutant: the sub-table checks (`_tts_table`, `_hands_free_tables`) logging raw locs.
        with caplog.at_level(logging.DEBUG):
            config = agent_config.parse_voice_config(text, {}, source=SOURCE)

        assert "invalid" in (config.tts_problem or config.hands_free_problem or "")
        assert "an unknown key" in caplog.text
        assert where in caplog.text
        assert CANARY not in caplog.text
        assert all(CANARY not in record.getMessage() for record in caplog.records)

    def test_a_typo_in_a_subtable_says_which_and_what_is_allowed(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING):
            agent_config.parse_voice_config('[voice.tts]\nvoice_modle = "x"\n', {}, source=SOURCE)

        assert "an unknown key in [voice.tts]" in caplog.text
        assert "voice_model" in caplog.text  # the known key, not the typo
        assert "voice_modle" not in caplog.text

    def test_the_loader_fields_are_not_offered_as_settings(self) -> None:
        # `tts_problem` and `hands_free_problem` are filled in by the loader (a user who writes
        # one is refused), so listing them as "known keys" would be wrong advice.
        message = refused("[voice]\nsurprise = 1\n")

        assert "known keys: " in message
        assert "tts_problem" not in message
        assert "hands_free_problem" not in message
        assert "surprise" not in message

    def test_a_repeated_table_name_is_not_quoted_back(self) -> None:
        # Mutant: `str(exc)` of the parser's "Cannot declare ('voice', '<name>') twice".
        message = refused(f"[voice.{CANARY}]\n[voice.{CANARY}]\n")

        assert CANARY not in message
        assert "not valid TOML" in message


class TestReasonFirst:
    def test_the_message_gives_the_reason_before_the_source(self) -> None:
        # Mutant: the source first, which a long path pushes the reason out of a cut message with.
        message = refused('[voice]\nstt_url = "ftp://x.example"\n')

        assert message.startswith("Invalid [voice] configuration: voice.stt_url")
        assert message.endswith(f"(in {SOURCE})")

    def test_a_long_path_does_not_hide_the_reason_in_the_log(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # The log cuts the message at 300 characters (mutant: any shape that puts the path first).
        long_home = tmp_path / ("d" * 120) / ("e" * 120)
        (long_home / "tumbleweed").mkdir(parents=True, mode=0o700)
        path = long_home / "tumbleweed" / "config.toml"
        path.write_text('[voice]\nstt_url = "ftp://x.example"\n')
        path.chmod(0o600)
        environ = {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(long_home)}
        assert len(str(path)) > 240

        with caplog.at_level(logging.WARNING):
            assert build_voice(environ, ManualDispatcher()) is None

        assert "voice is off: Invalid [voice] configuration: voice.stt_url" in caplog.text

    def test_a_broken_toml_gives_the_reason_first_too(self) -> None:
        assert refused("[voice\n").startswith("The config is not valid TOML: ")

    def test_the_switched_off_subtables_give_the_reason_first_too(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING):
            agent_config.parse_voice_config("[voice.tts]\nsample_rate_hz = 1\n", {}, source=SOURCE)
            agent_config.parse_voice_config("[voice.wake]\nthreshold = 7\n", {}, source=SOURCE)

        tts, wake = (record.getMessage() for record in caplog.records)
        assert tts.startswith("speech output is off: invalid [voice.tts]: voice.tts.sample_rate_hz")
        assert tts.endswith(f"(in {SOURCE})")
        assert wake.startswith("hands-free is off: invalid [voice.vad] or [voice.wake]: ")
        assert "voice.wake.threshold" in wake
        assert wake.endswith(f"(in {SOURCE})")


class TestWhereAProblemIs:
    def test_a_bad_override_is_blamed_on_the_environment_never_its_value(self) -> None:
        # Mutant: `(in {source})` after an environment problem, naming the file for it.
        message = refused("", TUMBLEWEED_STT_URL="http://user:hunter2@x.example")

        assert "TUMBLEWEED_STT_URL" in message
        assert message.endswith("(in the environment)")
        assert SOURCE not in message
        assert "hunter2" not in message

    def test_a_bad_file_value_is_blamed_on_the_file(self) -> None:
        message = refused('[voice]\nstt_url = "ftp://x.example"\n')

        assert "TUMBLEWEED_STT_URL" not in message
        assert "environment" not in message

    def test_a_value_that_cannot_be_used_reads_plainly(self) -> None:
        message = refused("[voice]\nwhen = 1979-05-27\n")

        assert message == (
            f"A config value has a type that cannot be used, such as a date (in {SOURCE})."
        )


class TestNestedTooDeeply:
    def test_a_deeply_nested_file_is_a_config_error_not_a_crash(
        self, home: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # Mutant: no RecursionError handler (`build_voice` would raise out of the shell's start).
        text = "x = " + "[" * 5000 + "]" * 5000 + "\n"
        assert refused(text) == f"The config is nested too deeply (in {SOURCE})."
        write_config(home, text)

        with caplog.at_level(logging.WARNING):
            assert build_voice(environ_for(home), ManualDispatcher()) is None

        assert "nested too deeply" in caplog.text
