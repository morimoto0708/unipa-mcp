"""Settings from the environment and from the directory of the configuration."""

import os
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationError,
    ValidationInfo,
    field_validator,
)

CONFIG_FILE = "config.toml"
TOKEN_FILE = "mcp_token"  # noqa: S105
_ARCHIVE_DIR = Path("/data")
_CONFIG_DIR = Path("/config")
# The list, one opened notice, and what `NoticeService` keeps back to make it unread again
_REQUESTS_PER_NOTICE = 20
_FASTEST_ANSWER = 0.5  # seconds that a request takes in any case


class SettingsError(Exception):
    """One or more settings are missing or invalid. Names settings, never their values."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("invalid settings:\n" + "\n".join(f"- {problem}" for problem in problems))


def check_portal_url(value: str) -> str:
    """Return the address, or raise ValueError with the rule that it breaks."""
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:  # its message quotes the address
        raise ValueError("must be an https address") from None
    if parts.scheme != "https" or not parts.hostname or port == 0:
        raise ValueError("must be an https address")
    if parts.username is not None or parts.query or parts.fragment:
        raise ValueError("must not contain credentials, a query, or a fragment")
    if not parts.path.endswith("/"):
        raise ValueError("must end with a slash")
    return value


class Settings(BaseModel):
    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)

    portal_base_url: str
    portal_user_id: SecretStr = Field(min_length=1)
    portal_password: SecretStr = Field(min_length=1)
    mcp_token: SecretStr = Field(min_length=32)
    public_host: Annotated[str, Field(pattern=r"^[A-Za-z0-9.-]*$")] = ""
    public_path: Annotated[str, Field(pattern=r"^(/[A-Za-z0-9][A-Za-z0-9._~-]*)*$")] = ""
    archive_dir: Path = _ARCHIVE_DIR
    call_interval_seconds: Annotated[float, Field(ge=0, allow_inf_nan=False)] = 10
    request_interval_seconds: Annotated[float, Field(ge=0, allow_inf_nan=False)] = 1
    requests_per_hour: Annotated[int, Field(ge=30)] = 200
    response_time_seconds: Annotated[float, Field(ge=30, le=230, validate_default=True)] = 60
    max_text_chars: Annotated[int, Field(ge=10_000)] = 100_000
    max_binary_bytes: Annotated[int, Field(ge=1)] = 5_000_000
    max_archive_file_bytes: Annotated[int, Field(ge=0)] = 0
    archive_limit_mb: Annotated[int, Field(ge=1)] = 1000
    spool_limit_mb: Annotated[int, Field(ge=1)] = 128

    @field_validator("portal_base_url")
    @classmethod
    def _check_portal_base_url(cls, value: str) -> str:
        return check_portal_url(value)

    @field_validator("response_time_seconds")
    @classmethod
    def _check_response_time(cls, value: float, info: ValidationInfo) -> float:
        call, request = (
            info.data.get(f"{name}_interval_seconds", 0) for name in ("call", "request")
        )
        if value < call + _REQUESTS_PER_NOTICE * max(request, _FASTEST_ANSWER):
            raise ValueError(
                "too short to fetch an unread notice; it must be at least CALL_INTERVAL_SECONDS"
                f" plus {_REQUESTS_PER_NOTICE} times REQUEST_INTERVAL_SECONDS, which counts as"
                f" {_FASTEST_ANSWER} or more here"
            )
        return value

    @field_validator("archive_dir")
    @classmethod
    def _check_archive_dir(cls, value: Path) -> Path:
        if not value.is_dir() or not os.access(value, os.W_OK | os.X_OK):
            raise ValueError("must be an existing, writable directory")
        return value


_ELSEWHERE = {"portal_base_url", "portal_user_id", "portal_password", "mcp_token", "archive_dir"}
FILE_SETTINGS = frozenset(name.upper() for name in Settings.model_fields if name not in _ELSEWHERE)


def directories(env: Mapping[str, str]) -> tuple[Path, Path]:
    """Return the directories of the archive and of the configuration."""
    return Path(env.get("ARCHIVE_DIR") or _ARCHIVE_DIR), Path(env.get("CONFIG_DIR") or _CONFIG_DIR)


def load_settings(env: Mapping[str, str]) -> Settings:
    """Read the settings from the file, the token from its own, and the rest from the environment.

    The environment goes first. An empty variable counts as not set, as Compose passes unset ones
    so.
    """
    problems: list[str] = []
    _, directory = directories(env)
    values = _read_file(directory / CONFIG_FILE, problems)
    values |= {name: env[name.upper()] for name in Settings.model_fields if env.get(name.upper())}
    if "mcp_token" not in values:
        try:
            token = (directory / TOKEN_FILE).read_text(encoding="utf-8")
            values["mcp_token"] = token.rstrip("\r\n")
        except OSError, UnicodeDecodeError:
            problems.append(f"MCP_TOKEN: the file {TOKEN_FILE} cannot be read as text")
    try:
        settings = Settings.model_validate(values)
    except ValidationError as error:
        for detail in error.errors(include_input=False, include_url=False, include_context=False):
            field = str(detail["loc"][0])
            if field in values or field != "mcp_token":  # its file is already named
                problems.append(f"{field.upper()}: {detail['msg']}")
    else:
        if not problems:
            return settings
    raise SettingsError(problems)


def _read_file(path: Path, problems: list[str]) -> dict[str, object]:
    try:
        content = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except tomllib.TOMLDecodeError as error:  # its message can quote the file
        problems.append(f"{path.name}: line {error.lineno} is not valid TOML")
        return {}
    except OSError, UnicodeDecodeError:
        problems.append(f"{path.name}: the file cannot be read as text")
        return {}
    unknown = content.keys() - FILE_SETTINGS
    problems += [f"{path.name}: {name} is not a setting of this file" for name in sorted(unknown)]
    values = {name.lower(): content[name] for name in content.keys() & FILE_SETTINGS}
    for name in [name for name, value in values.items() if isinstance(value, bool)]:
        del values[name]  # as a number, false would be 0 and switch a limit off
        problems.append(f"{name.upper()}: true and false are not valid here")
    return values
