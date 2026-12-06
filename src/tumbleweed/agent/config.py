"""Configuration: the TOML file, the environment's overrides, and the API key (I6).

The file is `$XDG_CONFIG_HOME/tumbleweed/config.toml` (`~/.config` if that is unset or not an
absolute path). It holds no secret: a key in it is refused. Environment variables override it:

    TUMBLEWEED_RESPONDER   anthropic | echo
    TUMBLEWEED_MODEL       the model of the `chat` role
    TUMBLEWEED_BASE_URL    where the API is (a proxy such as LiteLLM, later)
    TUMBLEWEED_KEY_FILE    absolute path of the key file
    TUMBLEWEED_STT_URL     where whisper-server is (`[voice]`, S06)

The API key comes from `ANTHROPIC_API_KEY`, or else from a key file (by default
`$XDG_CONFIG_HOME/tumbleweed/api-key`). Both are read with care:

- A key file must be a regular file (not a symlink, FIFO or device: the final component is opened
  with `O_NOFOLLOW | O_NONBLOCK` and its type checked on the open descriptor, so there is no race
  between the check and the read), owned by the user, with no group or other permissions (0600),
  and small. A looser file is refused with an error that names the mode, never the contents.
- `take_api_key` removes the key (and `ANTHROPIC_AUTH_TOKEN`, which the SDK would also use) from
  the environment it was given, so that no process the shell starts inherits it, whatever the
  outcome.
- The key lives in an `ApiKey`, which cannot be printed, formatted, pickled or compared into a log.

The config file is read with the same care (regular, owned by the user, not writable by others, at
most 64 KiB): a file someone else can write could point `base_url` at a server of theirs. A
`base_url` must be `https`, or `http` to a loopback host for a local proxy, with no credentials,
query or fragment in it, because the key is sent there.
"""

import enum
import errno
import json
import logging
import os
import re
import stat
import tomllib
from collections.abc import Mapping, MutableMapping
from pathlib import Path, PurePosixPath
from typing import Final, Literal, NoReturn, final
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, ValidationError, field_validator

from tumbleweed.agent.errors import ConfigError, MissingKeyError
from tumbleweed.agent.limits import AgentLimits
from tumbleweed.core.errors import InvalidValueError
from tumbleweed.core.types import ByteCount, ModelName
from tumbleweed.voice.config import TtsConfig, VadConfig, VoiceConfig, WakeConfig

logger = logging.getLogger(__name__)

_TOO_DEEP: Final = "The config is nested too deeply (in {source})."
_UNUSABLE_VALUE: Final = (
    "A config value has a type that cannot be used, such as a date (in {source})."
)

DEFAULT_MODEL: Final = ModelName("claude-sonnet-5-5")
DEFAULT_BASE_URL: Final = "https://api.anthropic.com"
MAX_CONFIG_BYTES: Final = ByteCount(64 * 1024)
MAX_KEY_FILE_BYTES: Final = ByteCount(4 * 1024)
KEY_ENV_VARIABLE: Final = "ANTHROPIC_API_KEY"
SECRET_ENV_VARIABLES: Final = (KEY_ENV_VARIABLE, "ANTHROPIC_AUTH_TOKEN")
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_MAX_URL_CHARS = 2048
_MAX_PROBLEMS = 5
_TOP_LEVEL_TABLES: Final = ("agent", "voice")
_ENV_AGENT_SETTINGS: Final[Mapping[tuple[str, ...], str]] = {
    ("agent", "responder"): "TUMBLEWEED_RESPONDER",
    ("agent", "base_url"): "TUMBLEWEED_BASE_URL",
    ("agent", "key_file"): "TUMBLEWEED_KEY_FILE",
    ("agent", "models", "chat"): "TUMBLEWEED_MODEL",
}
_ENV_VOICE_SETTINGS: Final[Mapping[tuple[str, ...], str]] = {
    ("voice", "stt_url"): "TUMBLEWEED_STT_URL"
}


type Effort = Literal["low", "medium", "high", "xhigh", "max"]


class ResponderChoice(enum.StrEnum):
    """Which responder answers the chat."""

    ANTHROPIC = "anthropic"  # without a usable key, every message fails with a notice saying why
    ECHO = "echo"  # the placeholder of S02


class ModelRole(enum.StrEnum):
    """What a model is used for. Each role has its own model setting."""

    CHAT = "chat"


@final
class ModelsConfig(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    chat: ModelName = DEFAULT_MODEL


@final
class AgentConfig(BaseModel):
    """The `[agent]` table."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    responder: ResponderChoice = ResponderChoice.ANTHROPIC
    base_url: str = DEFAULT_BASE_URL
    key_file: str | None = None
    effort: Effort | None = None
    """The model's effort (thinking depth); unset leaves the model's default."""
    models: ModelsConfig = ModelsConfig()
    limits: AgentLimits = AgentLimits()

    @field_validator("base_url")
    @classmethod
    def _base_url_is_safe(cls, value: str) -> str:
        if len(value) > _MAX_URL_CHARS or not value.isprintable() or " " in value:
            raise ValueError("base_url must be a short URL without spaces or control characters")
        try:
            parts = urlsplit(value)
            host = parts.hostname
            port = parts.port  # raises ValueError for text and for anything over 65535
            if port == 0:
                raise ValueError("port 0")
        except ValueError:
            raise ValueError("base_url is not a valid URL (check the host and the port)") from None
        if host is None or parts.username is not None or parts.password is not None:
            raise ValueError("base_url needs a host and no credentials")
        if parts.query or parts.fragment:
            raise ValueError("base_url must have no query or fragment")
        if parts.scheme != "https" and not (parts.scheme == "http" and host in _LOOPBACK_HOSTS):
            raise ValueError("base_url must be https (http only to localhost, for a local proxy)")
        return value

    @field_validator("key_file")
    @classmethod
    def _key_file_is_absolute(cls, value: str | None) -> str | None:
        if value is not None and (
            not value.isprintable() or len(value) > 4096 or not PurePosixPath(value).is_absolute()
        ):
            raise ValueError("key_file must be an absolute path")
        return value

    def model_for(self, role: ModelRole) -> ModelName:
        match role:
            case ModelRole.CHAT:
                return self.models.chat


@final
class TumbleweedConfig(BaseModel):
    """The whole file as the agent reads it. Other components add their tables as they arrive; the
    `[voice]` table is read apart (`load_voice_config`), so that a mistake in it disables voice
    and not the agent."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    agent: AgentConfig = AgentConfig()


@final
class ApiKey:
    """An API key that does not leak: it prints as redacted and cannot be pickled or copied
    into a model. `reveal` is called in one place, where the SDK client is built.
    """

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        raw: object = value
        if (
            type(raw) is not str
            or not 8 <= len(value) <= 512
            or not all("!" <= char <= "~" for char in value)
        ):
            # Nothing of the value in the message: it may be a key with a typo.
            raise InvalidValueError(
                "an API key must be 8-512 printable ASCII characters without spaces"
            )
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "ApiKey(<redacted>)"

    __str__ = __repr__

    def __reduce__(self) -> NoReturn:
        raise TypeError("an ApiKey cannot be pickled")

    def __copy__(self) -> NoReturn:
        raise TypeError("an ApiKey cannot be copied")

    def __deepcopy__(self, memo: object) -> NoReturn:
        raise TypeError("an ApiKey cannot be copied")


def _home(environ: Mapping[str, str]) -> Path:
    home = environ.get("HOME")
    return Path(home) if home and PurePosixPath(home).is_absolute() else Path.home()


def _xdg(environ: Mapping[str, str], name: str, fallback: str) -> Path:
    value = environ.get(name)
    if value and PurePosixPath(value).is_absolute():
        return Path(value)
    return _home(environ) / fallback


def config_dir(environ: Mapping[str, str]) -> Path:
    """`$XDG_CONFIG_HOME/tumbleweed` (ARCHITECTURE section 9)."""
    return _xdg(environ, "XDG_CONFIG_HOME", ".config") / "tumbleweed"


def shell_data_dir(environ: Mapping[str, str]) -> Path:
    """`$XDG_DATA_HOME/tumbleweed/shell`: chat history and the invocation log."""
    return _xdg(environ, "XDG_DATA_HOME", ".local/share") / "tumbleweed" / "shell"


def default_key_file(environ: Mapping[str, str]) -> Path:
    return config_dir(environ) / "api-key"


def _read_regular_file(path: Path, *, limit: int, private: bool, what: str) -> bytes:
    """Read `path`, which must be a regular file of ours that nobody else can write (and, if
    `private`, nobody else can read). Raises `FileNotFoundError` if it is not there and
    `ConfigError` for anything wrong with it; the message never holds the contents.
    """
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
    try:
        descriptor = os.open(path, flags)
    except FileNotFoundError:
        raise
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ConfigError(f"The {what} must not be a symlink: {path}") from None
        if exc.errno in {errno.EACCES, errno.EPERM}:
            raise ConfigError(f"The {what} cannot be read (permission denied): {path}") from None
        raise ConfigError(
            f"The {what} cannot be opened ({exc.strerror or 'error'}): {path}"
        ) from None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise ConfigError(f"The {what} must be a regular file: {path}")
        if info.st_uid != os.geteuid():
            raise ConfigError(f"The {what} must be owned by you: {path}")
        forbidden = 0o077 if private else 0o022
        if info.st_mode & forbidden:
            # The instruction first, the path last: the chat shows at most 200 characters.
            need = "0600" if private else "writable only by you"
            raise ConfigError(
                f"The {what} must be {need}, but its mode is {stat.S_IMODE(info.st_mode):04o}: "
                f"{path}"
            )
        if info.st_size > limit:
            raise ConfigError(f"The {what} must be under {limit} bytes: {path}")
        data = os.read(descriptor, limit + 1)
    finally:
        os.close(descriptor)
    if len(data) > limit:
        raise ConfigError(f"The {what} must be under {limit} bytes: {path}")
    return data


def _env_overrides(environ: Mapping[str, str]) -> dict[str, object]:
    agent: dict[str, object] = {}
    if value := environ.get("TUMBLEWEED_RESPONDER"):
        agent["responder"] = value
    if value := environ.get("TUMBLEWEED_BASE_URL"):
        agent["base_url"] = value
    if value := environ.get("TUMBLEWEED_KEY_FILE"):
        agent["key_file"] = value
    if value := environ.get("TUMBLEWEED_MODEL"):
        agent["models"] = {"chat": value}
    return agent


def _submodel(annotation: object) -> type[BaseModel] | None:
    return (
        annotation if isinstance(annotation, type) and issubclass(annotation, BaseModel) else None
    )


def _problems(
    error: ValidationError,
    model: type[BaseModel],
    table: tuple[str, ...],
    env: Mapping[tuple[str, ...], str],
) -> list[tuple[str, bool]]:
    """The problems of `error` as (text, set by the environment) pairs. `table` is where `model`
    sits in the file. Only our own text goes in: a value may hold a secret pasted in by mistake,
    and so may a key name, so a name is printed only if it is a field of the model at that level
    (or a list index). Anything else is "an unknown key in [table]", with the table's own
    fields listed instead, which is what a typo needs."""
    found: dict[tuple[str, bool], None] = {}
    for item in error.errors(include_input=False, include_url=False, include_context=False)[
        :_MAX_PROBLEMS
    ]:
        path = list(table)
        current: type[BaseModel] | None = model
        unknown = False
        for part in item["loc"]:
            if isinstance(part, int):
                path.append(str(part))
                current = None
            elif current is not None and part in current.model_fields:
                path.append(part)
                current = _submodel(current.model_fields[part].annotation)
            else:
                unknown = True
                break
        if unknown:
            known = ", ".join(_known_keys(current, path))
            where = f"in [{'.'.join(path)}]" if path else "at the top level"
            text = f"an unknown key {where}" + (f" (known keys: {known})" if known else "")
            found[(text, False)] = None
            continue
        variable = next((v for k, v in env.items() if tuple(path[: len(k)]) == k), None)
        where = ".".join(path)
        if variable is None:
            found[(f"{where}: {item['msg']}", False)] = None
        else:
            found[(f"{where} (set by {variable}): {item['msg']}", True)] = None
    return list(found)


def _known_keys(model: type[BaseModel] | None, path: list[str]) -> list[str]:
    if not path:
        return list(_TOP_LEVEL_TABLES)
    if model is None:
        return []
    # The `*_problem` fields are ours, filled in by the loader: not something to write.
    return [name for name in model.model_fields if not name.endswith("_problem")]


def _reason(problems: list[tuple[str, bool]], source: str) -> str:
    """The problems, then where they are: the file for the file's, the environment for the
    environment's (a bad override is not the file's fault)."""
    parts = []
    if from_file := [text for text, from_env in problems if not from_env]:
        parts.append(f"{'; '.join(from_file)[:500]} (in {source})")
    if from_env := [text for text, from_env in problems if from_env]:
        parts.append(f"{'; '.join(from_env)[:500]} (in the environment)")
    return "; ".join(parts)


def _validate_table(
    model: type[BaseModel], table: dict[str, object], path: tuple[str, ...], source: str
) -> None:
    """Raises `ValueError` with a reason that holds no key name or value of the user's."""
    try:
        model.model_validate_json(json.dumps(table))
    except ValidationError as exc:
        raise ValueError(_reason(_problems(exc, model, path, {}), source)) from None
    except (TypeError, ValueError):
        raise ValueError(_UNUSABLE_VALUE.format(source=source)) from None


# The parser messages known to quote nothing of the input. Others (some quote a key or table name,
# which may be a pasted secret; some quote a character) are replaced by a generic one: a new
# Python version's new message must not leak until someone has looked at it.
_TOML_QUOTES_NOTHING: Final = (
    "Invalid statement",
    "Expected newline or end of document after a statement",
    "Expected ']' at the end of a table declaration",
    "Expected ']]' at the end of an array declaration",
    "Expected '=' after a key in a key/value pair",
    "Invalid initial character for a key part",
    "Unclosed array",
    "Unclosed inline table",
    "Unescaped '\\' in a string",
    "Invalid hex value",
    "Escaped character is not a Unicode scalar value",
    "Unterminated string",
    "Invalid date or datetime",
    "Invalid value",
    "Cannot overwrite a value",
)
_TOML_POSITION = r"\(at (?:line \d+, column \d+|end of document)\)"
_TOML_SAFE = re.compile(
    "^(?P<msg>"
    + "|".join(re.escape(m) for m in _TOML_QUOTES_NOTHING)
    + f") (?P<where>{_TOML_POSITION})$"
)
_TOML_WHERE = re.compile(rf" (?P<where>{_TOML_POSITION})$")


_TOML_DEFINED_TWICE: Final = (
    "Cannot declare ",
    "Cannot redefine namespace ",
    "Cannot mutate immutable namespace ",
    "Duplicate inline table key ",
)
_TOML_BAD_CHARACTER: Final = ("Illegal character ", "Found invalid character ")


def _toml_reason(exc: tomllib.TOMLDecodeError) -> str:
    """The parser's message if it is on the list of those that quote nothing of the input; our
    own words for the ones that quote a name or a character (only their opening words are used);
    else "a syntax error". The position (digits only) is kept."""
    text = str(exc)
    if match := _TOML_SAFE.match(text):
        return f"{match['msg']} {match['where']}"
    if text.startswith(_TOML_DEFINED_TWICE):
        what = "a table or key is defined twice"
    elif text.startswith(_TOML_BAD_CHARACTER):
        what = "a character not allowed here (often an unclosed quote)"
    else:
        what = "a syntax error"
    if match := _TOML_WHERE.search(text):
        return f"{what} {match['where']}"
    return what


def parse_config(text: str, environ: Mapping[str, str], *, source: str) -> TumbleweedConfig:
    """Validate TOML `text`, with `environ`'s overrides applied. Raises `ConfigError`."""
    try:
        data = tomllib.loads(text)
        agent = data.setdefault("agent", {})
        if not isinstance(agent, dict):
            raise ConfigError(f"[agent] must be a table (in {source}).")
        for key, value in _env_overrides(environ).items():
            agent[key] = value
        data.pop("voice", None)  # read apart: `parse_voice_config`
        return TumbleweedConfig.model_validate_json(json.dumps(data))
    except RecursionError:
        raise ConfigError(_TOO_DEEP.format(source=source)) from None
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(
            f"The config is not valid TOML: {_toml_reason(exc)} (in {source})"
        ) from None
    except (TypeError, ValueError) as exc:
        if isinstance(exc, ValidationError):
            env = {k: v for k, v in _ENV_AGENT_SETTINGS.items() if environ.get(v)}
            reason = _reason(_problems(exc, TumbleweedConfig, (), env), source)
            raise ConfigError(f"Invalid configuration: {reason}") from None
        raise ConfigError(_UNUSABLE_VALUE.format(source=source)) from None


def _config_text(environ: Mapping[str, str]) -> tuple[str, str]:
    """The text of the configuration file and what to call it in a message ("the environment" if
    there is no file). Raises `ConfigError` for a file that cannot be used."""
    path = config_dir(environ) / "config.toml"
    try:
        data = _read_regular_file(path, limit=MAX_CONFIG_BYTES, private=False, what="config file")
    except FileNotFoundError:
        return "", "the environment"
    try:
        return data.decode("utf-8"), str(path)
    except UnicodeDecodeError:
        raise ConfigError(f"The config file must be UTF-8 text: {path}") from None


def load_config(environ: Mapping[str, str]) -> TumbleweedConfig:
    """The configuration: the file if there is one, then the environment's overrides."""
    text, source = _config_text(environ)
    return parse_config(text, environ, source=source)


def _tts_table(table: object, source: str) -> tuple[dict[str, object], Literal["invalid"] | None]:
    """The checked `[voice.tts]` table and no problem, or a switched-off one and "invalid" (the
    details, never a value, go to the log; the user is told in fixed text by the factory)."""
    try:
        if not isinstance(table, dict):
            raise ValueError(f"not a table (in {source})")
        _validate_table(TtsConfig, table, ("voice", "tts"), source)
    except ValueError as exc:
        logger.warning("speech output is off: invalid [voice.tts]: %s", exc)
        return {"enabled": False}, "invalid"
    return table, None


def _hands_free_tables(
    vad: object, wake: object, source: str
) -> tuple[dict[str, object], dict[str, object], Literal["invalid"] | None]:
    """The checked `[voice.vad]` and `[voice.wake]` tables and no problem, or empty ones and
    "invalid" if either is wrong (judged together, so half a hands-free setup never runs). The
    details, never a value, go to the log; the user is told in fixed text by the factory."""
    try:
        if not isinstance(vad, dict) or not isinstance(wake, dict):
            raise ValueError(f"not a table (in {source})")
        _validate_table(VadConfig, vad, ("voice", "vad"), source)
        _validate_table(WakeConfig, wake, ("voice", "wake"), source)
    except ValueError as exc:
        logger.warning("hands-free is off: invalid [voice.vad] or [voice.wake]: %s", exc)
        return {}, {"enabled": False}, "invalid"
    return vad, wake, None


def parse_voice_config(text: str, environ: Mapping[str, str], *, source: str) -> VoiceConfig:
    """The `[voice]` table of TOML `text`, with `TUMBLEWEED_STT_URL` applied. Raises `ConfigError`
    (a message that never repeats a value: a URL may hold credentials)."""
    try:
        voice = tomllib.loads(text).get("voice", {})
        if not isinstance(voice, dict):
            raise ConfigError(f"[voice] must be a table (in {source}).")
        if stt_url := environ.get("TUMBLEWEED_STT_URL"):
            voice["stt_url"] = stt_url
        if "tts_problem" in voice:
            raise ConfigError(
                f"Invalid [voice] configuration: tts_problem is unknown (in {source})."
            )
        # [voice.tts] is judged apart: a mistake in it turns speech off and not the microphone.
        voice["tts"], voice["tts_problem"] = _tts_table(voice.pop("tts", {}), source)
        if "hands_free_problem" in voice:
            raise ConfigError(
                f"Invalid [voice] configuration: hands_free_problem is unknown (in {source})."
            )
        # [voice.vad] and [voice.wake] are judged apart too: a mistake in either turns hands-free
        # off (and the trimming of push-to-talk), not the microphone.
        voice["vad"], voice["wake"], voice["hands_free_problem"] = _hands_free_tables(
            voice.pop("vad", {}), voice.pop("wake", {}), source
        )
        return VoiceConfig.model_validate_json(json.dumps(voice))
    except RecursionError:
        raise ConfigError(_TOO_DEEP.format(source=source)) from None
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(
            f"The config is not valid TOML: {_toml_reason(exc)} (in {source})"
        ) from None
    except (TypeError, ValueError) as exc:
        if isinstance(exc, ValidationError):
            env = {k: v for k, v in _ENV_VOICE_SETTINGS.items() if environ.get(v)}
            reason = _reason(_problems(exc, VoiceConfig, ("voice",), env), source)
            raise ConfigError(f"Invalid [voice] configuration: {reason}") from None
        raise ConfigError(_UNUSABLE_VALUE.format(source=source)) from None


def load_voice_config(environ: Mapping[str, str]) -> VoiceConfig:
    """The voice configuration, apart from the agent's: an error here is voice's alone."""
    text, source = _config_text(environ)
    return parse_voice_config(text, environ, source=source)


def _key_from_text(raw: str, *, source: str) -> ApiKey:
    try:
        return ApiKey(raw.strip())
    except InvalidValueError as exc:
        raise ConfigError(f"The API key is not usable: {exc} (in {source})") from None


def take_api_key(environ: MutableMapping[str, str], config: AgentConfig) -> ApiKey:
    """The API key, from `ANTHROPIC_API_KEY` or the key file; the environment variables that
    could carry one are removed from `environ` first, so a failure leaves nothing behind either.

    Raises `MissingKeyError` if there is no key, `ConfigError` if there is one that cannot be used.
    """
    from_env = environ.get(KEY_ENV_VARIABLE, "")
    for name in SECRET_ENV_VARIABLES:
        environ.pop(name, None)
    if from_env.strip():
        return _key_from_text(from_env, source=f"${KEY_ENV_VARIABLE}")
    explicit = config.key_file is not None
    path = Path(config.key_file) if config.key_file is not None else default_key_file(environ)
    try:
        data = _read_regular_file(path, limit=MAX_KEY_FILE_BYTES, private=True, what="key file")
    except FileNotFoundError:
        if explicit:
            raise ConfigError(f"The configured key file does not exist: {path}") from None
        raise MissingKeyError(
            f"No API key is set. Set {KEY_ENV_VARIABLE}, or put the key (mode 0600) in: {path}"
        ) from None
    try:
        text = data.decode("ascii")
    except UnicodeDecodeError:
        raise ConfigError(f"The key file must be ASCII text: {path}") from None
    if not text.strip():
        raise MissingKeyError(f"The key file is empty: {path}")
    return _key_from_text(text, source=str(path))
