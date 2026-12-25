"""Settings from the environment and from secret files."""

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, field_validator

_SECRET_DIR = Path("/run/secrets")
_SECRETS = {
    "PORTAL_USER_ID_FILE": "portal_user_id",
    "PORTAL_PASSWORD_FILE": "portal_password",
    "MCP_TOKEN_FILE": "mcp_token",
}
_FIELD_OF_FILE = {field: name for name, field in _SECRETS.items()}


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
    archive_dir: Path = Path("/data")
    call_interval_seconds: Annotated[float, Field(ge=0, allow_inf_nan=False)] = 10
    request_interval_seconds: Annotated[float, Field(ge=0, allow_inf_nan=False)] = 1
    requests_per_hour: Annotated[int, Field(ge=30)] = 200
    response_time_seconds: Annotated[float, Field(ge=30, le=230)] = 60
    max_text_chars: Annotated[int, Field(ge=10_000)] = 100_000
    max_binary_bytes: Annotated[int, Field(ge=1)] = 5_000_000
    max_archive_file_bytes: Annotated[int, Field(ge=0)] = 0
    archive_limit_mb: Annotated[int, Field(ge=1)] = 1000
    spool_limit_mb: Annotated[int, Field(ge=1)] = 128

    @field_validator("portal_base_url")
    @classmethod
    def _check_portal_base_url(cls, value: str) -> str:
        return check_portal_url(value)

    @field_validator("archive_dir")
    @classmethod
    def _check_archive_dir(cls, value: Path) -> Path:
        if not value.is_dir() or not os.access(value, os.W_OK | os.X_OK):
            raise ValueError("must be an existing, writable directory")
        return value

    @staticmethod
    def secret_files(env: Mapping[str, str]) -> dict[str, Path]:
        return {name: Path(env.get(name) or _SECRET_DIR / _SECRETS[name]) for name in _SECRETS}


def load_settings(env: Mapping[str, str]) -> Settings:
    """Read all settings. An empty variable counts as not set, as Compose passes unset ones so."""
    values: dict[str, object] = {
        field: env[field.upper()]
        for field in Settings.model_fields
        if field not in _FIELD_OF_FILE and env.get(field.upper())
    }
    problems: list[str] = []
    for name, path in Settings.secret_files(env).items():
        try:
            values[_SECRETS[name]] = path.read_text(encoding="utf-8").rstrip("\r\n")
        except OSError, UnicodeDecodeError:
            problems.append(f"{name}: the file cannot be read as text")
    unreadable = {_SECRETS[problem.split(":")[0]] for problem in problems}
    try:
        settings = Settings.model_validate(values)
    except ValidationError as error:
        for detail in error.errors(include_input=False, include_url=False, include_context=False):
            field = str(detail["loc"][0])
            if field not in unreadable:
                problems.append(f"{_FIELD_OF_FILE.get(field, field.upper())}: {detail['msg']}")
    else:
        return settings
    raise SettingsError(problems)
